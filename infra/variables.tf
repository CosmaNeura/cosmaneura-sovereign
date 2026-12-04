variable "tags" {
  description = "Tags applied to all resources"
  type        = map(string)
  default = {
    service = "cosmaneura-sovereign"
    managed = "terraform"
  }
}

variable "deployment_environment" {
  description = "Explicit isolated deployment boundary; no environment is selected by default"
  type        = string
  nullable    = false

  validation {
    condition     = contains(["prod", "staging"], var.deployment_environment)
    error_message = "deployment_environment must be exactly prod or staging."
  }
}

# GitHub repo (OWNER/REPO) allowed to deploy through the protected production
# Environment's OIDC subject.
variable "github_repository" {
  description = "GitHub repo authorized to push images / deploy, as OWNER/REPO"
  type        = string
  default     = "CosmaNeura/cosmaneura-sovereign"
}

variable "github_deploy_enabled" {
  description = "Optional override for GitHub OIDC deployment resources; defaults on in prod and off in staging"
  type        = bool
  default     = null
  nullable    = true
}

variable "key_vault_secrets_ready" {
  description = "Operator assertion that both mount-specific vaults contain every required runtime secret"
  type        = bool
  default     = false
}

variable "live_apps_enabled" {
  description = "Explicit release gate for creating both externally reachable Container Apps"
  type        = bool
  default     = false
}

variable "production_provider_only_foundation" {
  description = "Provision only the dedicated provider infrastructure at first production deployment."
  type        = bool
  default     = false
  nullable    = false

  validation {
    condition = !var.production_provider_only_foundation || (
      var.deployment_environment == "prod" && var.github_deploy_enabled == false &&
      !var.live_apps_enabled && !var.key_vault_secrets_ready &&
      (var.bootstrap_operator_object_id == null || var.bootstrap_release_scope == "provider-only")
    )
    error_message = "Provider-only foundations require production, disabled dual-app, dual-vault and GitHub deployment gates, and provider-only bootstrap grants."
  }
}

variable "production_provider_app_enabled" {
  description = "Separately reviewed production-only provider app creation. Defaults off; cannot be combined with the legacy dual-app gate. Public app creation/config reads and existing foundation resource addresses are unchanged."
  type        = bool
  default     = false
  nullable    = false

  validation {
    condition = !var.production_provider_app_enabled || (
      var.deployment_environment == "prod" && !var.live_apps_enabled
    )
    error_message = "production_provider_app_enabled requires prod and live_apps_enabled=false."
  }
}

variable "production_provider_key_vault_secrets_ready" {
  description = "Operator assertion that the production provider vault contains every provider runtime secret. Valid only for the separate provider-only app gate; it does not assert public-vault readiness."
  type        = bool
  default     = false
  nullable    = false

  validation {
    condition = !var.production_provider_key_vault_secrets_ready || (
      var.deployment_environment == "prod" &&
      var.production_provider_app_enabled &&
      !var.live_apps_enabled &&
      !var.key_vault_secrets_ready
    )
    error_message = "production_provider_key_vault_secrets_ready requires provider-only prod with the dual-app readiness assertion false."
  }
}

locals {
  provider_app_enabled = var.live_apps_enabled || var.production_provider_app_enabled
}

variable "initial_image_ref" {
  description = "Immutable ACR fallback image used to create or recover both mounts; persist and refresh before any later infrastructure plan"
  type        = string
  default     = ""

  validation {
    condition = (
      var.initial_image_ref == "" ||
      can(regex("@sha256:[0-9a-f]{64}$", var.initial_image_ref))
    )
    error_message = "initial_image_ref must be empty for resource bootstrap or end in an immutable sha256 digest."
  }
}

