output "notification" {
  description = "Queue notification to add to the Terraform resource that manages the source bucket notifications."
  value = {
    queue_arn     = aws_sqs_queue.events.arn
    filter_prefix = var.source_bucket.prefix
    events        = ["s3:ObjectCreated:*", "s3:ObjectRemoved:*", "s3:LifecycleExpiration:*"]
  }
  depends_on = [aws_sqs_queue_policy.events]
}

output "publisher_role_arn" {
  description = "Role that reads the approved cache prefix and writes its manifest shards."
  value       = aws_iam_role.publisher.arn
}

output "dead_letter_queue_arn" {
  description = "Queue that receives notifications that could not be processed."
  value       = aws_sqs_queue.dead_letter.arn
}
