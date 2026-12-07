terraform {
  required_version = ">= 1.9"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.27"
    }
  }
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  source_account  = data.aws_caller_identity.current.account_id
  source_arn      = "arn:${data.aws_partition.current.partition}:s3:::${var.source_bucket.name}"
  catalog_arn     = "arn:${data.aws_partition.current.partition}:s3:::${var.catalog.bucket}"
  manifest_prefix = "cache-inventory/published-s3/${local.source_account}/${var.source_bucket.name}/${var.source_bucket.prefix}"
  timeout_seconds = 180
}

resource "aws_sqs_queue" "dead_letter" {
  name                      = "${var.name}-dead-letter"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "events" {
  name                       = var.name
  visibility_timeout_seconds = 6 * local.timeout_seconds
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dead_letter.arn
    maxReceiveCount     = 5
  })
}

resource "aws_sqs_queue_redrive_allow_policy" "dead_letter" {
  queue_url = aws_sqs_queue.dead_letter.url
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.events.arn]
  })
}

resource "aws_sqs_queue_policy" "events" {
  queue_url = aws_sqs_queue.events.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "s3.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.events.arn
      Condition = {
        ArnEquals    = { "aws:SourceArn" = local.source_arn }
        StringEquals = { "aws:SourceAccount" = local.source_account }
      }
    }]
  })
}

resource "aws_cloudwatch_log_group" "publisher" {
  name              = "/aws/lambda/${var.name}"
  retention_in_days = 30
}

resource "aws_iam_role" "publisher" {
  name                 = var.name
  path                 = "/approles/"
  permissions_boundary = var.permissions_boundary_arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "publisher" {
  name = "publish-cache-inventory"
  role = aws_iam_role.publisher.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Effect   = "Allow"
          Action   = ["s3:ListBucket"]
          Resource = [local.source_arn, local.catalog_arn]
        },
        {
          Effect   = "Allow"
          Action   = ["s3:GetObject"]
          Resource = ["${local.source_arn}/${var.source_bucket.prefix}*"]
        },
        {
          Effect   = "Allow"
          Action   = ["s3:GetObject", "s3:PutObject"]
          Resource = ["${local.catalog_arn}/${local.manifest_prefix}*"]
        },
        {
          Effect   = "Allow"
          Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
          Resource = [aws_sqs_queue.events.arn]
        },
        {
          Effect   = "Allow"
          Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
          Resource = ["${aws_cloudwatch_log_group.publisher.arn}:*"]
        },
      ],
      var.source_bucket.kms_key_arn == null ? [] : [{
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = [var.source_bucket.kms_key_arn]
      }],
      var.catalog.kms_key_arn == null ? [] : [{
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = [var.catalog.kms_key_arn]
      }],
    )
  })
}

resource "aws_lambda_function" "publisher" {
  function_name     = var.name
  role              = aws_iam_role.publisher.arn
  runtime           = "python3.14"
  architectures     = ["x86_64"]
  handler           = "scripts.s3_cache_publisher.handler"
  memory_size       = 2048
  timeout           = local.timeout_seconds
  s3_bucket         = var.deployment_package.bucket
  s3_key            = var.deployment_package.key
  s3_object_version = var.deployment_package.version_id

  environment {
    variables = {
      CACHE_SOURCE_BUCKET  = var.source_bucket.name
      CACHE_SOURCE_OWNER   = local.source_account
      CACHE_SOURCE_PREFIX  = var.source_bucket.prefix
      CACHE_CATALOG_BUCKET = var.catalog.bucket
      CACHE_CATALOG_OWNER  = var.catalog.account_id
      CACHE_MAX_OBJECT_MIB = tostring(var.max_archive_mib)
    }
  }

  depends_on = [aws_iam_role_policy.publisher]
}

resource "aws_lambda_event_source_mapping" "events" {
  event_source_arn        = aws_sqs_queue.events.arn
  function_name           = aws_lambda_function.publisher.arn
  batch_size              = 1
  function_response_types = ["ReportBatchItemFailures"]

  scaling_config {
    maximum_concurrency = 4
  }
}
