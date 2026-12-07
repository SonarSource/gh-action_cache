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
    "s3://${CATALOG_BUCKET}/cache-inventory/sonar-dummy-dev.json.gz" \
    --profile cache-inventory-publisher
```

Repeat for each bucket and repository you want to query. Give each non-overlapping source prefix a stable, unique destination filename.
Serialize refreshes for the same scope and upload the resulting file only after a successful scan. A successful scan of an empty scope
produces an empty gzip snapshot. A listing error or an exceeded object count exits nonzero before emitting a payload.

The defaults are 250 objects per prefix and 512 MiB per object. Limit download work by using a narrower prefix or tune
`--max-objects`, `--max-object-mib`, and `--workers` for your runner. The scanner streams archives without extracting files to disk or
executing package code. It writes the JSON summary to stderr.

## Query the catalog

Create an Athena database or choose an existing one. Substitute the catalog bucket in
[create_s3_cache_inventory.sql](../scripts/athena/create_s3_cache_inventory.sql) and execute the DDL once. Keep query output outside
the inventory location.

### Find and download an archive in the AWS Console

1. Open the [Athena console](https://console.aws.amazon.com/athena/) in the account and Region that hold the inventory catalog.
   In **Query editor**, choose your workgroup, the `AwsDataCatalog` data source, and the database containing `s3_cache_inventory`.
   If the workgroup requires you to specify a result location, set one under **Settings** before running the query.
2. Paste [find_s3_cache_package.sql](../scripts/athena/find_s3_cache_package.sql) into **Editor** and choose **Run**.
   In **Enter parameters**, enter an exact package coordinate with single quotes, for example `'npm:is-odd@3.0.1'`. Choose **Run**
   again. [AWS guide to Athena execution parameters][athena-execution-parameters]
3. In **Results**, copy `s3_bucket` and the entire `s3_object_key` from a matching row. Keep `s3_version_id`, `s3_etag` and
   `s3_last_modified` with the key so you can identify the same object later.
4. Open the [S3 console](https://console.aws.amazon.com/s3/) and select that bucket under **General purpose buckets**.
   On **Objects**, search by the full key and select the exact match. If the row includes a version ID, turn on **Show versions**
   and select that version. Otherwise, compare the object's ETag and last-modified time with the Athena result. Refresh the inventory
   if the object is missing or its identity has changed.
5. Choose **Download** to save the cache archive that contains the package tarball.
   [AWS guide to downloading S3 objects](https://docs.aws.amazon.com/AmazonS3/latest/userguide/download-objects.html)

### Query from a script

Submit [find_s3_cache_package.sql](../scripts/athena/find_s3_cache_package.sql) with an Athena execution parameter. The string
parameter includes SQL single quotes. If the workgroup specifies its query result location, omit `--result-configuration`.

```bash
query_id=$(aws athena start-query-execution \
  --query-string file://scripts/athena/find_s3_cache_package.sql \
  --query-execution-context "Database=${ATHENA_DATABASE}" \
  --work-group "$ATHENA_WORKGROUP" \
  --result-configuration "OutputLocation=s3://${CATALOG_BUCKET}/athena-results/" \
  --execution-parameters "'npm:is-odd@3.0.1'" \
  --query QueryExecutionId --output text)

aws athena get-query-execution --query-execution-id "$query_id" \
  --query 'QueryExecution.Status'
# After State is SUCCEEDED, fetch the bucket, exact key and object identity.
aws athena get-query-results --query-execution-id "$query_id"
```

Matches can come from a partial scan if the scanner verified the listed tarball before encountering unsupported or unreadable contents.
To see the unknowns, query the same snapshot:

```sql
SELECT s3_bucket, s3_object_key, scan_status, scan_error, observed_at
FROM s3_cache_inventory
WHERE scan_status <> 'scanned';
```

`scanned` covers npm cacache tarballs within the archive. Other layouts, including installed dependencies, other package managers,
and native GitHub-only archives, need their own inventory. `partial` signals that at least part of the inspected layout could not
be assessed. `unsupported`, `too_large`, `changed`, and `unavailable` identify objects whose contents are unknown. A zero-row
lookup only covers currently published snapshots and their supported contents.

The table describes objects observed during each scan. Refresh on the cadence your workflow needs and use a live
`aws s3api head-object --bucket … --key … --if-match …` check before acting on a result. Use the returned version ID when present,
and compare the live version, ETag, and last-modified time with the row to detect replacement or expiry.
The inventory only lists current objects. Historical versions require a separate inventory.

[athena-execution-parameters]:
  https://docs.aws.amazon.com/athena/latest/ug/querying-with-prepared-statements-running-queries-with-execution-parameters-in-the-athena-console.html
