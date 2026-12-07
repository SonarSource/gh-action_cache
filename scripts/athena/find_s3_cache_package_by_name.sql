WITH matching_archives AS (
    SELECT
        repository,
        s3_bucket,
        s3_object_key,
        s3_version_id,
        s3_etag,
        s3_last_modified,
        scan_status,
        observed_at,
        filter(packages, coordinate -> starts_with(coordinate, concat('npm:', ?, '@'))) AS matched_packages
    FROM s3_cache_inventory
    WHERE backend = 's3'
)
SELECT DISTINCT
    repository,
    s3_bucket,
    s3_object_key,
    s3_version_id,
    s3_etag,
    s3_last_modified,
    scan_status,
    observed_at,
    matched_packages
FROM matching_archives
WHERE cardinality(matched_packages) > 0
ORDER BY s3_bucket ASC, s3_object_key ASC;
