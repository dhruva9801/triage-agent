variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "project" {
  type    = string
  default = "triage"
}

variable "api_image_uri" {
  description = "Full image reference for the API, pinned by digest (repo@sha256:...). Set by CI."
  type        = string
}

variable "worker_image_uri" {
  description = "Full image reference for the worker, pinned by digest. Set by CI."
  type        = string
}

variable "alert_email" {
  description = "Receives budget and DLQ alarms. Confirm the SNS subscription email after first apply."
  type        = string
  sensitive   = true
}

variable "monthly_budget_usd" {
  type    = number
  default = 15
}

variable "log_retention_days" {
  description = "Without an explicit log group, Lambda logs are kept forever and billed forever."
  type        = number
  default     = 14
}

variable "worker_timeout_seconds" {
  type    = number
  default = 300
}

# Configuration, not code: switching models is a one-line change, checked
# against the eval set before it ships.
variable "bedrock_model_id" {
  description = "Cross-Region inference profile the worker extracts with."
  type        = string
  default     = "us.anthropic.claude-haiku-4-5-20251001-v1:0"

  # iam.tf derives the underlying model from this ID, so it must be a
  # system-defined profile: <geo>.<provider>.<model>.
  validation {
    condition     = can(regex("^[a-z]+\\.[a-z0-9-]+\\.[a-z0-9.:-]+$", var.bedrock_model_id))
    error_message = "Must be an inference profile ID such as us.anthropic.claude-haiku-4-5-20251001-v1:0."
  }
}