variable "bootstrap_release_scope" {
  description = "Temporary operator-grant scope: dual preserves the existing remote build/two-vault bootstrap; provider-only is production-only local immutable publication with provider-vault seeding. Runtime roles are unchanged."
  type        = string
  default     = "dual"

  validation {
    condition = contains(["dual", "provider-only"], var.bootstrap_release_scope) && (
      var.bootstrap_release_scope == "dual" || (
        var.deployment_environment == "prod" && !var.live_apps_enabled &&
        !var.key_vault_secrets_ready
      )
    )
    error_message = "bootstrap_release_scope must be dual, or provider-only in prod with both dual-app/readiness controls false."
  }
}

variable "bootstrap_operator_object_id" {
  description = "Temporary Entra object ID allowed to push the first image and seed both vaults"
  type        = string
  default     = null
  nullable    = true

  validation {
    condition = (
      var.bootstrap_operator_object_id == null ||
      can(regex("^[0-9a-fA-F-]{36}$", var.bootstrap_operator_object_id))
    )
    error_message = "bootstrap_operator_object_id must be null or a UUID-shaped Entra object ID."
  }
}

# ENV vars that must stay secret. Terraform stores only their versionless Key
# Vault URIs; values are seeded with scripts/sync-key-vault-secrets.sh and never
# enter Terraform state.
variable "sovereign_secret_vars" {
  description = "ENV vars kept as Container App secrets"
  type        = set(string)
  default = [
    "MAGISTERIUM_API_KEY",
    # LLM inference. Azure OpenAI is the configured path (BAA-covered under the
    # Azure BAA, reuses the main app's resource). For Anthropic instead, swap
    # this for "ANTHROPIC_API_KEY".
    "AZURE_OPENAI_API_KEY",
    # Provider-only synthetic Preview EHR credentials. These names are absent
    # from both public allowlists below.
    "ATHENA_CLIENT_ID",
    "ATHENA_CLIENT_SECRET",
    "SOVEREIGN_RECORD_GRANT_SECRET",
    # Add "MAGISTERIUM_MCP_TOKEN" here only when the optional inline doctrinal
    # MCP layer is enabled (MAGISTERIUM_MCP_ENABLED=true) — otherwise it would
    # force an unused, empty Container App secret.
  ]
}

# Non-secret container configuration. Also sourced from the same env export so
# there is a single source of truth per environment.
variable "sovereign_public_vars" {
  description = "ENV vars that can be public"
  type        = set(string)
  default = [
    "MOCK_MODE",
    "SOVEREIGN_MODE",
    "MOUNT_TENANT_ID",
    # auth (bound to Clerk via OIDC — see ../DEPLOY_AZURE.md §2)
    "AUTH_MODE", "OIDC_ISSUER", "OIDC_AUDIENCE", "OIDC_JWKS_URL",
    "OIDC_ALGORITHMS", "AUTH_ROLE_CLAIM", "AUTH_PROVIDER_ROLE",
    # Provider-first platform authority + observational audit. The UAI
    # client ID is injected directly from Terraform, never operator supplied.
    "PLATFORM_AGENT_API_ENABLED", "PLATFORM_AGENT_API_BASE_URL",
    "PLATFORM_AGENT_API_SCOPE",
    # compliance gates
    "ALLOW_PROVIDER_PERSONA", "BAA_ATTESTED",
    # clinical de-id; the endpoint is derived in deid.tf, never operator input
    "DEID_PROVIDER",
    # reasoning LLM (Azure OpenAI: endpoint is a URL, not a secret)
    "LLM_PROVIDER", "REASONING_MODEL", "FAST_MODEL",
    "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_VERSION",
    # doctrinal authority + public data sources
    "MAGISTERIUM_BASE_URL", "MAGISTERIUM_MODEL",
    "MAGISTERIUM_MCP_ENABLED", "ANTHROPIC_MCP_BETA",
    "NPPES_BASE_URL", "CLINICALTRIALS_BASE_URL",
    # Synthetic lab pilot; startup pins these to Preview practice 195900.
    "FEATURE_ATHENA_LABS", "ATHENA_ENV", "ATHENA_PRACTICE_ID",
    "ATHENA_DEPARTMENT_ID", "LABS_ALLOW_PATIENT_SEARCH",
    # value-free operational breadcrumbs + web; durable audit is platform-owned
    "AUDIT_SINK", "AUDIT_PATH", "CORS_ALLOW_ORIGINS",
  ]
}

