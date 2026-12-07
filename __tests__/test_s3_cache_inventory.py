import gzip
import io
import json
import tarfile
import tempfile
import unittest
from compression import zstd
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

from scripts import s3_cache_inventory as inventory


def tar_bytes(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name, data in entries.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    return output.getvalue()


def package_tarball(name, version):
    manifest = json.dumps({"name": name, "version": version}).encode()
    return gzip.compress(tar_bytes({"package/package.json": manifest, "package/index.js": b"module.exports = 1"}))


def cache_tar(entries, lock_version="3.0.1"):
    cacache = "home/runner/.npm/_cacache/content-v2/sha512/aa/bb"
    return tar_bytes({
        "package-lock.json": json.dumps({"dependencies": {"is-odd": lock_version}}).encode(),
        **{f"{cacache}/{index:0124x}": data for index, data in enumerate(entries)},
    })


class ArchiveTests(unittest.TestCase):
    def scan(self, data):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "archive"
            archive.write_bytes(data)
            return inventory.scan_npm_tarballs(archive)

    def test_reads_real_contents_in_both_cache_compressions(self):
        target = cache_tar([package_tarball("@scope/example", "1.2.3-beta.1"), package_tarball("is-odd", "3.0.1")])
        for compress in (gzip.compress, zstd.compress):
            with self.subTest(compress=compress):
                self.assertEqual(
                    self.scan(compress(target)),
                    ("scanned", ["npm:@scope/example@1.2.3-beta.1", "npm:is-odd@3.0.1"]),
                )

    def test_lockfile_does_not_establish_membership(self):
        control = cache_tar([b'{"dist-tags": {"latest": "3.0.1"}}', package_tarball("is-odd", "3.0.0")])
        self.assertEqual(self.scan(gzip.compress(control)), ("scanned", ["npm:is-odd@3.0.0"]))
        self.assertEqual(self.scan(gzip.compress(cache_tar([]))), ("unsupported", []))

    def test_retains_positive_matches_when_another_blob_is_corrupt(self):
        cache = cache_tar([b"\x1f\x8b truncated", package_tarball("is-odd", "3.0.1")])
        self.assertEqual(self.scan(gzip.compress(cache)), ("partial", ["npm:is-odd@3.0.1"]))

    def test_marks_invalid_tar_header_after_a_valid_member_partial(self):
        cache = bytearray(cache_tar([package_tarball("is-odd", "3.0.1")]))
        with tarfile.open(fileobj=io.BytesIO(cache)) as archive:
            last_entry = archive.getmembers()[-1]
            end = last_entry.offset_data + (last_entry.size + 511) // 512 * 512
        cache[end] = 1
        self.assertEqual(self.scan(gzip.compress(cache)), ("partial", ["npm:is-odd@3.0.1"]))

    def test_marks_decompression_limit_partial(self):
        cache = cache_tar([package_tarball("is-odd", "3.0.1")])
        with patch.object(inventory, "MAX_PACKAGE_TAR_BYTES", 512):
            self.assertEqual(self.scan(zstd.compress(cache)), ("partial", []))

    def test_ignores_appledouble_metadata_in_macos_cache(self):
        root = ".npm/_cacache/content-v2/sha512"
        cache = tar_bytes({
            f"{root}/._ab": b"\x00\x05\x16\x07 metadata",
            f"{root}/ab/cd/ef": package_tarball("is-odd", "3.0.1"),
        })
        self.assertEqual(self.scan(zstd.compress(cache)), ("scanned", ["npm:is-odd@3.0.1"]))


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.config = SimpleNamespace(
            bucket="fixture-cache", prefix="cache/Org/repo/", max_objects=10, workers=2,
            max_object_mib=1,
        )
        self.key = "cache/Org/repo/version/refs/heads/feature/foo/cache + %2F key"
        self.archive = gzip.compress(cache_tar([package_tarball("is-odd", "3.0.1")]))
        self.entry = {
            "Key": quote(self.key, safe="/"), "ETag": '"abc"', "Size": len(self.archive),
            "LastModified": "2026-12-07T00:00:00+00:00",
        }

    def test_paginates_and_preserves_exact_bucket_key_and_version(self):
        def aws(config, method, request, archive=None):
            if method == "list-objects-v2":
                if "ContinuationToken" not in request:
                    return {"IsTruncated": True, "NextContinuationToken": "token"}
                self.assertEqual(request["ContinuationToken"], "token")
                return {"Contents": [self.entry], "IsTruncated": False}
            self.assertEqual(method, "get-object")
            self.assertEqual(request["Key"], self.key)
            self.assertEqual(request["IfMatch"], self.entry["ETag"])
            archive.write_bytes(self.archive)
            return {**self.entry, "ContentLength": len(self.archive), "VersionId": "123"}

        output = io.BytesIO()
        with patch.object(inventory, "aws_call", side_effect=aws):
            summary = inventory.write_inventory(self.config, output)
        (line,) = gzip.decompress(output.getvalue()).splitlines()
        row = json.loads(line)
        self.assertEqual(summary["scan_status"], {"scanned": 1})
        self.assertEqual(row["s3_bucket"], self.config.bucket)
        self.assertEqual(row["s3_object_key"], self.key)
        self.assertEqual(row["s3_version_id"], "123")
        self.assertEqual(row["packages"], ["npm:is-odd@3.0.1"])

    def test_records_races_and_denied_reads_as_unknown(self):
        for error, expected in (("PreconditionFailed", "changed"), ("AccessDenied", "unavailable")):
            with self.subTest(error=error), patch.object(inventory, "aws_call", side_effect=inventory.AwsError(error)):
                row = inventory.inspect_object(self.config, self.entry, "now")
                self.assertEqual(row["scan_status"], expected)
                self.assertEqual(row["packages"], [])

    def test_listing_cap_does_not_emit_a_snapshot(self):
        self.config.max_objects = 1
        output = io.BytesIO()
        page = {"Contents": [self.entry], "IsTruncated": True, "NextContinuationToken": "token"}
        with patch.object(inventory, "aws_call", return_value=page), self.assertRaisesRegex(ValueError, "limit exceeded"):
            inventory.write_inventory(self.config, output)
        self.assertEqual(output.getvalue(), b"")

    def test_empty_scope_produces_valid_gzip_snapshot(self):
        output = io.BytesIO()
        with patch.object(inventory, "aws_call", return_value={"IsTruncated": False}):
            summary = inventory.write_inventory(self.config, output)
        self.assertEqual(summary["objects"], 0)
        self.assertEqual(gzip.decompress(output.getvalue()), b"")


if __name__ == "__main__":
    unittest.main()
