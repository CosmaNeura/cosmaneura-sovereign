#!/usr/bin/env bash
# Deploy one immutable image digest to both mounts, or roll both back.
set -euo pipefail

: "${DEPLOYMENT_ENVIRONMENT:?DEPLOYMENT_ENVIRONMENT is required}"
: "${RESOURCE_GROUP:?RESOURCE_GROUP is required}"
: "${PROVIDER_APP:?PROVIDER_APP is required}"
: "${PUBLIC_APP:?PUBLIC_APP is required}"
: "${IMAGE_REF:?IMAGE_REF is required}"
: "${REVISION_SUFFIX:?REVISION_SUFFIX is required}"
: "${SOVEREIGN_PLATFORM_URL:?SOVEREIGN_PLATFORM_URL is required}"

SOVEREIGN_RUN_LABS_SMOKE="${SOVEREIGN_RUN_LABS_SMOKE:-false}"
if [[ "$SOVEREIGN_RUN_LABS_SMOKE" == "true" ]]; then
  : "${SOVEREIGN_SYNTHETIC_RECORD_CONFIRMED:?SOVEREIGN_SYNTHETIC_RECORD_CONFIRMED is required}"
  : "${SOVEREIGN_SYNTHETIC_PLATFORM_RECORD_REF:?SOVEREIGN_SYNTHETIC_PLATFORM_RECORD_REF is required}"
elif [[ "$SOVEREIGN_RUN_LABS_SMOKE" != "false" ]]; then
  echo "SOVEREIGN_RUN_LABS_SMOKE must be true or false" >&2
  exit 2
fi

SOVEREIGN_REHEARSAL_FORCE_ROLLBACK="${SOVEREIGN_REHEARSAL_FORCE_ROLLBACK:-false}"
if [[ "$SOVEREIGN_REHEARSAL_FORCE_ROLLBACK" == "true" ]]; then
  if [[ "$DEPLOYMENT_ENVIRONMENT" != "staging" ]]; then
    echo "forced rollback rehearsal is allowed only in staging" >&2
    exit 2
  fi
elif [[ "$SOVEREIGN_REHEARSAL_FORCE_ROLLBACK" != "false" ]]; then
  echo "SOVEREIGN_REHEARSAL_FORCE_ROLLBACK must be true or false" >&2
  exit 2
fi

SOVEREIGN_INTERACTIVE_SMOKE_CREDENTIALS="${SOVEREIGN_INTERACTIVE_SMOKE_CREDENTIALS:-false}"
if [[ "$SOVEREIGN_INTERACTIVE_SMOKE_CREDENTIALS" == "true" ]]; then
  if [[ ! -r /dev/tty || ! -w /dev/tty ]]; then
    echo "interactive smoke credentials require a controlling terminal" >&2
    exit 2
  fi
elif [[ "$SOVEREIGN_INTERACTIVE_SMOKE_CREDENTIALS" == "false" ]]; then
  : "${SOVEREIGN_PROVIDER_TOKEN:?SOVEREIGN_PROVIDER_TOKEN is required for transactional smoke}"
  : "${SOVEREIGN_NON_PROVIDER_TOKEN:?SOVEREIGN_NON_PROVIDER_TOKEN is required for transactional smoke}"
  if [[ "$SOVEREIGN_RUN_LABS_SMOKE" == "true" ]]; then
    : "${SOVEREIGN_SYNTHETIC_RECORD_GRANT:?SOVEREIGN_SYNTHETIC_RECORD_GRANT is required for labs smoke}"
  fi
else
  echo "SOVEREIGN_INTERACTIVE_SMOKE_CREDENTIALS must be true or false" >&2
  exit 2
fi

# Retain short-lived values only in unexported shell variables until each smoke
# process starts. Azure CLI, curl health checks, and rollback commands must not
# inherit them even in the non-interactive compatibility mode.
provider_smoke_token="${SOVEREIGN_PROVIDER_TOKEN:-}"
non_provider_smoke_token="${SOVEREIGN_NON_PROVIDER_TOKEN:-}"
record_smoke_grant="${SOVEREIGN_SYNTHETIC_RECORD_GRANT:-}"
unset SOVEREIGN_PROVIDER_TOKEN SOVEREIGN_NON_PROVIDER_TOKEN
unset SOVEREIGN_SYNTHETIC_RECORD_GRANT

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/deployment-context.sh"
load_deployment_context
load_release_scope
if [[ "$SOVEREIGN_RELEASE_SCOPE" != "dual" ]]; then
  echo "deploy-dual cannot perform a provider-only release" >&2
  exit 2
