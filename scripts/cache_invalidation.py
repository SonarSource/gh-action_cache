"""Plan or apply one purge pass over explicitly scoped CI cache archives."""

import argparse
import json
import re
import subprocess
import sys
import time
from collections import Counter
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from types import SimpleNamespace

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from scripts.s3_cache_inventory import PACKAGE_NAME, PACKAGE_VERSION, list_objects, positive_int


AWS_ERRORS = (BotoCoreError, ClientError)
INVENTORY_ERRORS = (*AWS_ERRORS, ValueError)
MISSING_S3 = {"404", "NotFound", "NoSuchKey"}
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
GITHUB_REF = re.compile(r"refs/(?:heads/[^\x00-\x20]+|pull/\d+/merge)")
BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
ACCOUNT = re.compile(r"\d{12}", re.ASCII)


class GitHubError(Exception):
    pass


BACKEND_ERRORS = (*AWS_ERRORS, GitHubError)


class WorkerArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


@dataclass(frozen=True)
class S3Scope:
    bucket: str
    account: str
    prefix: str


@dataclass(frozen=True)
class GitHubScope:
    ref: str
    key_prefix: str


@dataclass(frozen=True)
class Archive:
    backend: str
    key: str
    size: int
    bucket: str | None = None
    account: str | None = None
    etag: str | None = None
    modified: datetime | None = None
    s3_version: str | None = None
    cache_id: int | None = None
    ref: str | None = None
    github_version: str | None = None

    @property
    def identity(self):
        if self.backend == "s3":
            return self.backend, (self.bucket, self.key, self.etag, self.modified, self.size)
        return self.backend, (self.cache_id, self.key, self.ref, self.github_version)

    def describe(self):
        location = {"backend": self.backend, "size_bytes": self.size}
        if self.backend == "s3":
            return dict(location, s3_bucket=self.bucket, s3_object_key=self.key, s3_etag=self.etag,
                        s3_version_id=self.s3_version, s3_last_modified=self.modified.isoformat())
        return dict(location, github_cache_id=self.cache_id, github_cache_key=self.key,
                    github_cache_version=self.github_version, cache_ref=self.ref)


@dataclass(frozen=True)
class Evidence:
    affected: bool
    s3_versions: frozenset[str] = frozenset()


def error_code(error):
    if isinstance(error, ClientError):
        return error.response["Error"]["Code"]
    return type(error).__name__


def athena_query(package_count):
    conditions = " OR ".join("contains(packages, ?)" for _ in range(package_count))
    columns = """backend, s3_bucket, s3_object_key, s3_version_id, s3_etag, s3_last_modified,
                 size_bytes, github_cache_id, github_cache_key, github_cache_version, cache_ref"""
    return f"""
WITH observed AS (
    SELECT {columns}, packages, scan_status, manifest_complete
    FROM ci_cache_inventory
    WHERE lower(repository) = ?
)
SELECT {columns}, true AS affected FROM observed WHERE {conditions}
UNION ALL
SELECT {columns}, false AS affected FROM observed
WHERE manifest_complete AND scan_status = 'scanned' AND NOT ({conditions})
"""