locals {
  # Production has a default-off Session Prep profile. Keep the accepted
  # staging env contract unchanged; its release helper owns those feature keys.
  provider_runtime_public_vars = setunion(
    var.sovereign_public_vars,
    local.environment == "prod" ? toset([
      "FEATURE_SESSION_PREP", "SESSION_PREP_CONTEXT_SOURCE",
    ]) : toset([]),
  )
  # The production provider beta does not use Athena. Do not make unused EHR
  # credentials a prerequisite or project them into its app or vault bindings.
  provider_runtime_secret_vars = local.environment == "prod" ? setsubtract(
    var.sovereign_secret_vars, setunion(
      toset(["ATHENA_CLIENT_ID", "ATHENA_CLIENT_SECRET"]),
      var.production_provider_only_foundation ? toset(["MAGISTERIUM_API_KEY"]) : toset([]),
    ),
  ) : var.sovereign_secret_vars
}

# The public app uses a separate environment export and a deliberately smaller
# allowlist. In particular, no EHR, BAA, provider-auth, or de-id setting can be
# injected by these dynamic blocks.
variable "public_secret_vars" {
  description = "Secret ENV vars available to the anonymous public app"
  type        = set(string)
  default = [
    "MAGISTERIUM_API_KEY",
    "AZURE_OPENAI_API_KEY",
  ]
}

variable "public_public_vars" {
  description = "Non-secret ENV vars available to the anonymous public app"
  type        = set(string)
  default = [
    "MOCK_MODE", "SOVEREIGN_MODE",
    "LLM_PROVIDER", "REASONING_MODEL", "FAST_MODEL",
    "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_VERSION",
    "MAGISTERIUM_BASE_URL", "MAGISTERIUM_MODEL",
    "MAGISTERIUM_MCP_ENABLED", "ANTHROPIC_MCP_BETA",
    "NPPES_BASE_URL", "CLINICALTRIALS_BASE_URL",
    "AUDIT_SINK", "AUDIT_PATH", "CORS_ALLOW_ORIGINS",
    "PUBLIC_CHAT_RATE_LIMIT_REQUESTS",
    "PUBLIC_CHAT_RATE_LIMIT_WINDOW_SECONDS",
    "PUBLIC_CHAT_RATE_LIMIT_MAX_CLIENTS",
  ]
}

# Start commands by process type (mirrors cosmaneura/infra). Reads ../Procfile.
data "external" "procfile" {
  program = [
    "python3",
    abspath("${path.module}/scripts/read-procfile.py"),
    abspath("${path.module}/../Procfile"),
  ]
  working_dir = abspath("${path.module}/..")
}

# Only non-secret provider configuration enters Terraform state. The exporter
# refuses op:// references and fails if an allowlisted key is absent.
data "external" "provider_public_config" {
  count = local.provider_app_enabled ? 1 : 0
  program = [
    "bash",
    abspath("${path.module}/scripts/export-public-env.sh"),
    local.environment,
    abspath("${path.module}/../.env.${local.deployment_context.env_file_suffix}.backend"),
    join(",", sort(tolist(local.provider_runtime_public_vars))),
    "provider",
  ]
  working_dir = abspath(path.module)
}

# The public configuration is independently filtered, so provider-only names
# cannot cross into its Terraform state or Container App environment.
data "external" "public_config" {
  count = var.live_apps_enabled ? 1 : 0
  program = [
    "bash",
    abspath("${path.module}/scripts/export-public-env.sh"),
    local.environment,
    abspath("${path.module}/../.env.${local.deployment_context.env_file_suffix}.public"),
    join(",", sort(tolist(var.public_public_vars))),
    "public",
  ]
  working_dir = abspath(path.module)
}
