variable "subscription_id" {
  type        = string
  description = "Target subscription; passed explicitly so the CLI default is never used."
}

variable "resource_group_name" {
  type        = string
  description = "Existing, pre-tagged resource group (created with az group create)."
}

variable "server_name" {
  type        = string
  description = "Globally unique PostgreSQL Flexible Server name. Changing it replaces the server."
}

variable "postgres_sku_name" {
  type        = string
  default     = "GP_Standard_D2ds_v4"
  description = "Flexible Server SKU; zone-redundant HA needs General Purpose or Memory Optimized."
}

variable "ha_enabled" {
  type        = bool
  default     = true
  description = "Zone-redundant HA (primary in zone 1, standby in zone 2)."
}

variable "pg_admin_password" {
  type        = string
  sensitive   = true
  ephemeral   = true
  description = "Admin password (write-only: it never reaches the state file)."
}

variable "pg_admin_password_version" {
  type        = number
  default     = 1
  description = "Bump whenever pg_admin_password changes; write-only attributes are only re-sent when this changes."

  validation {
    condition     = var.pg_admin_password_version >= 1 && floor(var.pg_admin_password_version) == var.pg_admin_password_version
    error_message = "pg_admin_password_version must be a positive integer."
  }
}

variable "vm_size" {
  type        = string
  default     = "Standard_D2as_v7"
  description = "Size of the app VM."

  validation {
    condition     = can(regex("_v[2-9]$", var.vm_size))
    error_message = "vm_size must be a versioned size such as Standard_D2as_v7 (suffix _v2.._v9)."
  }
}

variable "vm_disk_controller" {
  type        = string
  default     = "NVMe"
  description = "v6/v7 sizes only support NVMe; set SCSI for older sizes."

  validation {
    condition     = contains(["NVMe", "SCSI"], var.vm_disk_controller)
    error_message = "vm_disk_controller must be NVMe or SCSI."
  }
}

variable "ssh_public_key_path" {
  type        = string
  description = "Path of the operator's SSH public key for azureuser."
}

variable "operator_cidr" {
  type        = string
  sensitive   = true
  description = "The operator's public IPv4 address as a /32; the only SSH source allowed."

  validation {
    condition = (
      can(cidrhost(var.operator_cidr, 0)) && endswith(var.operator_cidr, "/32")
      && !startswith(var.operator_cidr, "0.0.0.0")
    )
    error_message = "operator_cidr must be a single IPv4 address as a /32 (not 0.0.0.0/32)."
  }
}
