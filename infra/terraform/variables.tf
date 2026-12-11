variable "region" {
  type    = string
  default = "us-west-2"
}

variable "name" {
  type    = string
  default = "orderproof"
}

variable "image_tag" {
  type    = string
  default = "latest"
}

variable "api_count" {
  type    = number
  default = 1
}

# 0 by default: this build has only a broker SIMULATOR, so there is nothing real for workers to send to.
variable "worker_count" {
  type    = number
  default = 0
}

variable "broker_url" {
  type        = string
  default     = ""
  description = "Broker API base URL for the workers. Empty in this build (simulator only)."
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "db_multi_az" {
  type    = bool
  default = false
}

variable "receipt_retention_days" {
  type    = number
  default = 365
}
