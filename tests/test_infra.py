"""M5b AC6-AC12: what the Azure templates and deploy scripts promise, checked without Azure.

The Bicep files are compiled with the local Bicep CLI (installed by `az bicep install`) and
the ARM JSON is checked: resources and tiers, the identity's exact roles, no registry admin,
one always-on replica, HTTPS-only ingress behind an IP allow-list, TLS on Postgres, Key Vault
references for the tenant passwords, no secret in any output or parameter default. Checks
read the compiled JSON as data (resource types, literal values, parameter defaults) and only
fall back to an expression's text where a value is computed at deploy time. The Bicep CLI is
a dev prerequisite (README): without it these tests fail with the install command. The
PowerShell scripts are checked as text for the secret-handling rules of AC9-AC11; the seed
SQL they run is tested against PostgreSQL in test_seed_sql.py. Nothing here calls Azure.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
INFRA = ROOT / "infra"

ROLE_ACR_PULL = "7f951dda-4ed3-4680-a7ca-43fe172d538d"
ROLE_KV_SECRETS_USER = "4633458b-17de-408a-b874-0445c86b69e6"
ROLE_KV_SECRETS_OFFICER = "b86a8fe4-44ce-4948-aee5-eccb2c155cd7"
ROLE_OPENAI_USER = "5e0bd9bd-7b93-4f28-af87-19fc36ad61bd"
SECRET_WORDS = re.compile(r"password|secret|sharedkey|apikey|connectionstring|token", re.I)


def _bicep() -> str | None:
    found = shutil.which("bicep")
    if found:
        return found
    for name in ("bicep.exe", "bicep"):
        candidate = Path.home() / ".azure" / "bin" / name
        if candidate.exists():
            return str(candidate)
    return None


@cache
def compiled(name: str) -> dict[str, Any]:
    """ARM JSON of infra/<name>.bicep (modules inlined as nested deployments)."""
    bicep = _bicep()
    if bicep is None:
        pytest.fail(
            "Bicep CLI not found: it is a dev prerequisite, install it with `az bicep install`"
        )
    result = subprocess.run(
        [bicep, "build", str(INFRA / f"{name}.bicep"), "--stdout"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    template: dict[str, Any] = json.loads(result.stdout)
    return template


def resources(template: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Every resource, including those of nested (module) deployments."""
    for res in template["resources"]:
        yield res
        if res["type"] == "Microsoft.Resources/deployments":
            yield from resources(res["properties"]["template"])


def one(template: dict[str, Any], rtype: str) -> dict[str, Any]:
    found = [r for r in resources(template) if r["type"] == rtype]
    assert len(found) == 1, f"{rtype}: {len(found)}"
    return found[0]


