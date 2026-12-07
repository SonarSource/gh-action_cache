"""Publish live S3 cache manifests from SQS notifications or a bounded backfill."""

import argparse
import gzip
import hashlib
import io
import json
import logging
import os
import re
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from types import SimpleNamespace
from urllib.parse import unquote_plus
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from scripts.s3_cache_inventory import MIB, inspect_object, list_objects, positive_int


LOGGER = logging.getLogger(__name__)
LOGGER.setLevel(logging.INFO)
SOURCE_ROOT = "cache/"
REPOSITORY_PREFIX = re.compile(r"cache/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/")
BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
ACCOUNT_ID = re.compile(r"\d{12}", re.ASCII)
CATALOG_ROOT = "cache-inventory/published-s3"
SCANNER_SCHEMA = 1
MAX_SHARD_BYTES = 32 * MIB
AWS_CONFIG = Config(connect_timeout=10, read_timeout=60)


class PublicationRetry(Exception):
    pass


@dataclass(frozen=True)
class PublisherConfig:
    source_bucket: str
    source_owner: str
    catalog_bucket: str
    catalog_owner: str
    source_prefix: str = SOURCE_ROOT
    max_object_mib: int = 512

    def __post_init__(self):
        if any(not BUCKET_NAME.fullmatch(b) for b in (self.source_bucket, self.catalog_bucket)):
            raise ValueError("Configure valid source and catalog bucket names")
        if self.source_bucket == self.catalog_bucket:
            raise ValueError("Configure a dedicated manifest bucket")
        if any(not ACCOUNT_ID.fullmatch(a) for a in (self.source_owner, self.catalog_owner)):
            raise ValueError("Configure the source and catalog bucket owners")
        if self.source_prefix != SOURCE_ROOT and not REPOSITORY_PREFIX.match(self.source_prefix):
            raise ValueError("The source prefix must cover cache/ or cache/OWNER/REPO/")
        if self.max_object_mib < 1:
            raise ValueError("The maximum archive size must be positive")

    @classmethod
    def from_env(cls):
        return cls(
            os.environ["CACHE_SOURCE_BUCKET"],
            os.environ["CACHE_SOURCE_OWNER"],
            os.environ["CACHE_CATALOG_BUCKET"],
            os.environ["CACHE_CATALOG_OWNER"],
            os.environ.get("CACHE_SOURCE_PREFIX", SOURCE_ROOT),
            int(os.environ.get("CACHE_MAX_OBJECT_MIB", "512")),
        )

    def catalog_prefix(self, key):
        identity = REPOSITORY_PREFIX.match(key)
        if not identity or not key.startswith(self.source_prefix):
            raise ValueError("The cache key falls outside the configured source scope")
        return f"{CATALOG_ROOT}/{self.source_owner}/{self.source_bucket}/{identity[0]}"

    def source_args(self, key):
        return {"Bucket": self.source_bucket, "ExpectedBucketOwner": self.source_owner, "Key": key}

    def catalog_args(self, key):
        return {"Bucket": self.catalog_bucket, "ExpectedBucketOwner": self.catalog_owner, "Key": key}


def missing(error):
    return error.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}


def source_metadata(s3, args):
    try:
        return s3.head_object(**args)
    except ClientError as error:
        if not missing(error):
            raise
        return None


def read_shard(s3, args):
    try:
        response = s3.get_object(**args)
    except ClientError as error:
        if not missing(error):
            raise
        return None, {}
    with closing(response["Body"]) as body, gzip.GzipFile(fileobj=body, mode="rb") as compressed:
        data = compressed.read(MAX_SHARD_BYTES + 1)
    if len(data) > MAX_SHARD_BYTES:
        raise ValueError("The manifest shard exceeds its uncompressed size limit")
    rows = [json.loads(line) for line in data.splitlines()]
    return response["ETag"], {row["s3_object_key"]: row for row in rows}


def write_shard(s3, args, etag, rows):
    snapshot = io.BytesIO()
    # The gzip header changes on every successful write, even when a shard returns to identical contents.
    with gzip.GzipFile(filename=uuid4().hex, mode="wb", fileobj=snapshot, mtime=0) as encoded:
        length = 0
        for row in rows.values():
            line = (json.dumps(row, separators=(",", ":")) + "\n").encode()
            length += len(line)
            if length > MAX_SHARD_BYTES:
                raise ValueError("The manifest shard exceeds its uncompressed size limit")
            encoded.write(line)
    condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
    try:
        s3.put_object(**args, **condition, Body=snapshot.getvalue(), ContentType="application/gzip")
    except ClientError as error:
        code = error.response["Error"]["Code"]
        if code not in {"409", "412", "ConditionalRequestConflict", "PreconditionFailed"}:
            raise
        raise PublicationRetry("Another publisher updated the same manifest shard") from error


def archive_identity(head):
    return (head["ETag"], head["LastModified"].isoformat(), head["ContentLength"], head.get("VersionId")) if head else None


def row_identity(row):
    return row["s3_etag"], row["s3_last_modified"], row["size_bytes"], row.get("s3_version_id")


