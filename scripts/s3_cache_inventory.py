"""Build an Athena-readable snapshot of npm tarballs stored in S3 cache archives."""

import argparse
import gzip
import json
import re
import sys
import tarfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from compression import zstd
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BufferedReader
from pathlib import PurePosixPath
from shutil import copyfileobj
from tempfile import TemporaryFile
from zlib import error as ZlibError

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

MIB = 1024**2
MAX_CACHE_TAR_BYTES = 4096 * MIB
MAX_PACKAGE_TAR_BYTES = 256 * MIB
MAX_PACKAGE_JSON_BYTES = MIB
MAX_COORDINATES = 10_000
GZIP_MAGIC = b"\x1f\x8b"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
APPLEDOUBLE_MAGIC = b"\x00\x05\x16\x07"
PACKAGE_NAME = re.compile(r"(?:@[a-zA-Z0-9._~-]+/)?[a-zA-Z0-9._~-]+")
PACKAGE_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9a-zA-Z.-]+)?(?:\+[0-9a-zA-Z.-]+)?", re.ASCII)
CONTENT_PATH = re.compile(r"(?:sha1|sha256|sha384|sha512)/[a-f0-9]{2}/[a-f0-9]{2}/[a-f0-9]+")


class ScanLimit(Exception):
    pass