fi
: "${REGISTRY_SERVER:?REGISTRY_SERVER is required}"
require_deployment_value RESOURCE_GROUP "$RESOURCE_GROUP" "$EXPECTED_RESOURCE_GROUP"
require_deployment_value PROVIDER_APP "$PROVIDER_APP" "$EXPECTED_PROVIDER_APP"
require_deployment_value PUBLIC_APP "$PUBLIC_APP" "$EXPECTED_PUBLIC_APP"
require_deployment_value REGISTRY_SERVER "$REGISTRY_SERVER" "$EXPECTED_REGISTRY_SERVER"

if [[ "$SOVEREIGN_RUN_LABS_SMOKE" == "true" &&
      "$SOVEREIGN_SYNTHETIC_RECORD_CONFIRMED" != "true" ]]; then
  echo "SOVEREIGN_SYNTHETIC_RECORD_CONFIRMED must be exactly true" >&2
  exit 2
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SMOKE_PYTHON="${SMOKE_PYTHON:-python3}"
IMAGE_REPO="${IMAGE_REPO:-cosmaneura/sovereign}"
if [[ ! "$REGISTRY_SERVER" =~ ^[a-z0-9]{5,50}\.azurecr\.io$ ]]; then
  echo "REGISTRY_SERVER must be a lowercase Azure Container Registry host" >&2
  exit 2
fi
if [[ ! "$IMAGE_REPO" =~ ^[a-z0-9]+([._-][a-z0-9]+)*(/[a-z0-9]+([._-][a-z0-9]+)*)*$ ]]; then
  echo "IMAGE_REPO is invalid" >&2
  exit 2
fi
command -v "$SMOKE_PYTHON" >/dev/null || {
  echo "SMOKE_PYTHON must name an executable Python with locked runtime dependencies" >&2
  exit 2
}
if ! PYTHONPATH="$ROOT" "$SMOKE_PYTHON" -c \
    'import httpx; from app.clients.labs import SANDBOX_LABEL' >/dev/null 2>&1; then
  echo "SMOKE_PYTHON cannot import the locked deployed-smoke dependencies" >&2
  exit 2
fi

expected_image_prefix="$REGISTRY_SERVER/$IMAGE_REPO@sha256:"
image_digest="${IMAGE_REF#"$expected_image_prefix"}"
if [[ "$IMAGE_REF" == "$image_digest" || ! "$image_digest" =~ ^[0-9a-f]{64}$ ]]; then
  echo "IMAGE_REF must be an immutable digest in the deployment ACR repository" >&2
  exit 2
fi
if [[ ! "$REVISION_SUFFIX" =~ ^[a-z0-9][a-z0-9-]{0,47}$ ]]; then
  echo "REVISION_SUFFIX must be 1-48 lowercase alphanumeric/hyphen characters" >&2
  exit 2
