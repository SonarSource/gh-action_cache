SELECT DISTINCT
    repository,
    s3_bucket,
    s3_object_key,
    s3_version_id,
    s3_etag,
    s3_last_modified,
    scan_status,
    observed_at
FROM s3_cache_inventory
WHERE backend = 's3' AND contains(packages, ?)
ORDER BY s3_bucket ASC, s3_object_key ASC;