def script(name: str) -> str:
    return (INFRA / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------- AC6 resources


def test_base_has_every_resource_with_the_chosen_tiers() -> None:
    base = compiled("base")
    registry = one(base, "Microsoft.ContainerRegistry/registries")
    assert registry["sku"]["name"] == "Basic"
    assert registry["properties"]["adminUserEnabled"] is False

    insights = one(base, "Microsoft.Insights/components")
    assert "workspaces" in insights["properties"]["WorkspaceResourceId"]  # workspace-based

    vault = one(base, "Microsoft.KeyVault/vaults")
    assert vault["properties"]["enableRbacAuthorization"] is True

    one(base, "Microsoft.ManagedIdentity/userAssignedIdentities")

    env = one(base, "Microsoft.App/managedEnvironments")
    assert "workloadProfiles" not in env["properties"]  # Consumption-only

    pg = one(base, "Microsoft.DBforPostgreSQL/flexibleServers")
    assert pg["sku"]["tier"] == "Burstable"
    # Pinned zone (D17): left to Azure, B1ms hit a zone without it (SkuNotAvailable).
    assert pg["properties"]["availabilityZone"] == "[parameters('postgresAvailabilityZone')]"
    assert base["parameters"]["postgresAvailabilityZone"]["defaultValue"] == "1"
    # Own region (D17): only the server moves; it defaults to the region of everything else.
    assert pg["location"] == "[parameters('postgresLocation')]"
    assert base["parameters"]["postgresLocation"]["defaultValue"] == "[parameters('location')]"
    others = [r for r in base["resources"] if "location" in r and r is not pg]
    assert others and all(r["location"] == "[parameters('location')]" for r in others)
    assert base["parameters"]["postgresSkuName"]["defaultValue"] == "Standard_B1ms"
    assert base["parameters"]["postgresVersion"]["defaultValue"] == "17"


def test_app_is_at_most_one_replica_scaling_to_zero_by_default() -> None:
    template = compiled("app")
    app = one(template, "Microsoft.App/containerApps")
    scale = app["properties"]["template"]["scale"]
    assert scale == {"minReplicas": "[parameters('minReplicas')]", "maxReplicas": 1}  # D5
    min_replicas = template["parameters"]["minReplicas"]
    assert (min_replicas["defaultValue"], min_replicas["minValue"], min_replicas["maxValue"]) == (
        0,
        0,
        1,
    )
    (container,) = app["properties"]["template"]["containers"]
    assert container["image"] == "[parameters('image')]"
    assert app["identity"]["type"] == "UserAssigned"


def test_size_profiles_set_container_size_and_matching_limits() -> None:
    template = compiled("app")
    assert template["parameters"]["sizeProfile"]["defaultValue"] == "demo"
    assert template["parameters"]["sizeProfile"]["allowedValues"] == ["demo", "rated"]
    profiles = template["variables"]["profiles"]
    sizes = {name: p["resources"] for name, p in profiles.items()}
    limits = {name: {e["name"]: e["value"] for e in p["env"]} for name, p in profiles.items()}
    assert sizes == {"demo": {"cpu": 1, "memory": "2Gi"}, "rated": {"cpu": 2, "memory": "4Gi"}}
    assert limits == {
        "demo": {"MAX_SESSIONS": "3", "OCR_MAX_CONCURRENCY": "1"},
        "rated": {"MAX_SESSIONS": "8", "OCR_MAX_CONCURRENCY": "2"},  # measured worst case
    }
    # The container takes both from the chosen profile (deploy-time references).
    (container,) = one(template, "Microsoft.App/containerApps")["properties"]["template"][
        "containers"
    ]
    assert container["resources"] == "[variables('size').resources]"
    assert "variables('size').env" in container["env"]
    assert template["variables"]["size"] == "[variables('profiles')[parameters('sizeProfile')]]"


# ---------------------------------------------------------------- AC7 least privilege


def test_identity_gets_exactly_three_roles_and_the_developer_one() -> None:
    # Role ids are Bicep variables, resolved through the variables of each (module) template.
    assigned: list[tuple[str, str]] = []
    for template in _templates(compiled("base")):
        for res in template["resources"]:
            if res["type"].endswith("/roleAssignments"):
                role = _resolve_role(res["properties"]["roleDefinitionId"], template)
                assigned.append((role, res["properties"]["principalType"]))
    assert sorted(assigned) == sorted(
        [
            (ROLE_ACR_PULL, "ServicePrincipal"),
            (ROLE_KV_SECRETS_USER, "ServicePrincipal"),
            (ROLE_OPENAI_USER, "ServicePrincipal"),
            (ROLE_KV_SECRETS_OFFICER, "User"),
        ]
    )


def _templates(template: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield template
    for res in template["resources"]:
        if res["type"] == "Microsoft.Resources/deployments":
            yield from _templates(res["properties"]["template"])


def _resolve_role(expression: str, template: dict[str, Any]) -> str:
    match = re.search(r"variables\('(\w+)'\)", expression)
    value = template["variables"][match.group(1)] if match else expression
    found = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", value)
    assert found, expression
    return found.group(0)


def test_no_registry_admin_and_no_registry_password_in_the_app() -> None:
    app = one(compiled("app"), "Microsoft.App/containerApps")
    (registry,) = app["properties"]["configuration"]["registries"]
    assert set(registry) == {"server", "identity"}  # no username / passwordSecretRef


# ---------------------------------------------------------------- AC8 database networking


def test_postgres_requires_tls_and_allows_only_azure_and_the_developer() -> None:
    base = compiled("base")
    rules = {
        r["name"]: r["properties"]
        for r in resources(base)
        if r["type"].endswith("flexibleServers/firewallRules")
    }
    names = {re.search(r"'([^']+)'\)\]$", name).group(1) for name in rules}  # type: ignore[union-attr]
    assert names == {"AllowAllAzureServicesAndResourcesWithinAzureIps", "developer"}
    ranges = {(p["startIpAddress"], p["endIpAddress"]) for p in rules.values()}
    assert ranges == {
        ("0.0.0.0", "0.0.0.0"),
        ("[parameters('developerIp')]", "[parameters('developerIp')]"),
    }
    (tls,) = [r for r in resources(base) if r["type"].endswith("flexibleServers/configurations")]
    assert "require_secure_transport" in tls["name"]
    assert tls["properties"]["value"] == "ON"


# ---------------------------------------------------------------- AC9 per-tenant passwords


def test_each_tenant_password_is_a_key_vault_reference_through_the_identity() -> None:
    app = compiled("app")
    secrets = app["variables"]["copy"]
    by_name = {c["name"]: c["input"] for c in secrets}
    reader = by_name["readerSecrets"]
    assert "pg-reader-" in reader["name"] and "secrets/pg-reader-" in reader["keyVaultUrl"]
    assert "userAssignedIdentities" in reader["identity"]
    assert "value" not in reader  # never the password itself
    env = by_name["readerEnv"]
    assert "PGPASSWORD_{0}" in env["name"] and "toUpper" in env["name"]
    assert "pg-reader-" in env["secretRef"]


def test_dsn_verifies_the_server_certificate_by_default() -> None:
    app = compiled("app")
    assert app["parameters"]["postgresSslMode"]["defaultValue"] == "verify-full"
    assert "sslrootcert=/etc/ssl/certs/ca-certificates.crt" in json.dumps(app["variables"])


# ---------------------------------------------------------------- AC12 access


def test_ingress_is_https_only_behind_the_developer_ip() -> None:
    app = one(compiled("app"), "Microsoft.App/containerApps")
    ingress = app["properties"]["configuration"]["ingress"]
    assert ingress["external"] is True
    assert ingress["allowInsecure"] is False
    (rule,) = ingress["ipSecurityRestrictions"]
    assert rule["action"] == "Allow"  # with an Allow rule, every other address is denied
    assert rule["ipAddressRange"] == "[format('{0}/32', parameters('developerIp'))]"


# ---------------------------------------------------------------- nothing secret anywhere


@pytest.mark.parametrize("name", ["base", "app", "budget", "modules/foundry-role"])
def test_no_secret_in_outputs_or_parameter_defaults(name: str) -> None:
    template = compiled(name)
    for key, output in template.get("outputs", {}).items():
        assert not SECRET_WORDS.search(key), key
        assert "listKeys" not in json.dumps(output) and "ConnectionString" not in json.dumps(
            output
        ), key
    for key, param in template["parameters"].items():
        if param["type"].lower() == "securestring":
            # Only a value generated at deploy time, never a literal.
            assert param.get("defaultValue") in (None, "[newGuid()]"), key
        else:
            assert not re.search(r"password|secret", key, re.I), f"{key} must be @secure()"


def test_admin_password_is_secure_and_goes_to_key_vault() -> None:
    base = compiled("base")
    param = base["parameters"]["postgresAdminPassword"]
    assert param["type"] == "securestring" and param["defaultValue"] == "[newGuid()]"
    secret = one(base, "Microsoft.KeyVault/vaults/secrets")
    assert secret["properties"]["value"] == "[parameters('postgresAdminPassword')]"


def test_budget_alerts_at_80_and_100_percent_of_25_usd() -> None:
    budget = one(compiled("budget"), "Microsoft.Consumption/budgets")
    assert compiled("budget")["parameters"]["amount"]["defaultValue"] == 25
    thresholds = {n["threshold"] for n in budget["properties"]["notifications"].values()}
    assert thresholds == {80, 100}


@pytest.mark.parametrize("name", ["base.bicepparam", "app.bicepparam"])
def test_params_files_hold_names_only(name: str) -> None:
    text = (INFRA / name).read_text(encoding="utf-8")
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text), "no IP addresses"
    assert "@" not in text.replace("@sha256", ""), "no e-mail addresses"
    for line in text.splitlines():
        if line.startswith("param ") and SECRET_WORDS.search(line.split("=")[0]):
            pytest.fail(f"secret-looking parameter in {name}: {line}")


# ---------------------------------------------------------------- scripts (AC9-AC11)


def test_seed_script_never_puts_a_secret_on_a_command_line_or_screen() -> None:
    text = script("seed-db.ps1")
    # --value would put the password on a command line (only the docstring mentions it)
    assert not re.search(r"^\s*az keyvault secret set", text, re.M)
    assert "Invoke-RestMethod -Method Put" in text
    # docker copies these from the script's environment: named, never valued.
    for var in ("PGPASSWORD", "READER_PW"):
        assert f"'-e', '{var}'" in text
        assert not re.search(rf"-e\W+{var}=", text)
    sql = (ROOT / "db" / "azure" / "tenant_role_and_database.sql").read_text(encoding="utf-8")
    assert r"\getenv pw READER_PW" in sql  # psql reads it from the environment
    assert "VERBOSITY=terse" in text  # psql errors without the statement text
    for line in text.splitlines():
        if re.match(r"\s*(Write-Host|Write-Output)", line):
            assert not re.search(r"READER_PW|PGPASSWORD|\$token|adminPassword", line), line


def test_seed_script_runs_the_tested_sql_files_and_skips_on_the_marker() -> None:
    text = script("seed-db.ps1")
    # The SQL lives in db/azure/ (tested in test_seed_sql.py), not inline in the script.
    for name in ("is_seeded.sql", "tenant_role_and_database.sql", "seed_tenant.sql"):
        assert f"/db/azure/{name}" in text
        assert (ROOT / "db" / "azure" / name).is_file()
    assert "CREATE DATABASE" not in text and "CREATE ROLE" not in text
    # Skip only on the marker; generate a password only after that check.
    assert text.index("/db/azure/is_seeded.sql'") < text.index(
        "$env:READER_PW = New-ReaderPassword"
    )
    assert "already seeded, nothing changed" in text
    assert "--name pg-admin" in text


def test_build_script_builds_committed_code_and_returns_a_digest() -> None:
    text = script("build-image.ps1")
    assert "status --porcelain" in text and "uncommitted changes" in text
    assert "archive --format=tar" in text  # only committed files reach the image
    assert "az acr build" in text
    assert "sha256:[0-9a-f]{64}" in text


# A stand-in for git and az, so build-image.ps1 runs for real without Azure: PowerShell
# resolves a function before a native command of the same name. The az build streams log
# lines to stdout, as the real one does even with --output none.
_BUILD_STUBS = r"""
$ErrorActionPreference = 'Stop'
function git {
    $global:LASTEXITCODE = 0
    switch ($args[2]) {
        'rev-parse' { return $env:STUB_COMMIT }
        'archive' {
            $out = $args[[array]::IndexOf($args, '-o') + 1]
            $empty = Join-Path $env:STUB_DIR 'empty'
            New-Item -ItemType Directory -Force -Path $empty | Out-Null
            & (Join-Path $env:SystemRoot 'System32\tar.exe') -cf $out -C $empty .
        }
    }
}
function az {
    $global:LASTEXITCODE = 0
    $line = $args -join ' '
    if ($line -like 'acr build*') { 'Step 1/9 : FROM python:3.12-slim'; 'Run ID: ca1 ok' }
    elseif ($line -like 'acr show*') { $env:STUB_LOGIN -split '\|' }
    elseif ($line -like 'acr repository show*') { 'sha256:' + ('a' * 64) }
}
$image = & $env:STUB_SCRIPT
$kind = if ($null -eq $image) { 'null' } else { $image.GetType().FullName }
@{ kind = $kind; value = $image } | ConvertTo-Json -Compress |
    Set-Content -Encoding UTF8 $env:STUB_RESULT
"""


def _run_build_script(
    tmp_path: Path, login_server: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """build-image.ps1 under Windows PowerShell with git and az stubbed (see _BUILD_STUBS)."""
    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if shell is None:
        pytest.skip("no PowerShell to run infra/build-image.ps1")
    wrapper = tmp_path / "run.ps1"
    wrapper.write_text(_BUILD_STUBS, encoding="utf-8", newline="\n")
    result_file = tmp_path / "result.json"
    env = os.environ | {
        "STUB_SCRIPT": str(INFRA / "build-image.ps1"),
        "STUB_DIR": str(tmp_path),
        "STUB_RESULT": str(result_file),
        "STUB_COMMIT": uuid.uuid4().hex + "0" * 8,  # 40 hex, unique scratch folder per run
        "STUB_LOGIN": login_server,
    }
    cmd = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-File", str(wrapper)]  # fmt: skip
    run = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120, check=False)
    return run, result_file


def test_build_script_returns_only_the_image_reference(tmp_path: Path) -> None:
    r"""`$image = .\infra\build-image.ps1` must hold one string, or deploy-app.ps1 -Image
    fails with "cannot convert to System.String" (first Azure run)."""
    run, result_file = _run_build_script(tmp_path, "crchatmeddev01.azurecr.io")
    assert run.returncode == 0, run.stderr
    result = json.loads(result_file.read_text(encoding="utf-8-sig"))
    assert result["kind"] == "System.String"
    assert re.fullmatch(r"[a-z0-9]+\.azurecr\.io/chatmed@sha256:[0-9a-f]{64}", result["value"])
    assert "Step 1/9" in run.stdout  # the build log is still shown, on the host


def test_build_script_refuses_a_reference_that_is_not_one_string(tmp_path: Path) -> None:
    run, result_file = _run_build_script(tmp_path, "crchatmeddev01.azurecr.io|extra line")
    assert run.returncode != 0
    assert "not a single <registry>.azurecr.io/chatmed@sha256:<digest>" in run.stderr + run.stdout
    assert not result_file.exists()


def test_app_deploy_accepts_only_a_digest() -> None:
    text = script("deploy-app.ps1")
    assert r"chatmed@sha256:[0-9a-f]{64}$" in text
    assert "the app does not run the requested image digest" in text
