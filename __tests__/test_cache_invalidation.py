import json
import io
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import boto3
from botocore.stub import Stubber

from scripts import cache_invalidation as worker


REPOSITORY = "Org/repo"
S3_SCOPE = worker.S3Scope("fixture-cache", "123456789012", "cache/Org/repo/")
GITHUB_SCOPE = worker.GitHubScope("refs/heads/main", "npm-")
MODIFIED = datetime(2026, 12, 7, tzinfo=UTC)
TARGET = worker.Archive(
    "s3", "cache/Org/repo/npm-target", 42, bucket=S3_SCOPE.bucket,
    account=S3_SCOPE.account, etag='"etag"', modified=MODIFIED,
)
GITHUB_TARGET = worker.Archive("github", "npm-target", 43, cache_id=1234, ref=GITHUB_SCOPE.ref, github_version="abc")


class PlanTests(unittest.TestCase):
    def config(self, **settings):
        defaults = {
            "repository": REPOSITORY, "package": ["npm:is-odd@3.0.1"], "s3_scope": [S3_SCOPE],
            "github_scope": [GITHUB_SCOPE], "include_unknown": False, "apply": False, "phase": "initial",
        }
        return SimpleNamespace(**(defaults | settings))

    def test_reconciles_live_identities_and_preserves_proven_controls(self):
        replaced = replace(TARGET, etag='"new-etag"')
        control = replace(TARGET, key="cache/Org/repo/npm-control")
        retired = replace(GITHUB_TARGET, cache_id=1233)
        outside = replace(GITHUB_TARGET, cache_id=1235, ref="refs/heads/maintenance")
        evidence = {
            TARGET.identity: worker.Evidence(True),
            GITHUB_TARGET.identity: worker.Evidence(True),
            retired.identity: worker.Evidence(True),
            outside.identity: worker.Evidence(True),
            control.identity: worker.Evidence(False),
        }
        with (
            patch.object(worker, "lookup", return_value=("query-id", evidence, 0)),
            patch.object(worker, "live_inventory", return_value=([replaced, control, GITHUB_TARGET], [])),
            patch.object(worker, "purge_archive") as delete,
        ):
            report = worker.reconcile(None, None, self.config())
        delete.assert_not_called()
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["matches_outside_scope"], 1)
        self.assertEqual(report["outcomes"], {"needs_review": 1, "would_delete": 1})
        self.assertEqual(report["refill_bytes_estimate"], 43)
        self.assertEqual(report["targets"][0]["s3_etag"], '"new-etag"')
        self.assertEqual(report["targets"][1]["github_cache_id"], 1234)

    def test_approved_unknown_fallback_and_partial_failure_remain_pending(self):
        with (
            patch.object(worker, "lookup", return_value=("fresh-query", {}, 0)),
            patch.object(worker, "live_inventory", return_value=([TARGET, GITHUB_TARGET], [])),
            patch.object(worker, "purge_archive", side_effect=["deleted", worker.GitHubError()]),
        ):
            report = worker.reconcile(None, None, self.config(include_unknown=True, apply=True, phase="reconcile"))
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["phase"], "reconcile")
        self.assertEqual(report["outcomes"], {"deleted": 1, "failed": 1})
        self.assertTrue(all(row["reason"] == "unknown_contents" for row in report["targets"]))

    def test_partially_scanned_positive_wins_over_negative_evidence(self):
        evidence = {}
        worker.record_evidence(evidence, replace(TARGET, s3_version="v1"), False)
        worker.record_evidence(evidence, replace(TARGET, s3_version="v2"), True)
        worker.record_evidence(evidence, replace(TARGET, s3_version="v3"), False)
        self.assertEqual(evidence[TARGET.identity], worker.Evidence(True, frozenset({"v2"})))

    def test_github_list_and_delete_use_approved_ref_and_exact_id(self):
        matched = {"key": "npm-target", "sizeInBytes": 43, "id": 1234, "ref": GITHUB_SCOPE.ref, "version": "abc"}
        sibling = dict(matched, id=1235, ref="refs/heads/maintenance")
        with patch.object(worker, "gh_cache", side_effect=[json.dumps([matched, sibling]), ""]) as cli:
            self.assertEqual(worker.list_github(REPOSITORY, 5, GITHUB_SCOPE), [GITHUB_TARGET])
            self.assertEqual(worker.purge_archive(None, REPOSITORY, GITHUB_TARGET, frozenset()), "deleted")
        cli.assert_called_with("delete", "--repo=github.com/Org/repo", "--", "1234")

    def test_athena_failure_does_not_read_or_delete_live_candidates(self):
        with (
            patch.object(worker, "lookup", side_effect=ValueError("query failed")),
            patch.object(worker, "live_inventory") as inventory,
        ):
            config = self.config(apply=True, include_unknown=True)
            with self.assertRaisesRegex(ValueError, "query failed"):
                worker.reconcile(None, None, config)
        inventory.assert_not_called()

    def test_query_uses_one_bound_value_per_repository_and_coordinate_occurrence(self):
        athena = Mock()
        athena.start_query_execution.return_value = {"QueryExecutionId": "query"}
        config = self.config(package=["npm:is-odd@3.0.1", "npm:@types/node@24.0.0"], database="db",
                             workgroup="primary", result_location=None, query_timeout=10)
        with patch.object(worker, "wait_for_query"), patch.object(worker, "read_evidence", return_value=({}, 0)):
            worker.lookup(athena, config)
        args = athena.start_query_execution.call_args.kwargs
        self.assertEqual(args["QueryString"].count("?"), 5)
        self.assertIn("WHERE manifest_complete AND scan_status = 'scanned'", args["QueryString"])
        expected_packages = ["'npm:is-odd@3.0.1'", "'npm:@types/node@24.0.0'"]
        self.assertEqual(args["ExecutionParameters"], ["'org/repo'", *expected_packages, *expected_packages])
        self.assertFalse(args["ResultReuseConfiguration"]["ResultReuseByAgeConfiguration"]["Enabled"])

    def test_malformed_invocation_exits_with_startup_error(self):
        with patch("sys.argv", ["cache_invalidation", "--apply"]), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                worker.parse_config()
        self.assertEqual(error.exception.code, 1)


