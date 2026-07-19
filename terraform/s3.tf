# Bucket for processed CSVs + Glacier transition. The only non-kops infra
# in this exercise, kept deliberately minimal.
terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = "us-east-1"
}

variable "bucket_name" {
  # S3 names are global; override if taken. Must match app.s3Bucket in
  # helm/values-prod.yaml.
  default = "soh-csv-archive"
}

resource "aws_s3_bucket" "processed" {
  bucket = var.bucket_name
}

resource "aws_s3_bucket_public_access_block" "processed" {
  bucket                  = aws_s3_bucket.processed.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "processed" {
  bucket = aws_s3_bucket.processed.id

  rule {
    id     = "archive-to-glacier"
    status = "Enabled"

    # Matches the app's S3_PREFIX (uploads/ by default).
    filter {
      prefix = "uploads/"
    }

    transition {
      days          = 30
      storage_class = "GLACIER"
    }
  }
}
