# Find npm package tarballs in S3 caches with Athena

The inventory reads the bytes stored by the S3 cache backend. It can find npm tarballs inherited from earlier restores or imported
from GitHub. It reads the `package.json` inside each tarball in npm's `_cacache/content-v2` directory. Each coordinate looks like
`npm:is-odd@3.0.1` or `npm:@scope/name@1.2.3`.

## Build and publish a snapshot

Use Python 3.14+ and AWS CLI v2 in an environment with access to the source bucket. The scanner needs `s3:ListBucket` for the selected
prefix, `s3:GetObject` for the archives, and `kms:Decrypt` if the source uses AWS KMS. Run it with an inventory reader identity. Use a
catalog publisher identity for uploads and keep the catalog private because it contains repository names and package coordinates.

```bash
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install -r scripts/requirements-cache-inventory.txt

python scripts/s3_cache_inventory.py \
  --profile cache-inventory-reader \
  --bucket sonarsource-s3-cache-dev-bucket \
  --expected-bucket-owner "$CACHE_ACCOUNT_ID" \
  --prefix cache/SonarSource/sonar-dummy/ > sonar-dummy-dev.json.gz &&
  aws s3 cp sonar-dummy-dev.json.gz \
    "s3://${CATALOG_BUCKET}/cache-inventory-snapshots/sonar-dummy-dev.json.gz" \
    --profile cache-inventory-publisher
```

Repeat for each bucket and repository you want to query. Give each non-overlapping source prefix a stable, unique destination filename.
Serialize refreshes for the same scope and upload the resulting file only after a successful scan. A successful scan of an empty scope
produces an empty gzip snapshot. A listing error or an exceeded object count exits nonzero before emitting a payload.

The defaults are 250 objects per prefix and 512 MiB per object. Limit download work by using a narrower prefix or tune
`--max-objects`, `--max-object-mib`, and `--workers` for your runner. The scanner streams archives without extracting files to disk or
executing package code. It writes the JSON summary to stderr.

## Publish confirmed S3 saves automatically

Build the deployment ZIP from the repository root with Python and pip.

```bash
python scripts/build_s3_cache_publisher.py /tmp/s3-cache-publisher.zip
```

Upload the ZIP to a deployment bucket in the cache bucket's Region. Use a key unique to the build, or supply the S3 version ID.
Deploy the [Terraform publisher module](../infrastructure/s3-cache-publisher/main.tf) in the source bucket's account and Region
with a role that can provision Lambda, SQS, IAM and CloudWatch Logs. Use one publisher per cache bucket and set the approved
source prefix. Point each publisher to the same private catalog bucket to query across cache buckets.

Add the module's `notification` output alongside existing notifications in the Terraform resource that manages the source
bucket. It specifies the queue ARN, prefix, and create, remove and lifecycle event types. Verify that a new cache object reaches
Athena before expanding the prefix.
[S3 notification setup](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ways-to-add-notification-config-to-bucket.html)

For a catalog in another account, give the module's `publisher_role_arn` bucket-level `s3:ListBucket` access and
`s3:GetObject` and `s3:PutObject` on its
`cache-inventory/published-s3/SOURCE_ACCOUNT/SOURCE_BUCKET/SOURCE_PREFIX` prefix in the catalog bucket policy.
When using customer-managed KMS keys, supply their ARNs and allow the publisher role to use them in the relevant key policies.
Give Athena separate read access to the catalog.

Each notification reconciles the current object, including multipart saves and copies created by GitHub-to-S3 imports.
The publisher replaces the manifest shard using an S3 precondition and retries failed scans and competing shard writes.
Keep manual snapshots of the same S3 scope outside the published location to avoid stale duplicate rows.

For existing objects or missed notifications, run the publisher from the repository root. Set the same values used by the
Terraform module and authenticate with an identity that can read the source and write its manifest shards.

| Variable | Value |
| --- | --- |
| `CACHE_SOURCE_BUCKET`, `CACHE_SOURCE_OWNER` | Source cache bucket and AWS account ID |
| `CACHE_SOURCE_PREFIX` | Approved prefix such as `cache/SonarSource/sonar-dummy/`. Defaults to `cache/` |
| `CACHE_CATALOG_BUCKET`, `CACHE_CATALOG_OWNER` | Dedicated private catalog bucket and its AWS account ID |
| `CACHE_MAX_OBJECT_MIB` | Maximum archive size to scan. Defaults to 512 MiB |

