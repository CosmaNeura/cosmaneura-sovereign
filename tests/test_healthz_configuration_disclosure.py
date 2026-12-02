"""GET /healthz must not disclose live process security configuration.

The probe route is unauthenticated and is the HTTP path published by both
Container Apps. These tests fail while that response echoes mock mode, auth
mode, mount profile, or the platform-agent flag. They pass once the body is
only a fixed ok status, including when the handler reads settings again.
"""
from __future__ import annotations

import importlib
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.config import (
    AuthMode,
    DeploymentConfigurationError,
    MountProfile,
    Settings,
    validate_deployment_configuration,
)

_PROBE_BODY = {"status": "ok"}
_DISCLOSED_NAMES = (
    "mock_mode",
    "auth_mode",
    "mount_profile",
    "platform_agent_api_enabled",
)


def _grant_placeholder() -> str:
    """Runtime-only Fernet placeholder so a non-mock provider profile can boot.

    The value is not a credential used anywhere else and is never asserted.
    """
    return Fernet.generate_key().decode("ascii")


def _profiles() -> list[Settings]:
    """Bootable public and provider profiles that share the probe handler."""
    grant = _grant_placeholder()
    profiles = [
        Settings(
            mock_mode=True,
            auth_mode=AuthMode.DISABLED,
            mount_profile=MountProfile.PUBLIC,
            platform_agent_api_enabled=False,
        ),
        Settings(
            mock_mode=False,
            auth_mode=AuthMode.DISABLED,
            mount_profile=MountProfile.PUBLIC,
            platform_agent_api_enabled=False,
        ),
        Settings(
            mock_mode=True,
            auth_mode=AuthMode.OIDC,
            mount_profile=MountProfile.PROVIDER_ASSISTANT,
            mount_tenant_id="tenant_probe",
            platform_agent_api_enabled=False,
            oidc_issuer="https://issuer.example.invalid",
            oidc_audience="sovereign-probe",
            oidc_jwks_url="https://issuer.example.invalid/jwks",
        ),
        Settings(
            mock_mode=True,
            auth_mode=AuthMode.DEV_HS256,
            mount_profile=MountProfile.PROVIDER_ASSISTANT,
            mount_tenant_id="tenant_probe",
            platform_agent_api_enabled=False,
        ),
        Settings(
            mock_mode=True,
            auth_mode=AuthMode.DISABLED,
            mount_profile=MountProfile.PROVIDER_ASSISTANT,
            mount_tenant_id="tenant_probe",
            platform_agent_api_enabled=True,
            platform_agent_api_base_url="https://platform.example",
            platform_agent_api_scope="api://platform-app/.default",
            platform_workload_client_id="provider-uai-client-id",
        ),
        Settings(
            mock_mode=False,
            auth_mode=AuthMode.OIDC,
            mount_profile=MountProfile.PROVIDER_ASSISTANT,
            mount_tenant_id="tenant_probe",
            platform_agent_api_enabled=False,
            baa_attested=True,
            deid_provider="azure",
            azure_deid_endpoint="https://deid.example.invalid",
            oidc_issuer="https://issuer.example.invalid",
            oidc_audience="sovereign-probe",
            oidc_jwks_url="https://issuer.example.invalid/jwks",
            sovereign_record_grant_secret=grant,
        ),
        Settings(
            mock_mode=False,
            auth_mode=AuthMode.DISABLED,
            mount_profile=MountProfile.PROVIDER_ASSISTANT,
            mount_tenant_id="tenant_probe",
            platform_agent_api_enabled=True,
            baa_attested=True,
            deid_provider="azure",
            azure_deid_endpoint="https://deid.example.invalid",
            platform_agent_api_base_url="https://platform.example",
            platform_agent_api_scope="api://platform-app/.default",
            platform_workload_client_id="provider-uai-client-id",
            sovereign_record_grant_secret=grant,
        ),
    ]
    for settings in profiles:
        validate_deployment_configuration(settings)
    return profiles


def _environment(settings: Settings) -> dict[str, str]:
    """Map one booted profile onto the environment the process actually reads."""
    secret = settings.sovereign_record_grant_secret
    values = {
        "MOCK_MODE": str(settings.mock_mode).lower(),
        "AUTH_MODE": settings.auth_mode.value,
        "MOUNT_PROFILE": settings.mount_profile.value,
        "PLATFORM_AGENT_API_ENABLED": str(settings.platform_agent_api_enabled).lower(),
        "BAA_ATTESTED": str(settings.baa_attested).lower(),
        "DEID_PROVIDER": settings.deid_provider,
        "DEMO_UI_ENABLED": "false",
    }
    optional = {
        "MOUNT_TENANT_ID": settings.mount_tenant_id,
        "AZURE_DEID_ENDPOINT": settings.azure_deid_endpoint,
        "OIDC_ISSUER": settings.oidc_issuer,
        "OIDC_AUDIENCE": settings.oidc_audience,
        "OIDC_JWKS_URL": settings.oidc_jwks_url,
        "PLATFORM_AGENT_API_BASE_URL": settings.platform_agent_api_base_url,
        "PLATFORM_AGENT_API_SCOPE": settings.platform_agent_api_scope,
        "PLATFORM_WORKLOAD_CLIENT_ID": settings.platform_workload_client_id,
        "SOVEREIGN_RECORD_GRANT_SECRET": (
            None if secret is None else secret.get_secret_value()
        ),
    }
    for name, value in optional.items():
        if value:
            values[name] = value
    return values


@contextmanager
def _booted(settings: Settings) -> Iterator[object]:
    """Reload the ASGI app the way uvicorn loads it, then restore the process."""
    import app.config
    import app.main

    env = _environment(settings)
    previous = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        app.config.get_settings.cache_clear()
        module = importlib.reload(app.main)
        booted = app.config.get_settings()
        if (
            booted.mock_mode != settings.mock_mode
            or booted.auth_mode != settings.auth_mode
            or booted.mount_profile != settings.mount_profile
            or booted.platform_agent_api_enabled != settings.platform_agent_api_enabled
        ):
            raise DeploymentConfigurationError(
                "probe test did not boot the requested profile"
            )
        yield module
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        app.config.get_settings.cache_clear()
        importlib.reload(app.main)


def _visible_text(response) -> str:
    header_text = "\n".join(
        f"{name}: {value}" for name, value in response.headers.items()
    )
    return f"{response.text}\n{header_text}"


@pytest.mark.parametrize("settings", _profiles(), ids=[
    "public-mock",
    "public-live",
    "provider-signed-login-mock",
    "provider-dev-token-mock",
    "provider-opaque-platform-token-mock",
    "provider-signed-login-live",
    "provider-opaque-platform-token-live",
])
@pytest.mark.parametrize("headers,params", [
    ({}, None),
    ({"Authorization": "Bearer placeholder-token"}, None),
    ({}, {"auth_mode": "oidc", "mock_mode": "true"}),
])
def test_unauthenticated_healthz_returns_only_fixed_ok_status(
    settings: Settings,
    headers: Mapping[str, str],
    params: Mapping[str, str] | None,
):
    with _booted(settings) as module:
        with TestClient(module.app) as client:
            response = client.get("/healthz", headers=dict(headers), params=params)

    assert response.status_code == 200
    assert response.json() == _PROBE_BODY
    visible = _visible_text(response)
    for name in _DISCLOSED_NAMES:
        assert name not in visible
    assert settings.auth_mode.value not in visible
    assert settings.mount_profile.value not in visible
