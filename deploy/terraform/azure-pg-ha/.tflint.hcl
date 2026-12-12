config {
  call_module_type = "local"
}

plugin "terraform" {
  enabled = true
  preset  = "all"
}

plugin "azurerm" {
  enabled = true
  version = "0.33.0"
  source  = "github.com/terraform-linters/tflint-ruleset-azurerm"
}

# Short-lived drill lab, destroyed by deleting its resource group; prevent_destroy would only get in
# the way. The data is synthetic.
rule "azurerm_resources_missing_prevent_destroy" {
  enabled = false
}
