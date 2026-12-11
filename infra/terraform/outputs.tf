output "alb_dns_name" {
  value = aws_lb.main.dns_name
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "db_address" {
  value = aws_db_instance.main.address
}

output "receipts_bucket" {
  value = aws_s3_bucket.receipts.bucket
}
