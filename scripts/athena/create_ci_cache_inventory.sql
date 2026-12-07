CREATE EXTERNAL TABLE IF NOT EXISTS ci_cache_inventory (
    backend string,
    repository string,
    s3_bucket string,
    s3_object_key string,
    s3_version_id string,
    s3_etag string,
    s3_last_modified string,
    size_bytes bigint,
    observed_at string,
    scan_status string,
    scan_error string,
    packages array<string>,
    github_cache_id bigint,
    github_cache_key string,
    github_cache_version string,
    cache_ref string,
    manifest_complete boolean
)
ROW FORMAT SERDE 'org.apache.hive.hcatalog.data.JsonSerDe'
STORED AS TEXTFILE
LOCATION 's3://YOUR-CATALOG-BUCKET/cache-inventory/';