```bash
python -m scripts.s3_cache_publisher --profile cache-inventory-publisher \
  --prefix cache/SonarSource/sonar-dummy/ --max-objects 250
```

The backfill reconciles live and published keys, including expired entries. Use `--key` instead of `--prefix` to replay one
specific object. Monitor the queue age, dead-letter count and publisher outcomes before widening coverage. Each notification
uses a conditional catalog shard write. A current manifest lets the publisher skip reading the archive bytes.

## Query the catalog

Create an Athena database or choose an existing one. Substitute the catalog bucket in
[create_s3_cache_inventory.sql](../scripts/athena/create_s3_cache_inventory.sql) and execute the DDL once. Keep query output outside
the inventory location. Run the DDL with its default `cache-inventory/` prefix for automated publication. To query manual
snapshots, use a separate Athena database or table and set its location to `s3://CATALOG_BUCKET/cache-inventory-snapshots/`.

### Find and download an archive in the AWS Console

1. Open the [Athena console](https://console.aws.amazon.com/athena/) in the account and Region that hold the inventory catalog.
   In **Query editor**, choose your workgroup, the `AwsDataCatalog` data source, and the database containing `s3_cache_inventory`.
   If the workgroup requires you to specify a result location, set one under **Settings** before running the query.
2. Paste [find_s3_cache_package_by_name.sql](../scripts/athena/find_s3_cache_package_by_name.sql) into **Editor** and choose **Run**.
   In **Enter parameters**, enter the package name in single quotes, such as `'is-odd'` or `'@scope/name'`. Choose **Run** again.
   To search for a particular version, use [find_s3_cache_package.sql](../scripts/athena/find_s3_cache_package.sql) with a full
   coordinate such as `'npm:is-odd@3.0.1'`. [AWS guide to Athena execution parameters][athena-execution-parameters]
3. In **Results**, use `matched_packages` to see the versions in each archive when searching by name. Copy `s3_bucket` and
   the entire `s3_object_key` from a matching row. Keep `s3_version_id`, `s3_etag` and `s3_last_modified` with the key so
   you can identify the same object later.
4. Open the [S3 console](https://console.aws.amazon.com/s3/) and select that bucket under **General purpose buckets**.
   On **Objects**, search by the full key and select the exact match. If the row includes a version ID, turn on **Show versions**
   and select that version. Otherwise, compare the object's ETag and last-modified time with the Athena result. Refresh the inventory
   if the object is missing or its identity has changed.
5. Choose **Download** to save the cache archive that contains the package tarball.
   [AWS guide to downloading S3 objects](https://docs.aws.amazon.com/AmazonS3/latest/userguide/download-objects.html)

### Query from a script

Submit [find_s3_cache_package_by_name.sql](../scripts/athena/find_s3_cache_package_by_name.sql) with the quoted package name.
Each row includes the archive path and its matching package coordinates in `matched_packages`. For a particular version, use
[find_s3_cache_package.sql](../scripts/athena/find_s3_cache_package.sql) with a parameter such as `"'npm:is-odd@3.0.1'"`.
If the workgroup specifies its query result location, omit `--result-configuration`.

```bash
query_id=$(aws athena start-query-execution \
  --query-string file://scripts/athena/find_s3_cache_package_by_name.sql \
  --query-execution-context "Database=${ATHENA_DATABASE}" \
  --work-group "$ATHENA_WORKGROUP" \
  --result-configuration "OutputLocation=s3://${CATALOG_BUCKET}/athena-results/" \
  --execution-parameters "'is-odd'" \
  --query QueryExecutionId --output text)

aws athena get-query-execution --query-execution-id "$query_id" \
  --query 'QueryExecution.Status'
# After State is SUCCEEDED, fetch the bucket, exact key and object identity.
aws athena get-query-results --query-execution-id "$query_id"
```

Matches can come from a partial scan if the scanner verified the listed tarball before encountering unsupported or unreadable contents.
To see S3 archives with incomplete tarball scans, query the same snapshot.

```sql
SELECT s3_bucket, s3_object_key, scan_status, scan_error, observed_at
FROM s3_cache_inventory
WHERE backend = 's3' AND scan_status <> 'scanned';
```

`scanned` covers npm cacache tarballs within the archive. Other layouts, including installed dependencies, other package managers,
and native GitHub-only archives, need their own inventory. `partial` signals that at least part of the inspected layout could not
be assessed. `unsupported`, `too_large`, `changed`, and `unavailable` identify objects whose contents are unknown. A zero-row
lookup only covers currently published snapshots and their supported contents.

The table describes objects observed during each scan. Refresh on the cadence your workflow needs and use a live
`aws s3api head-object --bucket … --key … --if-match …` check before acting on a result. Use the returned version ID when present,
and compare the live version, ETag, and last-modified time with the row to detect replacement or expiry.
The inventory only lists current objects. Historical versions require a separate inventory.

## Plan and apply a scoped purge

Register [ci_cache_inventory](../scripts/athena/create_ci_cache_inventory.sql) over the shared manifest location. It reads the same
S3 snapshots and accepts GitHub manifests with `github_cache_id`, `github_cache_key`, `github_cache_version` and `cache_ref`.
Both backends use `packages` for exact coordinates. Negative evidence requires `manifest_complete = true` and
`scan_status = 'scanned'`. The S3 scanner sets this flag only when the archive contains supported cache contents and known metadata.
Mixed archives and older snapshots without the flag can establish a positive match and otherwise remain unknown.

```sql
SELECT s3_bucket, s3_object_key, scan_status, scan_error, observed_at
FROM ci_cache_inventory
WHERE backend = 's3' AND (scan_status IS DISTINCT FROM 'scanned' OR manifest_complete IS DISTINCT FROM true);
```

From the repository root, preview a purge for one repository and one or more exact npm package versions. List each reachable
branch or cache family in the approved scope, including fallback and GitHub import sources. Run with the existing Python environment.

```bash
python -m scripts.cache_invalidation \
  --profile cache-invalidation-worker \
  --repository SonarSource/sonar-dummy \
  --package npm:is-odd@3.0.1 \
  --database "$ATHENA_DATABASE" \
  --workgroup "$ATHENA_WORKGROUP" \
  --result-location "s3://${CATALOG_BUCKET}/athena-results/" \
  --s3-scope sonarsource-s3-cache-dev-bucket "$CACHE_ACCOUNT_ID" cache/SonarSource/sonar-dummy/ \
  --github-scope refs/heads/master npm-
```

- Repeat `--s3-scope` and `--github-scope` for additional approved prefixes and refs. The S3 prefix must start with
  `cache/OWNER/REPO/`. Pass an empty GitHub key prefix only to approve every cache on the selected ref.
- Add `--apply` to delete the currently observed matching archives. S3 uses a conditional delete against the current object.
  GitHub deletion uses the repository-scoped cache ID. Use a dedicated AWS worker role and authenticate `gh` with repository
  Actions access. Preview needs read permissions. Apply requires S3 delete and GitHub Actions write permissions.
- Add `--include-unknown` only for an approved broader purge of the explicit scopes. Archives with a complete, matching
  live identity and evidence that they omit the blocked package are preserved. A live archive missing that coverage is unknown.
- Fence new writes in the approved scope and record the eligible workflow runs, including ones pinned to older action versions.
  Rerun with `--phase reconcile` and repeat `--writer-run-id` for each admitted run in the repository. Active or unreadable
  runs return `pending_writer_drain` before the sweep. A run can finish with any conclusion. If an attempt changes during the
  pass, run reconciliation again. A sweep without run IDs leaves writer drain pending.
- Each sweep runs a fresh Athena query and reads the live inventories. The JSON report includes the query ID, candidate
  identities, outcome counts, elapsed time, and estimated refill bytes. Apply exits with status 2 for an incomplete sweep or
  pending writer drain during reconciliation, and status 1 if the worker cannot start.

The run checks cover the supplied IDs. Keep the writer fence in place while eligible readers verify that the affected restores
and imports miss and unaffected controls still hit. Older S3 versions require their own cleanup if physical removal is required.

[athena-execution-parameters]:
  https://docs.aws.amazon.com/athena/latest/ug/querying-with-prepared-statements-running-queries-with-execution-parameters-in-the-athena-console.html
