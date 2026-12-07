import gzip
import hashlib
import io
import json
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import quote_plus
from unittest.mock import patch

from botocore.exceptions import ClientError

from scripts import s3_cache_publisher as publisher
from test_s3_cache_inventory import cache_tar, package_tarball


CONFIG = publisher.PublisherConfig("source-archives", "111111111111", "inventory-catalog", "222222222222")
KEY = "cache/Org/repo/version/refs/heads/main/npm + %/linux"
DATE = datetime(2026, 12, 7, tzinfo=UTC)


def api_error(code, operation):
    return ClientError({"Error": {"Code": code}}, operation)


class CacheS3:
    def __init__(self):
        self.source = {}
        self.catalog = {}
        self.writes = 0
        self.archive_reads = 0

    def save(self, key, version):
        body = gzip.compress(cache_tar([package_tarball("is-odd", version)]))
        self.source[key] = (
            body,
            dict(ETag=hashlib.sha256(body).hexdigest(), LastModified=DATE, ContentLength=len(body), VersionId=version),
        )

    def head_object(self, *, Bucket, ExpectedBucketOwner, Key):
        if (Bucket, ExpectedBucketOwner) != (CONFIG.source_bucket, CONFIG.source_owner):
            raise AssertionError("Unexpected source identity")
        if Key not in self.source:
            raise api_error("404", "HeadObject")
        return self.source[Key][1]

    def get_object(self, *, Bucket, ExpectedBucketOwner, Key, IfMatch=None):
        if (Bucket, ExpectedBucketOwner) == (CONFIG.catalog_bucket, CONFIG.catalog_owner):
            if Key not in self.catalog:
                raise api_error("NoSuchKey", "GetObject")
            body, etag = self.catalog[Key]
            return {"ETag": etag, "Body": io.BytesIO(body)}
        head = self.head_object(Bucket=Bucket, ExpectedBucketOwner=ExpectedBucketOwner, Key=Key)
        if IfMatch != head["ETag"]:
            raise api_error("PreconditionFailed", "GetObject")
        self.archive_reads += 1
        return dict(head, Body=io.BytesIO(self.source[Key][0]))

    def put_object(self, *, Bucket, ExpectedBucketOwner, Key, Body, ContentType, IfMatch=None, IfNoneMatch=None):
        if (Bucket, ExpectedBucketOwner, ContentType) != (CONFIG.catalog_bucket, CONFIG.catalog_owner, "application/gzip"):
            raise AssertionError("Unexpected publication destination")
        current = self.catalog.get(Key)
        if (current and IfMatch != current[1]) or (not current and IfNoneMatch != "*"):
            raise api_error("PreconditionFailed", "PutObject")
        self.writes += 1
        self.catalog[Key] = (Body, hashlib.sha256(Body).hexdigest())

    def rows(self):
        return [json.loads(line) for body, _ in self.catalog.values() for line in gzip.decompress(body).splitlines()]


