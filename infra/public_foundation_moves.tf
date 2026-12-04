# Preserve existing dual-mount installations when public resources gain an optional index.
moved {
  from = azurerm_container_app_environment.public
  to   = azurerm_container_app_environment.public[0]
}

moved {
  from = azurerm_log_analytics_workspace.public
  to   = azurerm_log_analytics_workspace.public[0]
}

moved {
  from = azurerm_key_vault.public
  to   = azurerm_key_vault.public[0]
}

moved {
  from = azurerm_user_assigned_identity.public_runtime
  to   = azurerm_user_assigned_identity.public_runtime[0]
}

moved {
  from = azurerm_role_assignment.public_acr_pull
  to   = azurerm_role_assignment.public_acr_pull[0]
}

moved {
  from = azurerm_role_assignment.public_key_vault_secrets
  to   = azurerm_role_assignment.public_key_vault_secrets[0]
}