class S3PurgeTests(unittest.TestCase):
    def setUp(self):
        self.s3 = boto3.client("s3", region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing")
        self.addCleanup(self.s3.close)
        self.stubber = Stubber(self.s3)
        self.stubber.activate()
        self.addCleanup(self.stubber.deactivate)
        self.head_args = {"Bucket": TARGET.bucket, "Key": TARGET.key, "ExpectedBucketOwner": TARGET.account}
        self.delete_args = dict(self.head_args, IfMatch=TARGET.etag)
        self.metadata = {"ETag": TARGET.etag, "LastModified": TARGET.modified, "ContentLength": TARGET.size, "VersionId": "v2"}

    def test_delete_current_preserves_version_history_and_checks_current_key(self):
        self.stubber.add_response("head_object", self.metadata, self.head_args)
        self.stubber.add_response("delete_object", {"DeleteMarker": True}, self.delete_args)
        self.stubber.add_client_error("head_object", service_error_code="404", expected_params=self.head_args)
        self.assertEqual(worker.purge_s3(self.s3, TARGET, {"v2"}), "deleted")
        self.stubber.assert_no_pending_responses()

    def test_replacement_is_never_deleted_with_the_old_manifest(self):
        self.stubber.add_response("head_object", self.metadata, self.head_args)
        self.assertEqual(worker.purge_s3(self.s3, TARGET, {"v1"}), "changed")
        self.stubber.assert_no_pending_responses()

    def test_precondition_failure_is_left_for_reconciliation(self):
        self.stubber.add_response("head_object", self.metadata, self.head_args)
        self.stubber.add_client_error("delete_object", service_error_code="PreconditionFailed", expected_params=self.delete_args)
        self.assertEqual(worker.purge_s3(self.s3, TARGET, {"v2"}), "changed")
        self.stubber.assert_no_pending_responses()