def wait_for_query(athena, query_id, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = athena.get_query_execution(QueryExecutionId=query_id)["QueryExecution"]["Status"]
        if state["State"] == "SUCCEEDED":
            return
        if state["State"] in {"FAILED", "CANCELLED"}:
            raise ValueError(f"Athena query {query_id} ended in state {state['State']}")
        time.sleep(0.5)
    athena.stop_query_execution(QueryExecutionId=query_id)
    raise TimeoutError(f"Athena query {query_id} timed out")


def manifest_archive(row):
    if row["backend"] == "s3":
        if not all(row.get(name) for name in ("s3_bucket", "s3_object_key", "s3_etag", "s3_last_modified", "size_bytes")):
            raise ValueError("Cannot identify the S3 archive in a matching manifest")
        return Archive("s3", row["s3_object_key"], int(row["size_bytes"]), bucket=row["s3_bucket"],
                       etag=row["s3_etag"], modified=datetime.fromisoformat(row["s3_last_modified"]),
                       s3_version=row.get("s3_version_id"))
    if row["backend"] == "github" and all(row.get(name) for name in (
        "github_cache_id", "github_cache_key", "github_cache_version", "cache_ref",
    )):
        return Archive("github", row["github_cache_key"], int(row.get("size_bytes") or 0),
                       cache_id=int(row["github_cache_id"]), ref=row["cache_ref"], github_version=row["github_cache_version"])
    raise ValueError("Cannot identify the GitHub archive in a matching manifest")


def read_evidence(athena, query_id):
    evidence = {}
    unidentifiable_matches = 0
    pages = athena.get_paginator("get_query_results").paginate(QueryExecutionId=query_id)
    for page_index, page in enumerate(pages):
        result = page["ResultSet"]
        columns = [column["Name"] for column in result["ResultSetMetadata"]["ColumnInfo"]]
        for data in result["Rows"][1 if page_index == 0 else 0 :]:
            row = dict(zip(columns, (field.get("VarCharValue") for field in data["Data"]), strict=True))
            affected = row["affected"] == "true"
            try:
                archive = manifest_archive(row)
            except (TypeError, ValueError):
                unidentifiable_matches += int(affected)
                continue
            record_evidence(evidence, archive, affected)
    return evidence, unidentifiable_matches


def record_evidence(evidence, archive, affected):
    old = evidence.get(archive.identity, Evidence(False))
    versions = frozenset([archive.s3_version]) if archive.s3_version else frozenset()
    if affected and not old.affected:
        evidence[archive.identity] = Evidence(True, versions)
    elif affected == old.affected:
        evidence[archive.identity] = Evidence(affected, old.s3_versions | versions)


def lookup(athena, config):
    values = [config.repository.lower(), *config.package, *config.package]
    params = ["'" + value.replace("'", "''") + "'" for value in values]
    args = {
        "QueryString": athena_query(len(config.package)),
        "QueryExecutionContext": {"Catalog": "AwsDataCatalog", "Database": config.database},
        "WorkGroup": config.workgroup,
        "ExecutionParameters": params,
        "ResultReuseConfiguration": {"ResultReuseByAgeConfiguration": {"Enabled": False}},
    }
    if config.result_location:
        args["ResultConfiguration"] = {"OutputLocation": config.result_location}
    query_id = athena.start_query_execution(**args)["QueryExecutionId"]
    wait_for_query(athena, query_id, config.query_timeout)
    return query_id, *read_evidence(athena, query_id)


def list_s3(s3, limit, scope):
    config = SimpleNamespace(bucket=scope.bucket, expected_bucket_owner=scope.account, prefix=scope.prefix, max_objects=limit)
    return [
        Archive("s3", row["Key"], row["Size"], bucket=scope.bucket, account=scope.account,
                etag=row["ETag"], modified=row["LastModified"])
        for row in list_objects(s3, config)
    ]


def gh_cache(*args):
    try:
        return subprocess.run(["gh", "cache", *args], capture_output=True, check=True, timeout=60).stdout
    except (subprocess.SubprocessError, OSError) as error:
        raise GitHubError("GitHub cache request failed") from error


def list_github(repository, limit, scope):
    result = gh_cache("list", f"--repo=github.com/{repository}", f"--ref={scope.ref}", f"--key={scope.key_prefix}",
                      f"--limit={limit + 1}", "--json=id,key,ref,version,sizeInBytes")
    entries = json.loads(result)
    if len(entries) > limit:
        raise ValueError("GitHub cache count exceeded --max-archives")
    return [
        Archive("github", row["key"], row["sizeInBytes"], cache_id=row["id"], ref=row["ref"], github_version=row["version"])
        for row in entries
        if row["ref"] == scope.ref and row["key"].startswith(scope.key_prefix)
    ]


def live_inventory(s3, config):
    archives = {}
    failures = []
    for scope, read in [
        *((scope, partial(list_s3, s3, config.max_archives)) for scope in config.s3_scope),
        *((scope, partial(list_github, config.repository, config.max_archives)) for scope in config.github_scope),
    ]:
        try:
            for archive in read(scope):
                archives[archive.identity] = archive
        except (*BACKEND_ERRORS, ValueError) as error:
            failures.append({"scope": vars(scope), "error": error_code(error)})
        if len(archives) > config.max_archives:
            raise ValueError("Total live inventory exceeded --max-archives")
    return list(archives.values()), failures


def current_s3(s3, args):
    try:
        return s3.head_object(**args)
    except ClientError as error:
        if error_code(error) not in MISSING_S3:
            raise
        return None


def purge_s3(s3, archive, versions):
    args = {"Bucket": archive.bucket, "Key": archive.key, "ExpectedBucketOwner": archive.account}
    head = current_s3(s3, args)
    if head is None:
        return "already_absent"
    if (head["ETag"], head["LastModified"], head["ContentLength"]) != (archive.etag, archive.modified, archive.size):
        return "changed"
    if versions and head.get("VersionId") not in versions:
        return "changed"
    # Removing a specific version can uncover its predecessor. A conditional current delete preserves a delete marker.
    try:
        s3.delete_object(**args, IfMatch=head["ETag"])
    except ClientError as error:
        if error_code(error) in {"409", "412", "ConditionalRequestConflict", "PreconditionFailed"}:
            return "changed"
        raise
    return "deleted" if current_s3(s3, args) is None else "changed"


def purge_archive(s3, repository, archive, versions):
    if archive.backend == "s3":
        return purge_s3(s3, archive, versions)
    gh_cache("delete", f"--repo=github.com/{repository}", "--", str(archive.cache_id))
    return "deleted"


def evaluate_archive(s3, archive, evidence, config):
    known = evidence.get(archive.identity)
    if known and not known.affected:
        return None
    versions = known.s3_versions if known else frozenset()
    if len(versions) == 1:
        archive = replace(archive, s3_version=next(iter(versions)))
    reason = "package_match" if known else "unknown_contents"
    result = dict(archive.describe(), reason=reason)
    if not known and not config.include_unknown:
        return dict(result, status="needs_review")
    if not config.apply:
        return dict(result, status="would_delete")
    try:
        return dict(result, status=purge_archive(s3, config.repository, archive, versions))
    except BACKEND_ERRORS as error:
        return dict(result, status="failed", error=error_code(error))


def is_approved(identity, config):
    backend, location = identity
    if backend == "s3":
        bucket, key, *_ = location
        return any(s.bucket == bucket and key.startswith(s.prefix) for s in config.s3_scope)
    _, key, ref, _ = location
    return any(s.ref == ref and key.startswith(s.key_prefix) for s in config.github_scope)


def purge_pass(athena, s3, config):
    query_id, evidence, unidentifiable_matches = lookup(athena, config)
    archives, failures = live_inventory(s3, config)
    results = [result for archive in archives if (result := evaluate_archive(s3, archive, evidence, config))]
    counts = Counter(result["status"] for result in results)
    outside_scope = sum(known.affected and not is_approved(identity, config) for identity, known in evidence.items())
    retry_needed = any(counts[status] for status in ("failed", "changed", "needs_review"))
    incomplete = bool(failures or unidentifiable_matches or outside_scope or retry_needed)
    return {
        "athena_query_id": query_id,
        "status": "incomplete" if incomplete else "pending_writer_drain",
        "live_archives": len(archives),
        "unidentifiable_matches": unidentifiable_matches,
        "matches_outside_scope": outside_scope,
        "scope_failures": failures,
        "outcomes": dict(counts),
        "refill_bytes_estimate": sum(
            result["size_bytes"] for result in results if result["status"] in {"deleted", "would_delete"}
        ),
        "targets": results,
    }


def observe_writers(repository, run_ids):
    validate_repository(repository)
    observations = []
    for run_id in run_ids:
        try:
            if type(run_id) is not int or run_id < 1:
                raise ValueError("The workflow run ID must be a positive integer")
            result = subprocess.run(
                ["gh", "run", "view", f"--repo=github.com/{repository}", "--json=databaseId,attempt,status", "--", str(run_id)],
                capture_output=True, check=True, timeout=30,
            )
            data = json.loads(result.stdout)
            if not (data["databaseId"] == run_id and isinstance(data["attempt"], int) and data["attempt"] > 0
                    and isinstance(data["status"], str) and data["status"]):
                raise ValueError("Incomplete workflow run state")
            observations.append({"id": run_id, "attempt": data["attempt"], "status": data["status"]})
        except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as error:
            observations.append({"id": run_id, "status": "unavailable", "error": error_code(error)})
    return observations


def reconcile(athena, s3, config):
    started = time.monotonic()
    before = observe_writers(config.repository, config.writer_run_id)
    report = {
        "repository": config.repository,
        "packages": config.package,
        "phase": config.phase,
        "mode": "apply" if config.apply else "preview",
        "status": "pending_writer_drain",
        "writer_runs": before,
    }
    if all(run["status"] == "completed" for run in before):
        report.update(purge_pass(athena, s3, config))
        if before:
            after = observe_writers(config.repository, config.writer_run_id)
            report["writer_runs_after_pass"] = after
            if before == after and report["status"] != "incomplete":
                report["status"] = "pending_restore_verification"
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return report


def validate_repository(repository):
    if not REPOSITORY.fullmatch(repository) or any(part in {".", ".."} for part in repository.split("/")):
        raise ValueError("--repository must be OWNER/REPO")


def validate_coordinates(packages):
    if len(packages) > 20:
        raise ValueError("Supply at most twenty package versions per pass")
    for coordinate in packages:
        name, separator, version = coordinate.removeprefix("npm:").rpartition("@")
        if not (coordinate.startswith("npm:") and separator and PACKAGE_NAME.fullmatch(name)
                and PACKAGE_VERSION.fullmatch(version) and len(name) <= 214 and len(version) <= 256):
            raise ValueError("Each package must be an exact npm:name@version coordinate")


def parse_config():
    parser = WorkerArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--package", required=True, action="append")
    parser.add_argument("--database", required=True)
    parser.add_argument("--workgroup", required=True)
    parser.add_argument("--result-location")
    parser.add_argument("--query-timeout", type=positive_int, default=90)
    parser.add_argument("--profile")
    parser.add_argument("--region", default="eu-central-1")
    parser.add_argument("--s3-scope", action="append", nargs=3, default=[], metavar=("BUCKET", "ACCOUNT", "PREFIX"))
    parser.add_argument("--github-scope", action="append", nargs=2, default=[], metavar=("REF", "KEY_PREFIX"))
    parser.add_argument("--max-archives", type=positive_int, default=500)
    parser.add_argument("--include-unknown", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--phase", choices=["initial", "reconcile"], default="initial")
    parser.add_argument("--writer-run-id", type=positive_int, action="append", default=[],
                        help="Admitted GitHub Actions workflow run to check before reconciliation; repeat for every run")
    config = parser.parse_args()
    try:
        validate_coordinates(config.package)
        validate_repository(config.repository)
        if not (config.s3_scope or config.github_scope):
            raise ValueError("Specify at least one approved backend scope")
        if config.writer_run_id and config.phase != "reconcile":
            raise ValueError("--writer-run-id requires --phase reconcile")
        config.writer_run_id = list(dict.fromkeys(config.writer_run_id))
        prefix = f"cache/{config.repository}/"
        config.s3_scope = [S3Scope(*values) for values in config.s3_scope]
        config.github_scope = [GitHubScope(*values) for values in config.github_scope]
        if any(not (BUCKET.fullmatch(s.bucket) and ACCOUNT.fullmatch(s.account) and s.prefix.startswith(prefix))
               for s in config.s3_scope):
            raise ValueError("Each S3 scope needs a bucket, owner account and prefix under the specified repository")
        if any(not GITHUB_REF.fullmatch(s.ref) for s in config.github_scope):
            raise ValueError("Each GitHub scope needs an exact branch or pull request ref")
    except ValueError as error:
        parser.error(str(error))
    return config


def main():
    config = parse_config()
    try:
        session = boto3.Session(profile_name=config.profile, region_name=config.region)
        options = Config(connect_timeout=10, read_timeout=60)
        with ExitStack() as stack:
            athena = stack.enter_context(closing(session.client("athena", config=options)))
            s3 = stack.enter_context(closing(session.client("s3", config=options))) if config.s3_scope else None
            report = reconcile(athena, s3, config)
    except (*INVENTORY_ERRORS, OSError) as error:
        print(f"Cache invalidation could not start: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, separators=(",", ":")))
    retry = report["status"] == "incomplete" or (
        config.phase == "reconcile" and report["status"] == "pending_writer_drain"
    )
    return 2 if config.apply and retry else 0


if __name__ == "__main__":
    sys.exit(main())