class LimitedReader:
    def __init__(self, stream, max_bytes):
        self.stream = stream
        self.remaining = max_bytes

    def read(self, size):
        data = self.stream.read(min(size, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ScanLimit
        return data

    def drain(self):
        # Read through the compression trailer so truncated data is detected.
        while self.read(MIB):
            continue


class CacheTarInfo(tarfile.TarInfo):
    @classmethod
    def fromtarfile(cls, archive):
        try:
            return super().fromtarfile(archive)
        except tarfile.EOFHeaderError:
            raise
        except tarfile.HeaderError as error:
            raise ValueError("Invalid tar member header") from error

    def _proc_member(self, archive):
        # tarfile reads extended headers into memory before yielding their associated member.
        if self.type in {tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK}:
            if not 0 <= self.size <= MIB:
                raise ScanLimit
        return super()._proc_member(archive)


ARCHIVE_ERRORS = (OSError, EOFError, ValueError, RecursionError, tarfile.TarError, zstd.ZstdError, ZlibError, ScanLimit)


def open_cache_tar(reader):
    options = {"stream": True}
    return tarfile.open(fileobj=reader, mode="r|", tarinfo=CacheTarInfo, **options)


def package_coordinate(blob):
    with gzip.GzipFile(fileobj=blob) as decompressed:
        reader = LimitedReader(decompressed, MAX_PACKAGE_TAR_BYTES)
        coordinate = None
        with open_cache_tar(reader) as package:
            for entry in package:
                manifest_path = PurePosixPath(entry.name)
                if (
                    len(manifest_path.parts) != 2
                    or manifest_path.is_absolute()
                    or manifest_path.parts[0] == ".."
                    or manifest_path.name != "package.json"
                ):
                    continue
                if coordinate or not entry.isfile() or entry.size > MAX_PACKAGE_JSON_BYTES:
                    raise ValueError("Ambiguous or unsupported package.json")
                manifest = json.load(package.extractfile(entry))
                if not isinstance(manifest, dict):
                    raise ValueError("Unrecognized package.json")
                name, version = manifest.get("name"), manifest.get("version")
                if not (
                    isinstance(name, str) and len(name) <= 214 and PACKAGE_NAME.fullmatch(name)
                    and isinstance(version, str) and len(version) <= 256 and PACKAGE_VERSION.fullmatch(version)
                ):
                    raise ValueError("Invalid npm coordinate")
                coordinate = f"npm:{name}@{version}"
        reader.drain()
    if coordinate is None:
        raise ValueError("Missing package.json")
    return coordinate


@dataclass
class ArchiveScan:
    scan_status: str
    packages: list[str]
    manifest_complete: bool = False


def is_outside_metadata(parts):
    name = parts[-1]
    return (
        name in {"package-lock.json", "npm-shrinkwrap.json"}
        or parts[-2:] == (".npm", "_update-notifier-last-checked")
        or (len(parts) >= 3 and parts[-3:-1] == (".npm", "_logs") and name.endswith(".log"))
    )


def inspect_cache_member(archive, entry):
    parts = PurePosixPath(entry.name).parts
    if "_npx" in parts:
        return "partial", None
    if not parts:
        return "metadata", None
    if entry.isfile() and parts[-1].startswith("._"):
        with archive.extractfile(entry) as metadata:
            signature = metadata.read(len(APPLEDOUBLE_MAGIC))
        return ("metadata" if signature == APPLEDOUBLE_MAGIC else "unsupported"), None
    if "_cacache" not in parts:
        if entry.isdir() or (entry.isfile() and is_outside_metadata(parts)):
            return "metadata", None
        return "unsupported", None
    relative = parts[parts.index("_cacache") + 1 :]
    return inspect_cacache_member(archive, entry, relative)


def inspect_cacache_member(archive, entry, relative):
    if entry.isdir() or (relative and relative[0] == "index-v5" and entry.isfile()):
        return "scanned", None
    if not (entry.isfile() and relative and relative[0] == "content-v2"):
        return "partial", None

    with archive.extractfile(entry) as blob:
        signature = blob.peek(64)[:64]
        if not CONTENT_PATH.fullmatch("/".join(relative[1:])):
            return "partial", None
        if signature.startswith(GZIP_MAGIC):
            return "scanned", package_coordinate(blob)
        if signature.lstrip().startswith((b"{", b"[")):
            return "scanned", None
    return "partial", None


def scan_cache_stream(stream):
    packages = set()
    status = "unsupported"
    unsupported_contents = False
    reader = LimitedReader(stream, MAX_CACHE_TAR_BYTES)
    try:
        with open_cache_tar(reader) as archive:
            for entry in archive:
                try:
                    finding, coordinate = inspect_cache_member(archive, entry)
                except ARCHIVE_ERRORS:
                    status = "partial"
                    continue
                if finding == "unsupported":
                    unsupported_contents = True
                elif finding == "partial" or (finding == "scanned" and status == "unsupported"):
                    status = finding
                if coordinate:
                    packages.add(coordinate)
                if len(packages) >= MAX_COORDINATES:
                    raise ScanLimit
        reader.drain()
    except ARCHIVE_ERRORS:
        status = "partial"
    return ArchiveScan(status, sorted(packages), status == "scanned" and not unsupported_contents)


def scan_npm_tarballs(compressed):
    signature = compressed.peek(4)[:4]
    if signature.startswith(GZIP_MAGIC):
        stream = gzip.GzipFile(fileobj=compressed)
    elif signature == ZSTD_MAGIC:
        stream = zstd.ZstdFile(compressed, options={zstd.DecompressionParameter.window_log_max: 30})
    else:
        return ArchiveScan("unsupported", [])
    with stream:
        return scan_cache_stream(stream)


def list_objects(s3, config):
    object_limit = config.max_objects + 1
    pages = s3.get_paginator("list_objects_v2").paginate(
        Bucket=config.bucket, ExpectedBucketOwner=config.expected_bucket_owner, Prefix=config.prefix,
        PaginationConfig={"PageSize": min(1000, object_limit), "MaxItems": object_limit},
    )
    objects = [item for page in pages for item in page.get("Contents", [])]
    if len(objects) > config.max_objects:
        raise ValueError("Object limit exceeded. Use a narrower prefix or raise --max-objects.")
    return objects


def inspect_object(s3, config, item, observed_at):
    row = {
        "backend": "s3",
        "repository": "/".join(config.prefix.split("/")[1:3]),
        "s3_bucket": config.bucket,
        "s3_object_key": item["Key"],
        "s3_etag": item["ETag"],
        "s3_last_modified": item["LastModified"].isoformat(),
        "size_bytes": item["Size"],
        "observed_at": observed_at,
        "packages": [],
        "manifest_complete": False,
    }
    if item["Size"] > config.max_object_mib * MIB:
        return dict(row, scan_status="too_large")

    try:
        response = s3.get_object(
            Bucket=config.bucket, ExpectedBucketOwner=config.expected_bucket_owner, Key=item["Key"], IfMatch=item["ETag"],
        )
        with closing(response["Body"]) as body:
            if (
                response["ETag"] != item["ETag"]
                or response["LastModified"] != item["LastModified"]
                or response["ContentLength"] != item["Size"]
            ):
                return dict(row, scan_status="changed")
            scan = scan_npm_tarballs(BufferedReader(body))
    except ClientError as error:
        code = error.response["Error"]["Code"]
        status = "changed" if code in {"PreconditionFailed", "NoSuchKey", "404", "412"} else "unavailable"
        return dict(row, scan_status=status, scan_error=code)
    except BotoCoreError as error:
        return dict(row, scan_status="unavailable", scan_error=type(error).__name__)
    return {**row, **vars(scan), "s3_version_id": response.get("VersionId")}


def write_inventory(s3, config, output):
    observed_at = datetime.now(UTC).isoformat()
    items = list_objects(s3, config)
    statuses = Counter()
    complete_manifests = 0
    with TemporaryFile() as staging:
        with (
            gzip.GzipFile(fileobj=staging, mode="wb") as snapshot,
            ThreadPoolExecutor(max_workers=config.workers) as executor,
        ):
            rows = executor.map(lambda item: inspect_object(s3, config, item, observed_at), items)
            for row in rows:
                snapshot.write((json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8"))
                statuses[row["scan_status"]] += 1
                complete_manifests += int(row["manifest_complete"])
        staging.seek(0)
        copyfileobj(staging, output)
    return {
        "observed_at": observed_at, "objects": len(items), "scan_status": dict(statuses),
        "complete_manifests": complete_manifests,
    }


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("Must be a positive integer")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile")
    parser.add_argument("--region", default="eu-central-1")
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--expected-bucket-owner", required=True)
    parser.add_argument("--prefix", required=True, help="At least cache/OWNER/REPO/")
    parser.add_argument("--max-objects", default=250, type=positive_int)
    parser.add_argument("--max-object-mib", default=512, type=positive_int)
    parser.add_argument("--workers", default=2, type=positive_int)
    config = parser.parse_args()
    if not re.fullmatch(r"cache/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/.*", config.prefix):
        parser.error("--prefix must start with cache/OWNER/REPO/")
    if not re.fullmatch(r"\d{12}", config.expected_bucket_owner, re.ASCII):
        parser.error("--expected-bucket-owner must be a 12-digit AWS account ID")
    if sys.stdout.isatty():
        parser.error("Redirect stdout to a .json.gz file")
    try:
        session = boto3.Session(profile_name=config.profile, region_name=config.region)
        with closing(session.client("s3", config=Config(connect_timeout=10, read_timeout=60))) as s3:
            summary = write_inventory(s3, config, sys.stdout.buffer)
        print(json.dumps(summary, sort_keys=True), file=sys.stderr)
    except (BotoCoreError, ClientError, OSError, ValueError) as error:
        parser.exit(1, f"Failed to create inventory: {error}\n")


if __name__ == "__main__":
    main()
