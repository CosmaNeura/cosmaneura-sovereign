#!/usr/bin/env python3
"""Validate the persistent, non-secret live-deployment Terraform inputs."""
from __future__ import annotations

import re
import sys
from pathlib import Path


COMMON_EXPECTED = {
    "deployment_environment",
    "github_deploy_enabled",
    "live_apps_enabled",
    "key_vault_secrets_ready",
    "initial_image_ref",
}
PRODUCTION_ONLY = {"azure_deid_service_id"}
PRODUCTION_OPTIONAL = {
    "production_provider_only_foundation",
    "production_provider_app_enabled",
    "production_provider_key_vault_secrets_ready",
}
ALLOWED = COMMON_EXPECTED | PRODUCTION_ONLY | PRODUCTION_OPTIONAL
DEID_RE = re.compile(
    r'^"/subscriptions/[0-9a-fA-F-]{36}/resourceGroups/[^/]+/'
    r'providers/Microsoft\.HealthDataAIServices/deidServices/[^/]+"$'
)


class InputError(ValueError):
    """Persistent deployment inputs are absent or unsafe."""


def parse(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise InputError(
            "copy infra/deployment.auto.tfvars.example to "
            "infra/deployment.auto.tfvars"
        )
    values: dict[str, str] = {}
    for number, raw in enumerate(path.read_text().splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([a-z][a-z0-9_]*)\s*=\s*(.+)", line)
        if not match:
            raise InputError(f"line {number} is not a simple assignment")
        name, value = match.groups()
        if name not in ALLOWED:
            raise InputError(f"unexpected deployment input: {name}")
        if name in values:
            raise InputError(f"duplicate deployment input: {name}")
        values[name] = value.strip()
    return values


def validate(values: dict[str, str], expected_environment: str | None = None) -> str:
    environment_literal = values.get("deployment_environment")
    if environment_literal not in {'"prod"', '"staging"'}:
        raise InputError("deployment_environment must be exactly prod or staging")
    environment = environment_literal.strip('"')
    if expected_environment is not None and environment != expected_environment:
        raise InputError(
            f"deployment_environment does not match requested {expected_environment} boundary"
        )
    expected = COMMON_EXPECTED | (PRODUCTION_ONLY if environment == "prod" else set())
    missing = sorted(expected - values.keys())
    if missing:
        raise InputError("missing deployment inputs: " + ", ".join(missing))
    allowed = expected | (PRODUCTION_OPTIONAL if environment == "prod" else set())
    extra = sorted(values.keys() - allowed)
    if extra:
        raise InputError(
            f"{environment} forbids deployment inputs: " + ", ".join(extra)
        )
    if environment == "prod" and not DEID_RE.fullmatch(
        values["azure_deid_service_id"]
    ):
        raise InputError("azure_deid_service_id must be an explicit DeID resource ID")

    github_deploy_enabled = values["github_deploy_enabled"]
    enabled = values["live_apps_enabled"]
    provider_enabled = values.get("production_provider_app_enabled", "false")
    provider_ready = values.get(
        "production_provider_key_vault_secrets_ready", "false"
    )
    ready = values["key_vault_secrets_ready"]
    image = values["initial_image_ref"]
    if github_deploy_enabled not in {"true", "false"}:
        raise InputError("github_deploy_enabled must be literal true or false")
    if enabled not in {"true", "false"} or ready not in {"true", "false"}:
        raise InputError("deployment gate values must be literal true or false")
    foundation = values.get("production_provider_only_foundation", "false")
    if foundation not in {"true", "false"}:
        raise InputError("production_provider_only_foundation must be literal true or false")
    if foundation == "true" and (github_deploy_enabled, enabled, ready) != ("false", "false", "false"):
        raise InputError("provider-only foundations require disabled GitHub, dual-app and dual-vault gates")
    if provider_enabled not in {"true", "false"}:
        raise InputError("production_provider_app_enabled must be literal true or false")
    if provider_ready not in {"true", "false"}:
        raise InputError(
            "production_provider_key_vault_secrets_ready must be literal true or false"
        )
    if provider_enabled == "true" and (environment != "prod" or enabled != "false"):
        raise InputError("production_provider_app_enabled requires prod and live_apps_enabled=false")
    if provider_enabled == "true":
        if provider_ready != "true" or ready != "false":
            raise InputError(
                "provider-only apps require provider-vault readiness true and "
                "dual-app readiness false"
            )
    elif provider_ready != "false":
        raise InputError(
            "provider-vault readiness requires production_provider_app_enabled=true"
        )
    if enabled == "false" and provider_enabled == "false":
        if ready != "false" or image != '""':
            raise InputError(
                "disabled live apps must keep secrets-ready false and image empty"
            )
        return f"{environment} disabled"
    if provider_enabled == "false" and ready != "true":
        raise InputError("live apps require key_vault_secrets_ready=true")
    registry = f"cosmaneurasovereign{environment}registry.azurecr.io"
    image_re = re.compile(
        rf'^"{re.escape(registry)}/'
        r'cosmaneura/sovereign@sha256:[0-9a-f]{64}"$'
    )
    if not image_re.fullmatch(image):
        raise InputError(
            f"live apps require the exact {environment} ACR repository at an immutable digest"
        )
    return f"{environment} provider-only enabled" if provider_enabled == "true" else f"{environment} enabled"


def main(argv: list[str]) -> int:
    if len(argv) not in {2, 3}:
        print(
            "usage: validate-deployment-inputs.py <deployment.auto.tfvars> [prod|staging]",
            file=sys.stderr,
        )
        return 2
    expected_environment = argv[2] if len(argv) == 3 else None
    if expected_environment not in {None, "prod", "staging"}:
        print("expected environment must be prod or staging", file=sys.stderr)
        return 2
    try:
        status = validate(parse(Path(argv[1])), expected_environment)
    except (InputError, OSError) as error:
        print(f"deployment inputs invalid: {error}", file=sys.stderr)
        return 1
    print(f"validated persistent deployment inputs ({status})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
