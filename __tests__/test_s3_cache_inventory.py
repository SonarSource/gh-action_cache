import gzip
import io
import json
import tarfile
import unittest
from compression import zstd
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import boto3
from botocore.stub import Stubber

from scripts import s3_cache_inventory as inventory


def tar_bytes(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name, data in entries.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    return output.getvalue()


def package_tarball(name, version, root="package"):
    manifest = json.dumps({"name": name, "version": version}).encode()
    return gzip.compress(tar_bytes({f"{root}/package.json": manifest, f"{root}/index.js": b"module.exports = 1"}))


def cache_tar(entries, lock_version="3.0.1"):
    cacache = "home/runner/.npm/_cacache/content-v2/sha512/aa/bb"
    return tar_bytes({
        "package-lock.json": json.dumps({"dependencies": {"is-odd": lock_version}}).encode(),
        **{f"{cacache}/{index:0124x}": data for index, data in enumerate(entries)},
    })


class ArchiveTests(unittest.TestCase):
    def scan(self, data):
        result = inventory.scan_npm_tarballs(io.BufferedReader(io.BytesIO(data)))
        return result.scan_status, result.packages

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

    def test_reads_npm_tarballs_with_a_nonstandard_root_directory(self):
        cache = cache_tar([package_tarball("@types/node", "24.0.0", root="node")])
        self.assertEqual(self.scan(gzip.compress(cache)), ("scanned", ["npm:@types/node@24.0.0"]))

    def test_ignores_nested_package_manifests(self):
        cache = cache_tar([package_tarball("is-odd", "3.0.1", root="package/vendor")])
        self.assertEqual(self.scan(gzip.compress(cache)), ("partial", []))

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

    def test_mixed_archive_is_incomplete_in_either_member_order(self):
        members = [
            (".npm/_cacache/content-v2/sha512/ab/cd/ef", package_tarball("is-odd", "3.0.0")),
            ("node_modules/is-odd/package.json", b'{"name":"is-odd","version":"3.0.1"}'),
        ]
        for entries in (members, members[::-1]):
            with self.subTest(entries=tuple(name for name, _ in entries)):
                cache = gzip.compress(tar_bytes(dict(entries)))
                result = inventory.scan_npm_tarballs(io.BufferedReader(io.BytesIO(cache)))
                self.assertEqual(result.scan_status, "scanned")
                self.assertEqual(result.packages, ["npm:is-odd@3.0.0"])
                self.assertFalse(result.manifest_complete)


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.config = SimpleNamespace(
            bucket="fixture-cache", prefix="cache/Org/repo/", max_objects=10, workers=2,
            max_object_mib=1, expected_bucket_owner="123456789012",
        )
        self.key = "cache/Org/repo/version/refs/heads/feature/foo/cache + %2F key"
        self.archive = gzip.compress(cache_tar([package_tarball("is-odd", "3.0.1")]))
        self.entry = {
            "Key": self.key, "ETag": '"abc"', "Size": len(self.archive),
            "LastModified": datetime(2026, 12, 7, tzinfo=UTC),
        }
        self.s3 = boto3.client("s3", region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing")
        self.addCleanup(self.s3.close)
        self.stubber = Stubber(self.s3)
        self.stubber.activate()
        self.addCleanup(self.stubber.deactivate)
        self.bucket_parameters = {"Bucket": self.config.bucket, "ExpectedBucketOwner": self.config.expected_bucket_owner}
        self.get_parameters = dict(self.bucket_parameters, Key=self.key, IfMatch=self.entry["ETag"])

    def test_paginates_and_preserves_exact_bucket_key_and_version(self):
        request = dict(self.bucket_parameters, Prefix=self.config.prefix, MaxKeys=11)
        self.stubber.add_response("list_objects_v2", {"IsTruncated": True, "NextContinuationToken": "token"}, request)
        self.stubber.add_response(
            "list_objects_v2", {"Contents": [self.entry], "IsTruncated": False}, dict(request, ContinuationToken="token"),
        )
        body = io.BytesIO(self.archive)
        response = {
            "ETag": self.entry["ETag"], "LastModified": self.entry["LastModified"],
            "ContentLength": len(self.archive), "VersionId": "123", "Body": body,
        }
        self.stubber.add_response("get_object", response, self.get_parameters)

        output = io.BytesIO()
        summary = inventory.write_inventory(self.s3, self.config, output)
        self.stubber.assert_no_pending_responses()
        self.assertTrue(body.closed)
        (line,) = gzip.decompress(output.getvalue()).splitlines()
        row = json.loads(line)
        self.assertEqual(summary["scan_status"], {"scanned": 1})
        self.assertEqual(summary["complete_manifests"], 1)
        self.assertEqual(row["s3_bucket"], self.config.bucket)
        self.assertEqual(row["s3_object_key"], self.key)
        self.assertEqual(row["s3_version_id"], "123")
        self.assertEqual(row["packages"], ["npm:is-odd@3.0.1"])
        self.assertTrue(row["manifest_complete"])

    def test_records_races_and_denied_reads_as_unknown(self):
        for error, expected in (("PreconditionFailed", "changed"), ("AccessDenied", "unavailable")):
            with self.subTest(error=error):
                self.stubber.add_client_error("get_object", service_error_code=error, expected_params=self.get_parameters)
                row = inventory.inspect_object(self.s3, self.config, self.entry, "now")
                self.assertEqual(row["scan_status"], expected)
                self.assertEqual(row["packages"], [])

    def test_listing_cap_does_not_emit_a_snapshot(self):
        self.config.max_objects = 1
        output = io.BytesIO()
        page = {"Contents": [self.entry, dict(self.entry, Key=f"{self.key}-another")], "IsTruncated": False}
        self.stubber.add_response("list_objects_v2", page, dict(self.bucket_parameters, Prefix=self.config.prefix, MaxKeys=2))
        with self.assertRaisesRegex(ValueError, "limit exceeded"):
            inventory.write_inventory(self.s3, self.config, output)
        self.assertEqual(output.getvalue(), b"")

    def test_empty_scope_produces_valid_gzip_snapshot(self):
        output = io.BytesIO()
        self.stubber.add_response("list_objects_v2", {"IsTruncated": False},
                                  dict(self.bucket_parameters, Prefix=self.config.prefix, MaxKeys=11))
        summary = inventory.write_inventory(self.s3, self.config, output)
        self.assertEqual(summary["objects"], 0)
        self.assertEqual(gzip.decompress(output.getvalue()), b"")


if __name__ == "__main__":
    unittest.main()
