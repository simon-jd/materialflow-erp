# Lab environment for the PostgreSQL Flexible Server zone-redundant HA failover drill
# (tests/failure/azure-pg-ha/, docs/evidence/azure-pg-ha-*). One VM runs the write path
# (erp-core, event-relay, Kafka, Redis) with Docker Compose; PostgreSQL is the managed service.
#
# The resource group is created outside Terraform (one `az group create` with owner/ttl tags, so an
# external reaper can delete it), and this root only fills it. Everything is destroyed by deleting the group.

terraform {
  required_version = ">= 1.11.0"
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.81"
    }
  }
  backend "local" {}
}

provider "azurerm" {
  subscription_id                 = var.subscription_id
  resource_provider_registrations = "none"
  features {}
}

data "azurerm_resource_group" "lab" {
  name = var.resource_group_name
}

locals {
  location = data.azurerm_resource_group.lab.location
  rg       = data.azurerm_resource_group.lab.name
  tags     = { project = "materialflow-pg-ha", purpose = "failover-drill" }
}

resource "azurerm_virtual_network" "lab" {
  name                = "vnet-mf-pgha"
  location            = local.location
  resource_group_name = local.rg
  address_space       = ["10.40.0.0/16"]
  tags                = local.tags
}

resource "azurerm_subnet" "app" {
  name                 = "snet-app"
  resource_group_name  = local.rg
  virtual_network_name = azurerm_virtual_network.lab.name
  address_prefixes     = ["10.40.1.0/24"]
}

resource "azurerm_subnet" "postgres" {
  name                 = "snet-postgres"
  resource_group_name  = local.rg
  virtual_network_name = azurerm_virtual_network.lab.name
  address_prefixes     = ["10.40.2.0/24"]
  delegation {
    name = "postgres-flexible"
    service_delegation {
      name    = "Microsoft.DBforPostgreSQL/flexibleServers"
      actions = ["Microsoft.Network/virtualNetworks/subnets/join/action"]
    }
  }
}

# Private access: on failover Azure repoints this zone's A record from the old primary to the
# promoted standby, so the client sees a DNS change (the JVM DNS cache matters here).
resource "azurerm_private_dns_zone" "postgres" {
  name                = "mfpgha.private.postgres.database.azure.com"
  resource_group_name = local.rg
  tags                = local.tags
}

resource "azurerm_private_dns_zone_virtual_network_link" "postgres" {
  name                  = "link-vnet-mf-pgha"
  resource_group_name   = local.rg
  private_dns_zone_name = azurerm_private_dns_zone.postgres.name
  virtual_network_id    = azurerm_virtual_network.lab.id
}

resource "azurerm_postgresql_flexible_server" "lab" {
  name                = var.server_name
  location            = local.location
  resource_group_name = local.rg
  version             = "17"
  sku_name            = var.postgres_sku_name
  storage_mb          = 32768
  storage_tier        = "P4"
  auto_grow_enabled   = false
  zone                = "1"

  dynamic "high_availability" {
    for_each = var.ha_enabled ? [1] : []
    content {
      mode                      = "ZoneRedundant"
      standby_availability_zone = "2"
    }
  }

  delegated_subnet_id           = azurerm_subnet.postgres.id
  private_dns_zone_id           = azurerm_private_dns_zone.postgres.id
  public_network_access_enabled = false

  administrator_login = "mfadmin"
  # Write-only + ephemeral variable: the password never reaches the state file.
  administrator_password_wo         = var.pg_admin_password
  administrator_password_wo_version = var.pg_admin_password_version

  backup_retention_days        = 7
  geo_redundant_backup_enabled = false
  tags                         = local.tags

  lifecycle {
    # After a failover the primary lives in the other zone; that is the point of the drill.
    ignore_changes = [zone, high_availability[0].standby_availability_zone]
  }

  depends_on = [azurerm_private_dns_zone_virtual_network_link.postgres]
}

resource "azurerm_postgresql_flexible_server_configuration" "lab" {
  for_each = {
    require_secure_transport = "on"
    log_connections          = "on"
    log_disconnections       = "on"
  }
  name      = each.key
  server_id = azurerm_postgresql_flexible_server.lab.id
  value     = each.value
}

resource "azurerm_postgresql_flexible_server_database" "materialflow" {
  name      = "materialflow"
  server_id = azurerm_postgresql_flexible_server.lab.id
  charset   = "UTF8"
  collation = "en_US.utf8"
}

resource "azurerm_network_security_group" "app" {
  name                = "nsg-mf-pgha-app"
  location            = local.location
  resource_group_name = local.rg
  tags                = local.tags

  security_rule {
    name                       = "ssh-from-operator"
    priority                   = 100
    direction                  = "Inbound"
    access                     = "Allow"
    protocol                   = "Tcp"
    source_port_range          = "*"
    destination_port_range     = "22"
    source_address_prefix      = var.operator_cidr
    destination_address_prefix = "*"
  }
}

resource "azurerm_subnet_network_security_group_association" "app" {
  subnet_id                 = azurerm_subnet.app.id
  network_security_group_id = azurerm_network_security_group.app.id
}

resource "azurerm_public_ip" "vm" {
  name                = "pip-mf-pgha-vm"
  location            = local.location
  resource_group_name = local.rg
  allocation_method   = "Static"
  sku                 = "Standard"
  tags                = local.tags
}

resource "azurerm_network_interface" "vm" {
  name                = "nic-mf-pgha-vm"
  location            = local.location
  resource_group_name = local.rg
  tags                = local.tags
  ip_configuration {
    name                          = "primary"
    subnet_id                     = azurerm_subnet.app.id
    private_ip_address_allocation = "Dynamic"
    public_ip_address_id          = azurerm_public_ip.vm.id
  }
}

resource "azurerm_linux_virtual_machine" "app" {
  name                  = "vm-mf-pgha-app"
  location              = local.location
  resource_group_name   = local.rg
  size                  = var.vm_size
  admin_username        = "azureuser"
  network_interface_ids = [azurerm_network_interface.vm.id]
  disk_controller_type  = var.vm_disk_controller
  tags                  = local.tags

  admin_ssh_key {
    username   = "azureuser"
    public_key = file(var.ssh_public_key_path)
  }

  os_disk {
    caching              = "ReadWrite"
    storage_account_type = "StandardSSD_LRS"
    disk_size_gb         = 64
  }

  source_image_reference {
    publisher = "Canonical"
    offer     = "ubuntu-24_04-lts"
    sku       = "server"
    version   = "latest"
  }

  custom_data = base64encode(file("${path.module}/cloud-init.yaml"))
}
