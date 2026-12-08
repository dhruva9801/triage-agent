# One role per function, least privilege, every role fenced by the
# permissions boundary from infra/bootstrap.

locals {
  # us.anthropic.claude-... -> anthropic.claude-...: the model behind the profile.
  bedrock_foundation_model = regex("^[a-z]+\\.(.+)$", var.bedrock_model_id)[0]
  bedrock_profile_arn      = "arn:aws:bedrock:${var.aws_region}:${local.account_id}:inference-profile/${var.bedrock_model_id}"
}

data "aws_iam_policy_document" "lambda_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# ---- api ------------------------------------------------------------------------

resource "aws_iam_role" "api" {
  name                 = "${var.project}-api"
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = local.boundary_arn
}

data "aws_iam_policy_document" "api" {
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.api.arn}:*"]
  }
  # Exactly the calls the posting routes make: no Scan, no DeleteItem.
  statement {
    sid       = "ReadWritePostings"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.main.arn]
  }
  # Write-only: the API stores posting text but never reads it back.
  statement {
    sid       = "StoreRawText"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.raw.arn}/raw/*"]
  }
  statement {
    sid       = "EnqueueWork"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.work.arn]
  }
}

resource "aws_iam_role_policy" "api" {
  name   = "api"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api.json
}

# ---- worker ---------------------------------------------------------------------

resource "aws_iam_role" "worker" {
  name                 = "${var.project}-worker"
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = local.boundary_arn
}

data "aws_iam_policy_document" "worker" {
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.worker.arn}:*"]
  }
  statement {
    sid = "ConsumeWorkQueue"
    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility",
      "sqs:GetQueueAttributes",
    ]
    resources = [aws_sqs_queue.work.arn]
  }
  # Claim, read and advance postings. No PutItem, Query, Scan or DeleteItem.
  statement {
    sid       = "AdvancePostings"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.main.arn]
  }
  # Read-only: the worker reads posting text but never writes it.
  statement {
    sid       = "ReadRawText"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.raw.arn}/raw/*"]
  }
  # One model, through one inference profile. The profile spreads requests
  # over several Regions, so the model is allowed in any Region, but only
  # when the call arrives through this profile. Converse is authorized as
  # InvokeModel; no streaming, so no InvokeModelWithResponseStream.
  statement {
    sid       = "InvokeViaInferenceProfile"
    actions   = ["bedrock:InvokeModel"]
    resources = [local.bedrock_profile_arn]
  }
  statement {
    sid       = "InvokeModelOnlyThroughProfile"
    actions   = ["bedrock:InvokeModel"]
    resources = ["arn:aws:bedrock:*::foundation-model/${local.bedrock_foundation_model}"]
    condition {
      test     = "StringEquals"
      variable = "bedrock:InferenceProfileArn"
      values   = [local.bedrock_profile_arn]
    }
  }
}

resource "aws_iam_role_policy" "worker" {
  name   = "worker"
  role   = aws_iam_role.worker.id
  policy = data.aws_iam_policy_document.worker.json
}
