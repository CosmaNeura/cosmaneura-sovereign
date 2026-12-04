"""Identify the authorized topology and verify its complete Azure group inventory."""

import json
from pathlib import Path
import runpy
import subprocess
import sys

SUBSCRIPTION = "bab2a709-1fcb-4c87-a9fc-802f7477ec13"
GROUP = "cosmaneura-sovereign-prod"
PREFIX = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{GROUP}/providers/".casefold()


def layout(environment, scope, inputs):
    if environment != "prod" or scope != "provider-only":
        return "paired"
    validator = runpy.run_path(
        str(Path(__file__).with_name("validate-deployment-inputs.py"))
    )
    values = validator["parse"](inputs)
    validator["validate"](values, "prod")
    if values.get("production_provider_only_foundation") != "true":
        return "paired"
    active = subprocess.run(
        ["az", "account", "show", "--query", "id", "--output", "tsv"],
        check=True,
        capture_output=True,
        text=True,
    )
    if active.stdout.strip().casefold() != SUBSCRIPTION:
        raise ValueError
    result = subprocess.run(
        [
            "az",
            "resource",
            "list",
            "--subscription",
            SUBSCRIPTION,
            "--resource-group",
            GROUP,
            "--query",
            "[].id",
            "--output",
            "json",
        ],
        check=True,
        capture_output=True,
    )
    ids = json.loads(result.stdout)
    required = {
        "Microsoft.ManagedIdentity/userAssignedIdentities/cosmaneura-sovereign-prod-runtime",
        "Microsoft.KeyVault/vaults/cosmasovprodprovider",
        "Microsoft.ContainerRegistry/registries/cosmaneurasovereignprodregistry",
        "Microsoft.OperationalInsights/workspaces/cosmaneura-sovereign-prod-logs",
        "Microsoft.App/managedEnvironments/cosmaneura-sovereign-prod-app-environment",
    }
    expected = {PREFIX + suffix.casefold() for suffix in required}
    app = PREFIX + "microsoft.app/containerapps/cosmaneura-sovereign-prod-app"
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        raise ValueError
    seen = {item.casefold() for item in ids}
    if len(seen) != len(ids) or seen not in (expected, expected | {app}):
        raise ValueError
    return "dedicated"


if __name__ == "__main__":
    try:
        print(layout(sys.argv[1], sys.argv[2], Path(sys.argv[3])))
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
        sys.exit("Could not verify the dedicated production foundation inventory.")
