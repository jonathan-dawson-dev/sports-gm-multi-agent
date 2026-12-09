terraform {
  required_version = ">= 1.6.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.region
}

variable "region" {
  description = "AWS region"
  type        = string
  default     = "us-west-2"
}

variable "service_name" {
  description = "Service and resource prefix"
  type        = string
  default     = "sports-gm-multi-agent"
}

variable "image_uri" {
  description = "Container image URI in ECR (leave empty for initial infra bootstrap)"
  type        = string
  default     = ""
}

variable "alert_email" {
  description = "Optional email address for $10/month budget alerts"
  type        = string
  default     = ""
}

resource "aws_ecr_repository" "app" {
  name                 = var.service_name
  image_tag_mutability = "MUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_dynamodb_table" "cache" {
  name         = "nba_gm_cache"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"

  attribute {
    name = "pk"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

resource "aws_iam_role" "lambda_role" {
  name = "${var.service_name}-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
}

resource "aws_iam_role_policy" "lambda_least_privilege" {
  name = "${var.service_name}-least-privilege"
  role = aws_iam_role.lambda_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "BedrockInference"
        Effect = "Allow"
        Action = [
          "bedrock:InvokeModel",
          "bedrock:InvokeModelWithResponseStream",
        ]
        Resource = [
          "arn:aws:bedrock:*:*:foundation-model/*",
          "arn:aws:bedrock:*:*:inference-profile/*",
        ]
      },
      {
        Sid    = "DynamoDBCache"
        Effect = "Allow"
        Action = [
          "dynamodb:GetItem",
          "dynamodb:PutItem",
          "dynamodb:DeleteItem",
        ]
        Resource = aws_dynamodb_table.cache.arn
      },
      {
        Sid    = "CloudWatchAndXRay"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup",
          "logs:CreateLogStream",
          "logs:PutLogEvents",
          "xray:PutTraceSegments",
          "xray:PutTelemetryRecords",
        ]
        Resource = "*"
      }
    ]
  })
}

resource "aws_cloudwatch_log_group" "lambda_logs" {
  name              = "/aws/lambda/${var.service_name}"
  retention_in_days = 7
}

resource "aws_lambda_function" "app" {
  count                          = var.image_uri != "" ? 1 : 0
  function_name                  = var.service_name
  role                           = aws_iam_role.lambda_role.arn
  package_type                   = "Image"
  image_uri                      = var.image_uri
  architectures                  = ["arm64"]
  timeout                        = 60
  memory_size                    = 1024
  reserved_concurrent_executions = 2

  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      MODEL_PROVIDER  = "aws_bedrock"
      STORE_PROVIDER  = "dynamodb"
      DYNAMODB_TABLE  = aws_dynamodb_table.cache.name
      WORKER_MODEL    = "us.amazon.nova-2-lite-v1:0"
      SYNTHESIS_MODEL = "us.anthropic.claude-sonnet-4-6"
    }
  }

  depends_on = [
    aws_iam_role_policy.lambda_least_privilege,
    aws_cloudwatch_log_group.lambda_logs,
  ]
}

resource "aws_lambda_function_url" "app" {
  count              = var.image_uri != "" ? 1 : 0
  function_name      = aws_lambda_function.app[0].function_name
  authorization_type = "AWS_IAM"
}

resource "aws_budgets_budget" "monthly_cap" {
  name         = "${var.service_name}-monthly-budget"
  budget_type  = "COST"
  limit_amount = "10"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  dynamic "notification" {
    for_each = var.alert_email != "" ? [50, 90, 100] : []
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "PERCENTAGE"
      notification_type          = "ACTUAL"
      subscriber_email_addresses = [var.alert_email]
    }
  }
}

output "lambda_function_url" {
  description = "AWS Lambda Function URL (populated after image_uri is provided)"
  value       = var.image_uri != "" ? aws_lambda_function_url.app[0].function_url : ""
}

output "ecr_repository_url" {
  description = "ECR repository URL"
  value       = aws_ecr_repository.app.repository_url
}

output "dynamodb_table_name" {
  description = "DynamoDB cache table name"
  value       = aws_dynamodb_table.cache.name
}
