output "vm_public_ip" {
  description = "Public IP of the app VM (sensitive: kept out of plan/apply logs)."
  value       = azurerm_public_ip.vm.ip_address
  sensitive   = true
}

output "postgres_fqdn" {
  description = "Private FQDN of the Flexible Server (resolves inside the VNet only)."
  value       = azurerm_postgresql_flexible_server.lab.fqdn
}

output "postgres_server_name" {
  description = "Flexible Server name, for az failover commands."
  value       = azurerm_postgresql_flexible_server.lab.name
}