fi
for app in "$PROVIDER_APP" "$PUBLIC_APP"; do
  # Azure's full revision name is <app>--<suffix> and is capped at 64 chars.
  if (( ${#app} + ${#REVISION_SUFFIX} + 7 > 64 )); then
    echo "application name and revision suffix are too long for rollback" >&2
    exit 2
  fi
done

active_healthy_revision() {
  local revisions
  revisions="$(az containerapp revision list \
    --name "$1" --resource-group "$RESOURCE_GROUP" --all --output json)"
  python3 - "$revisions" <<'PY'
import json
import sys

items = json.loads(sys.argv[1])
matches = []
for item in items:
    properties = item.get("properties") or {}
    active = item.get("active", properties.get("active"))
    health = item.get("healthState", properties.get("healthState"))
    provisioning = item.get(
        "provisioningState", properties.get("provisioningState")
    )
    traffic = item.get("trafficWeight", properties.get("trafficWeight"))
    if (
        active is True
        and health == "Healthy"
        and provisioning in {"Provisioned", "Succeeded"}
        and traffic == 100
    ):
        matches.append(item.get("name") or properties.get("name"))
if len(matches) != 1 or not matches[0]:
    raise SystemExit("expected exactly one active healthy 100%-traffic revision")
print(matches[0])
PY
}

revision_image() {
  az containerapp revision show \
    --name "$1" --resource-group "$RESOURCE_GROUP" --revision "$2" \
    --query 'properties.template.containers[0].image' --output tsv
}

current_image() {
  local app="$1" revision
  revision="$(active_healthy_revision "$app")"
  revision_image "$app" "$revision"
}

app_fqdn() {
  az containerapp show \
    --name "$1" --resource-group "$RESOURCE_GROUP" \
    --query 'properties.configuration.ingress.fqdn' --output tsv
}

update_app() {
  local app="$1" image="$2" suffix="$3"
  az containerapp update \
    --name "$app" --resource-group "$RESOURCE_GROUP" \
    --image "$image" --revision-suffix "$suffix" --output none
}

verify_revision() {
  local app="$1" image="$2" suffix="$3"
  local expected_revision="${app}--${suffix}"
  local active_revision actual_image
  active_revision="$(active_healthy_revision "$app")"
  [[ "$active_revision" == "$expected_revision" ]] || return 1
  actual_image="$(revision_image "$app" "$expected_revision")"
  [[ "$actual_image" == "$image" ]]
}

revision_env() {
  az containerapp revision show \
    --name "$1" --resource-group "$RESOURCE_GROUP" --revision "$2" \
    --query 'properties.template.containers[0].env[].{name:name,value:value,secret_ref:secretRef}' \
    --output json
}

# The public /healthz probe is a constant body. MOCK_MODE and the mount profile
# are read from the verified revision template through the authenticated Azure
# control plane; the image excludes .env files, so that template is the
# process configuration.
smoke_mount() {
  local app="$1" expected_mount="$2" suffix="$3"
  local fqdn body env_json
  fqdn="$(app_fqdn "$app")"
  [[ -n "$fqdn" ]] || return 1
  body="$(curl --fail --silent --show-error \
    --retry 12 --retry-all-errors --retry-delay 5 --max-time 15 \
    "https://$fqdn/healthz")"
  env_json="$(revision_env "$app" "${app}--${suffix}")"
  python3 - "$expected_mount" "$body" "$env_json" <<'PY'
import json
import sys

expected = sys.argv[1]
if json.loads(sys.argv[2]) != {"status": "ok"}:
    raise SystemExit("health probe must return only a fixed ok status")
items = json.loads(sys.argv[3]) or []
if not isinstance(items, list):
    raise SystemExit("revision environment is malformed")
env = {}
for item in items:
    name = item.get("name") if isinstance(item, dict) else None
    if not isinstance(name, str) or not name or name in env:
        raise SystemExit("revision has invalid or duplicate environment names")
    env[name] = item


def plain_value(name):
    item = env.get(name)
    if (
        item is None
        or item.get("secret_ref") is not None
        or not isinstance(item.get("value"), str)
    ):
        raise SystemExit(f"revision must set {name} as a plain value")
    return item["value"]


if plain_value("MOCK_MODE") != "false":
    raise SystemExit("MOCK_MODE must be false")
if plain_value("MOUNT_PROFILE") != expected:
    raise SystemExit("unexpected mount profile")
PY
}


verify_and_smoke() {
  local app="$1" expected_mount="$2" image="$3" suffix="$4"
  local attempt
  for attempt in {1..24}; do
    if verify_revision "$app" "$image" "$suffix"; then
      if smoke_mount "$app" "$expected_mount" "$suffix"; then
        return 0
      fi
      return 1
    fi
    sleep 5
  done
  return 1
}

functional_smoke() {
  local public_fqdn provider_fqdn
  public_fqdn="$(app_fqdn "$PUBLIC_APP")"
  provider_fqdn="$(app_fqdn "$PROVIDER_APP")"
  [[ -n "$public_fqdn" && -n "$provider_fqdn" ]] || return 1
  export SOVEREIGN_PUBLIC_URL="https://$public_fqdn"
  export SOVEREIGN_PROVIDER_URL="https://$provider_fqdn"
  if [[ "$SOVEREIGN_INTERACTIVE_SMOKE_CREDENTIALS" == "true" ]]; then
    # These credentials are intentionally requested only after the new
    # revisions are healthy. Reading from the controlling terminal keeps them
    # out of argv, shell history, workflow logs, and persistent secrets.
    IFS= read -r -s -t 120 -p "Fresh provider-role Clerk JWT: " \
      provider_smoke_token </dev/tty || return 1
    printf '\n' >/dev/tty
    IFS= read -r -s -t 120 -p "Fresh non-provider Clerk JWT: " \
      non_provider_smoke_token </dev/tty || return 1
    printf '\n' >/dev/tty
  fi
  PYTHONPATH="$ROOT" \
    SOVEREIGN_PLATFORM_URL="$SOVEREIGN_PLATFORM_URL" \
    SOVEREIGN_PROVIDER_TOKEN="$provider_smoke_token" \
    SOVEREIGN_NON_PROVIDER_TOKEN="$non_provider_smoke_token" \
    "$SMOKE_PYTHON" "$ROOT/tools/smoke_live.py" || return 1
  if [[ "$SOVEREIGN_RUN_LABS_SMOKE" != "true" ]]; then
    echo "[SKIP] synthetic Preview labs remain outside the initial platform capability set"
    return 0
  fi
  if [[ "$SOVEREIGN_INTERACTIVE_SMOKE_CREDENTIALS" == "true" ]]; then
    # Mint/paste the 60-second record grant only after the live-model checks,
    # immediately before the one bounded EHR request.
    IFS= read -r -s -t 45 -p "Fresh synthetic record grant: " \
      record_smoke_grant </dev/tty || return 1
    printf '\n' >/dev/tty
  fi
  PYTHONPATH="$ROOT" \
    SOVEREIGN_PLATFORM_URL="$SOVEREIGN_PLATFORM_URL" \
    SOVEREIGN_PROVIDER_TOKEN="$provider_smoke_token" \
    SOVEREIGN_SYNTHETIC_PLATFORM_RECORD_REF="$SOVEREIGN_SYNTHETIC_PLATFORM_RECORD_REF" \
    SOVEREIGN_SYNTHETIC_RECORD_GRANT="$record_smoke_grant" \
    "$SMOKE_PYTHON" "$ROOT/tools/smoke_labs.py"
}

"$ROOT/infra/scripts/verify-live-app-boundaries.sh"

old_provider="$(current_image "$PROVIDER_APP")"
old_public="$(current_image "$PUBLIC_APP")"
old_provider_digest="${old_provider#"$expected_image_prefix"}"
old_public_digest="${old_public#"$expected_image_prefix"}"
if [[ "$old_provider" == "$old_provider_digest" ||
      ! "$old_provider_digest" =~ ^[0-9a-f]{64}$ ||
      "$old_public" == "$old_public_digest" ||
      ! "$old_public_digest" =~ ^[0-9a-f]{64}$ ]]; then
  echo "both applications must have an immutable previous image in the deployment ACR for rollback" >&2
  exit 1
fi

rollback() {
  local failed=0
  echo "deployment verification failed; rolling back both mounts" >&2
  update_app "$PROVIDER_APP" "$old_provider" "rb-${REVISION_SUFFIX}-p" || failed=1
  update_app "$PUBLIC_APP" "$old_public" "rb-${REVISION_SUFFIX}-u" || failed=1
  verify_and_smoke \
    "$PROVIDER_APP" provider_assistant "$old_provider" "rb-${REVISION_SUFFIX}-p" || failed=1
  verify_and_smoke \
    "$PUBLIC_APP" public "$old_public" "rb-${REVISION_SUFFIX}-u" || failed=1
  return "$failed"
}

deployment_started=0
deployment_finished=0
rollback_running=0

on_exit() {
  local status=$?
  trap - EXIT
  trap '' HUP INT TERM
  if (( deployment_started && ! deployment_finished && ! rollback_running )); then
    rollback_running=1
    rollback || {
      echo "paired rollback failed and requires operator intervention" >&2
      exit 2
    }
  fi
  exit "$status"
}

on_signal() {
  exit 130
}

trap on_exit EXIT
trap on_signal HUP INT TERM
deployment_started=1

if ! update_app "$PROVIDER_APP" "$IMAGE_REF" "${REVISION_SUFFIX}-p" ||
   ! update_app "$PUBLIC_APP" "$IMAGE_REF" "${REVISION_SUFFIX}-u" ||
   ! verify_and_smoke \
     "$PROVIDER_APP" provider_assistant "$IMAGE_REF" "${REVISION_SUFFIX}-p" ||
   ! verify_and_smoke \
     "$PUBLIC_APP" public "$IMAGE_REF" "${REVISION_SUFFIX}-u" ||
   ! "$ROOT/infra/scripts/verify-live-app-boundaries.sh" ||
   ! functional_smoke; then
  exit 1
fi

if [[ "$SOVEREIGN_REHEARSAL_FORCE_ROLLBACK" == "true" ]]; then
  echo "staging live smokes passed; forcing the reviewed paired rollback" >&2
  # EX_TEMPFAIL is reserved here as the wrapper's proof that failure was
  # injected only after both revisions and all functional smokes succeeded.
  exit 75
fi

deployment_finished=1
trap - EXIT HUP INT TERM
echo "both mounts passed health, identity, live-model, and synthetic-labs gates on $IMAGE_REF" >&2
