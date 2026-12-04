output "resource_group" {
  value = azurerm_resource_group.main.name
}

output "container_app" {
  value = try(azurerm_container_app.sovereign[0].name, null)
}

output "public_container_app" {
  value = try(azurerm_container_app.public[0].name, null)
}

output "container_registry" {
  value = azurerm_container_registry.main.login_server
}

# Public ingress hostname assigned by the environment (until a custom domain is
# bound — see ../DEPLOY_AZURE.md §3 for sovereign.cosmaneura.com).
output "ingress_fqdn" {
  value = try(azurerm_container_app.sovereign[0].ingress[0].fqdn, null)
}

output "public_ingress_fqdn" {
  value = try(azurerm_container_app.public[0].ingress[0].fqdn, null)
}

output "provider_key_vault" {
  value = azurerm_key_vault.provider.name
}

output "public_key_vault" {
  value = try(azurerm_key_vault.public[0].name, null)
}

output "provider_runtime_identity_client_id" {
  value = azurerm_user_assigned_identity.provider_runtime.client_id
}

output "public_runtime_identity_client_id" {
  value = try(azurerm_user_assigned_identity.public_runtime[0].client_id, null)
}

output "azure_deid_service_id" {
  description = "Environment-selected DeID resource ID used by the provider mount"
  value       = local.azure_deid_service_id
}

output "azure_deid_endpoint" {
  description = "Environment-selected DeID service endpoint injected into the provider mount"
  value       = local.azure_deid_endpoint
}

# Wire these into the GitHub repo only when github_deploy_enabled creates the
# deploy identity; both outputs are null otherwise.
output "gha_identity_client_id" {
  value = try(azurerm_user_assigned_identity.ghactions[0].client_id, null)
}

output "tenant_id" {
  value = try(azurerm_user_assigned_identity.ghactions[0].tenant_id, null)
}
