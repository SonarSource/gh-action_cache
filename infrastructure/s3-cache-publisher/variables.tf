variable "name" {
  description = "Name prefix for the publisher resources."
  type        = string
}

variable "source_bucket" {
  description = "Existing cache bucket in the module's AWS account and Region, with the approved cache prefix."
  type = object({
    name        = string
    prefix      = string
    kms_key_arn = optional(string)
  })

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.source_bucket.name)) && can(regex("^cache/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/)?$", var.source_bucket.prefix))
    error_message = "Supply a cache bucket name and the prefix cache/ or cache/OWNER/REPO/."
  }
}

variable "catalog" {
  description = "Existing private bucket that contains the shared Athena manifest dataset."
  type = object({
    bucket      = string
    account_id  = string
    kms_key_arn = optional(string)
  })

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.catalog.bucket)) && can(regex("^[0-9]{12}$", var.catalog.account_id)) && var.catalog.bucket != var.source_bucket.name
    error_message = "Supply a dedicated catalog bucket name and its 12-digit AWS account ID."
  }
}

variable "deployment_package" {
  description = "Immutable ZIP built from gh-action_cache and uploaded to S3 in the function's Region."
  type = object({
    bucket     = string
    key        = string
    version_id = optional(string)
  })
}

variable "permissions_boundary_arn" {
  description = "Permissions boundary for the publisher's IAM execution role."
  type        = string
}

variable "max_archive_mib" {
  description = "Maximum compressed archive size eligible for scanning, in MiB."
  type        = number
  default     = 512

  validation {
    condition     = var.max_archive_mib >= 1 && floor(var.max_archive_mib) == var.max_archive_mib
    error_message = "The scan limit must be a positive whole number of MiB."
  }
}