def scan_object(s3, config, key, head):
    item = {"Key": key, "Size": head["ContentLength"], "ETag": head["ETag"], "LastModified": head["LastModified"]}
    scope = SimpleNamespace(
        bucket=config.source_bucket, expected_bucket_owner=config.source_owner, prefix=key,
        max_object_mib=config.max_object_mib,
    )
    row = inspect_object(s3, scope, item, datetime.now(UTC).isoformat())
    if row["scan_status"] in {"changed", "unavailable"}:
        raise PublicationRetry(f"The source scan returned {row['scan_status']}")
    if row["scan_status"] == "too_large":
        row["s3_version_id"] = head.get("VersionId")
    if row_identity(row) != archive_identity(head):
        raise PublicationRetry("The source identity changed before it could be scanned")
    return dict(row, scanner_schema=SCANNER_SCHEMA, scanner_max_object_mib=config.max_object_mib)


def up_to_date(row, identity, config):
    return (
        row
        and row.get("scanner_schema") == SCANNER_SCHEMA
        and row.get("scanner_max_object_mib") == config.max_object_mib
        and row_identity(row) == identity
    )


def update_rows(s3, config, key, head, identity, rows):
    if head is None:
        return "removed" if rows.pop(key, None) else "unchanged"
    if up_to_date(rows.get(key), identity, config):
        return "unchanged"
    row = scan_object(s3, config, key, head)
    rows[key] = row
    return row["scan_status"]


def reconcile_object(s3, config, key):
    shard = hashlib.sha256(key.encode()).hexdigest()[:2] + ".json.gz"
    destination = config.catalog_args(config.catalog_prefix(key) + shard)
    source = config.source_args(key)
    etag, rows = read_shard(s3, destination)
    head = source_metadata(s3, source)
    identity = archive_identity(head)
    outcome = update_rows(s3, config, key, head, identity, rows)
    if archive_identity(source_metadata(s3, source)) != identity:
        raise PublicationRetry("The source changed during manifest publication")
    # Even an unchanged observation fences concurrent publishers that saw an older source state.
    write_shard(s3, destination, etag, rows)
    return outcome


def event_keys(body, config):
    if body.get("Event") == "s3:TestEvent":
        return set()
    keys = set()
    for event in body["Records"]:
        if event.get("eventSource") != "aws:s3":
            raise ValueError("The inventory queue expects native S3 notifications")
        if not event["eventName"].startswith(("ObjectCreated:", "ObjectRemoved:", "LifecycleExpiration:")):
            continue
        record = event["s3"]
        key = unquote_plus(record["object"]["key"], errors="strict")
        if record["bucket"]["name"] == config.source_bucket and key.startswith(config.source_prefix):
            keys.add(key)
    return keys


def handle_batch(s3, config, event):
    failures = []
    outcomes = Counter()
    for message in event["Records"]:
        message_id = message["messageId"]
        try:
            for key in sorted(event_keys(json.loads(message["body"]), config)):
                outcomes[reconcile_object(s3, config, key)] += 1
        except (BotoCoreError, ClientError, PublicationRetry, KeyError, TypeError, ValueError, OSError) as error:
            LOGGER.warning("Cache manifest message %s failed (%s)", message_id, type(error).__name__)
            failures.append({"itemIdentifier": message_id})
    LOGGER.info("Cache manifest outcomes %s", dict(outcomes))
    return {"batchItemFailures": failures}


@cache
def event_client():
    return boto3.client("s3", config=AWS_CONFIG)


def handler(event, context):
    return handle_batch(event_client(), PublisherConfig.from_env(), event)


def reconcile_prefix(s3, config, prefix, limit):
    catalog_prefix = config.catalog_prefix(prefix)
    sources = list_objects(s3, SimpleNamespace(
        bucket=config.source_bucket, expected_bucket_owner=config.source_owner, prefix=prefix, max_objects=limit,
    ))
    keys = {item["Key"] for item in sources}
    pages = s3.get_paginator("list_objects_v2").paginate(
        Bucket=config.catalog_bucket, ExpectedBucketOwner=config.catalog_owner, Prefix=catalog_prefix,
    )
    for page in pages:
        for item in page.get("Contents", []):
            _, rows = read_shard(s3, config.catalog_args(item["Key"]))
            keys.update(key for key in rows if key.startswith(prefix))
            if len(keys) > limit:
                raise ValueError("Live and published keys exceed --max-objects")
    return Counter(reconcile_object(s3, config, key) for key in sorted(keys))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile")
    parser.add_argument("--region", default="eu-central-1")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--prefix", help="Backfill or reconcile a prefix below cache/OWNER/REPO/")
    group.add_argument("--key", help="Reprocess a single live or deleted cache object")
    parser.add_argument("--max-objects", type=positive_int, default=250)
    args = parser.parse_args()
    try:
        config = PublisherConfig.from_env()
        session = boto3.Session(profile_name=args.profile, region_name=args.region)
        with closing(session.client("s3", config=AWS_CONFIG)) as s3:
            if args.key:
                outcomes = {reconcile_object(s3, config, args.key): 1}
            else:
                outcomes = reconcile_prefix(s3, config, args.prefix, args.max_objects)
        print(json.dumps(outcomes, sort_keys=True))
    except (BotoCoreError, ClientError, PublicationRetry, KeyError, ValueError, OSError) as error:
        parser.exit(1, f"Inventory publication failed: {error}\n")


if __name__ == "__main__":
    main()