def message(key, *, event="ObjectCreated:CompleteMultipartUpload", bucket=CONFIG.source_bucket, identifier="notification"):
    body = {"Records": [{
        "eventSource": "aws:s3", "eventName": event,
        "s3": {"bucket": {"name": bucket}, "object": {"key": quote_plus(key)}},
    }]}
    return {"messageId": identifier, "body": json.dumps(body)}


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.s3 = CacheS3()

    def publish(self, *messages):
        return publisher.handle_batch(self.s3, CONFIG, {"Records": messages})["batchItemFailures"]

    def test_completed_write_publishes_exact_identity_and_retry_does_not_rescan(self):
        self.s3.save(KEY, "3.0.1")
        notification = message(KEY)
        self.assertEqual(self.publish(notification), [])
        (row,) = self.s3.rows()
        self.assertEqual(row["s3_bucket"], CONFIG.source_bucket)
        self.assertEqual(row["s3_object_key"], KEY)
        self.assertEqual(row["s3_version_id"], "3.0.1")
        self.assertEqual(row["s3_etag"], self.s3.source[KEY][1]["ETag"])
        self.assertEqual(row["packages"], ["npm:is-odd@3.0.1"])
        self.assertTrue(row["manifest_complete"])
        self.assertEqual(self.publish(notification), [])
        self.assertEqual((self.s3.archive_reads, self.s3.writes), (1, 2))
        self.assertEqual(self.s3.rows(), [row])

    def test_late_events_read_the_current_object_and_remove_expired_rows(self):
        original = message(KEY)
        self.s3.save(KEY, "3.0.1")
        self.assertEqual(self.publish(original), [])
        self.s3.save(KEY, "3.0.2")
        self.assertEqual(self.publish(message(KEY, event="ObjectRemoved:Delete")), [])
        self.assertEqual(self.publish(original), [])
        self.assertEqual([row["packages"] for row in self.s3.rows()], [["npm:is-odd@3.0.2"]])
        del self.s3.source[KEY]
        self.assertEqual(self.publish(message(KEY, event="LifecycleExpiration:Delete"), original), [])
        self.assertEqual(self.s3.rows(), [])

    def test_only_failed_sqs_messages_are_retried(self):
        first = message(KEY, identifier="changed")
        good = message("cache/Org/repo/other", identifier="successful")
        ignored = message(KEY, bucket="another-bucket")
        with patch.object(publisher, "reconcile_object", side_effect=[publisher.PublicationRetry("changed"), "scanned"]) as scan:
            failed = self.publish(first, good, ignored)
        self.assertEqual(failed, [{"itemIdentifier": "changed"}])
        self.assertEqual(scan.call_count, 2)

    def test_no_manifest_is_written_for_a_source_that_changes_during_scan(self):
        self.s3.save(KEY, "3.0.1")
        before = self.s3.get_object

        def replace_after_read(**args):
            response = before(**args)
            if args["Bucket"] == CONFIG.source_bucket:
                self.s3.save(KEY, "3.0.2")
            return response

        with patch.object(self.s3, "get_object", side_effect=replace_after_read):
            failed = self.publish(message(KEY))
        self.assertEqual(failed, [{"itemIdentifier": "notification"}])
        self.assertEqual(self.s3.rows(), [])
        self.assertEqual(self.publish(message(KEY)), [])
        self.assertEqual([row["packages"] for row in self.s3.rows()], [["npm:is-odd@3.0.2"]])

    def test_competing_shard_writers_retry_without_losing_a_manifest(self):
        digest = hashlib.sha256(KEY.encode()).hexdigest()[:2]
        sibling = next(
            item for n in range(4096) if hashlib.sha256((item := f"cache/Org/repo/{n}").encode()).hexdigest()[:2] == digest
        )
        self.s3.save(KEY, "3.0.1")
        self.s3.save(sibling, "3.0.0")
        before = self.s3.put_object

        def update_after_competitor(**args):
            with patch.object(self.s3, "put_object", side_effect=before):
                publisher.reconcile_object(self.s3, CONFIG, sibling)
            return before(**args)

        with patch.object(self.s3, "put_object", side_effect=update_after_competitor):
            failed = self.publish(message(KEY))
        self.assertEqual(failed, [{"itemIdentifier": "notification"}])
        self.assertEqual(self.publish(message(KEY)), [])
        self.assertEqual({row["s3_object_key"] for row in self.s3.rows()}, {KEY, sibling})
        self.assertEqual(len(self.s3.catalog), 1)

    def test_delete_fences_an_in_flight_first_publication(self):
        self.s3.save(KEY, "3.0.1")
        before = self.s3.put_object

        def delete_before_publication(**args):
            del self.s3.source[KEY]
            with patch.object(self.s3, "put_object", side_effect=before):
                self.assertEqual(self.publish(message(KEY, event="ObjectRemoved:Delete")), [])
            return before(**args)

        with patch.object(self.s3, "put_object", side_effect=delete_before_publication):
            failed = self.publish(message(KEY))
        self.assertEqual(failed, [{"itemIdentifier": "notification"}])
        self.assertEqual(self.s3.rows(), [])
        self.assertEqual(self.publish(message(KEY)), [])
        self.assertEqual(self.s3.rows(), [])

    def test_prefix_reconciliation_backfills_and_removes_missed_expirations(self):
        self.s3.save(KEY, "3.0.1")
        self.publish(message(KEY))
        del self.s3.source[KEY]
        control = "cache/Org/repo/existing"
        self.s3.save(control, "3.0.0")
        pages = [{"Contents": [{"Key": key} for key in self.s3.catalog]}]
        paginator = SimpleNamespace(paginate=lambda **_args: iter(pages))
        with (
            patch.object(publisher, "list_objects", return_value=[{"Key": control}]),
            patch.object(self.s3, "get_paginator", return_value=paginator, create=True),
        ):
            summary = publisher.reconcile_prefix(self.s3, CONFIG, "cache/Org/repo/", 2)
        self.assertEqual(summary, {"removed": 1, "scanned": 1})
        self.assertEqual([row["s3_object_key"] for row in self.s3.rows()], [control])
