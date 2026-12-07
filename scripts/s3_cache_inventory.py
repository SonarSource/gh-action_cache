"""Build an Athena-readable snapshot of npm tarballs stored in S3 cache archives."""

import argparse
import gzip
import json
import re
import subprocess
import sys
import tarfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from compression import zstd
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from shutil import copyfileobj
from tempfile import TemporaryDirectory, TemporaryFile
from urllib.parse import unquote
from zlib import error as ZlibError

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


class AwsError(Exception):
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
                if PurePosixPath(entry.name).parts != ("package", "package.json"):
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


def inspect_cache_member(archive, entry):
    parts = PurePosixPath(entry.name).parts
    if "_npx" in parts:
        return "partial", None
    if "_cacache" not in parts:
        return "unsupported", None
    relative = parts[parts.index("_cacache") + 1 :]
    if entry.isdir() or (relative and relative[0] != "content-v2"):
        return "scanned", None
    if not entry.isfile() or not relative:
        return "partial", None

    with archive.extractfile(entry) as blob:
        signature = blob.peek(64)[:64]
        if parts[-1].startswith("._") and signature.startswith(APPLEDOUBLE_MAGIC):
            return "scanned", None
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
    reader = LimitedReader(stream, MAX_CACHE_TAR_BYTES)
    try:
        with open_cache_tar(reader) as archive:
            for entry in archive:
                try:
                    finding, coordinate = inspect_cache_member(archive, entry)
                except ARCHIVE_ERRORS:
                    status = "partial"
                    continue
                if finding == "partial" or status == "unsupported":
                    status = finding
                if coordinate:
                    packages.add(coordinate)
                if len(packages) >= MAX_COORDINATES:
                    raise ScanLimit
        reader.drain()
    except ARCHIVE_ERRORS:
        status = "partial"
    return status, sorted(packages)


def scan_npm_tarballs(path):
    with path.open("rb") as compressed:
        signature = compressed.peek(4)[:4]
        if signature.startswith(GZIP_MAGIC):
            stream = gzip.GzipFile(fileobj=compressed)
        elif signature == ZSTD_MAGIC:
            stream = zstd.ZstdFile(compressed, options={zstd.DecompressionParameter.window_log_max: 30})
        else:
            return "unsupported", []
        with stream:
            return scan_cache_stream(stream)


def aws_call(config, operation, request, archive=None):
    command = ["aws", f"--region={config.region}", "--no-cli-pager", "--no-cli-auto-prompt", "--output=json"]
    if config.profile:
        command.append(f"--profile={config.profile}")
    request = dict(request, Bucket=config.bucket, ExpectedBucketOwner=config.expected_bucket_owner)
    command.extend(["s3api", operation, f"--cli-input-json={json.dumps(request)}"])
    if archive is None:
        command.append("--no-paginate")
    else:
        command.append(str(archive))
    try:
        result = subprocess.run(
            command, capture_output=True, check=True, timeout=600,
        )
    except subprocess.CalledProcessError as error:
        match = re.search(rb"An error occurred \(([\w]+)\)", error.stderr)
        code = match.group(1).decode("ascii") if match else "CliError"
        raise AwsError(code) from None
    except subprocess.TimeoutExpired:
        raise AwsError("Timeout") from None
    return json.loads(result.stdout)


def list_objects(config):
    objects = []
    request = {"Prefix": config.prefix, "EncodingType": "url"}
    while True:
        request["MaxKeys"] = min(1000, config.max_objects + 1 - len(objects))
        page = aws_call(config, "list-objects-v2", request)
        objects.extend(page.get("Contents", []))
        if len(objects) > config.max_objects or (len(objects) == config.max_objects and page["IsTruncated"]):
            raise ValueError("Object limit exceeded. Use a narrower prefix or raise --max-objects.")
        if not page["IsTruncated"]:
            return objects
        request["ContinuationToken"] = page["NextContinuationToken"]


def inspect_object(config, item, observed_at):
    key = unquote(item["Key"], errors="strict")
    row = {
        "backend": "s3",
        "repository": "/".join(config.prefix.split("/")[1:3]),
        "s3_bucket": config.bucket,
        "s3_object_key": key,
        "s3_etag": item["ETag"],
        "s3_last_modified": item["LastModified"],
        "size_bytes": item["Size"],
        "observed_at": observed_at,
        "packages": [],
    }
    if item["Size"] > config.max_object_mib * MIB:
        return dict(row, scan_status="too_large")

    with TemporaryDirectory(prefix="s3-cache-archive-") as temp:
        archive = Path(temp) / "cache.tar"
        try:
            response = aws_call(
                config, "get-object", {"Key": key, "IfMatch": item["ETag"]}, archive,
            )
        except AwsError as error:
            status = "changed" if str(error) in {"PreconditionFailed", "NoSuchKey", "404", "412"} else "unavailable"
            return dict(row, scan_status=status, scan_error=str(error))
        if (
            response["ETag"] != item["ETag"]
            or response["LastModified"] != item["LastModified"]
            or response["ContentLength"] != item["Size"]
        ):
            return dict(row, scan_status="changed")

        status, packages = scan_npm_tarballs(archive)
        return dict(row, scan_status=status, packages=packages, s3_version_id=response.get("VersionId"))


def write_inventory(config, output):
    observed_at = datetime.now(UTC).isoformat()
    items = list_objects(config)
    statuses = Counter()
    with TemporaryFile() as staging:
        with (
            gzip.GzipFile(fileobj=staging, mode="wb") as snapshot,
            ThreadPoolExecutor(max_workers=config.workers) as executor,
        ):
            rows = executor.map(lambda item: inspect_object(config, item, observed_at), items)
            for row in rows:
                snapshot.write((json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8"))
                statuses[row["scan_status"]] += 1
        staging.seek(0)
        copyfileobj(staging, output)
    return {"observed_at": observed_at, "objects": len(items), "scan_status": dict(statuses)}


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
        print(json.dumps(write_inventory(config, sys.stdout.buffer), sort_keys=True), file=sys.stderr)
    except (AwsError, OSError, ValueError) as error:
        parser.exit(1, f"Failed to create inventory: {error}\n")


if __name__ == "__main__":
    main()
