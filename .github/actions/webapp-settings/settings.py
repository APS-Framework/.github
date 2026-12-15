"""Apply a checked App Configuration label to one Linux Web App or slot."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request


class ConfigError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def az(*args):
    result = subprocess.run(
        [shutil.which("az") or "az", *args, "--only-show-errors"],
        capture_output=True, timeout=180, check=False,
    )
    if result.returncode:
        # CLI diagnostics can contain the request body or a secret.
        raise ConfigError(f"Azure CLI failed ({' '.join(args[:3])}). Check the target and permissions.")
    return result.stdout


def get_json(url, audience):
    subscription = os.environ.get("AZURE_SUBSCRIPTION_ID")
    scope = ["--subscription", subscription] if subscription else []
    token = az("account", "get-access-token", *scope, "--resource", audience,
               "--query", "accessToken", "-o", "tsv").decode().strip()
    request = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    with build_opener(NoRedirect).open(request, timeout=30) as response:
        return json.load(response)


def load_label(store, label):
    if not re.fullmatch(r"[a-zA-Z0-9-]+", store) or not re.fullmatch(r"[\w.:-]+", label):
        raise ConfigError("Expected one App Configuration store and an exact label.")
    endpoint = f"https://{store}.azconfig.io"
    url = endpoint + "/kv?" + urlencode({"label": label, "api-version": "1.0"})
    entries = {}
    while url:
        if not url.startswith(endpoint + "/kv?"):
            raise ConfigError("Unexpected App Configuration continuation URL.")
        page = get_json(url, "https://azconfig.io")
        for entry in page["items"]:
            key = entry["key"]
            if entry["label"] != label or key in entries:
                raise ConfigError("Unexpected label or duplicate setting.")
            entries[key] = entry
        link = page.get("@nextLink")
        url = urljoin(endpoint, link) if link else None
    return entries


def resolve(entries, contract, vault, environment):
    if not isinstance(contract, dict) or not contract or any(
        not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", k) for k in contract
    ):
        raise ConfigError("Invalid or empty settings contract.")
    missing = sorted(contract.keys() - entries.keys())
    if missing:
        raise ConfigError("Missing settings: " + ", ".join(missing))
    if entries.keys() - contract.keys():
        raise ConfigError("Label contains keys outside the approved settings contract.")
    settings = {}
    secrets = {}
    for key, rule in contract.items():
        if isinstance(rule, dict):
            rule = rule.get(environment)
        entry = entries[key]
        kind = (entry.get("content_type") or "").split(";")[0].lower()
        reference = kind == "application/vnd.microsoft.appconfig.keyvaultref+json"
        value = entry["value"]
        if isinstance(rule, str) and rule.startswith("vault:"):
            secret = rule.removeprefix("vault:")
            if not reference or not re.fullmatch("[a-zA-Z0-9-]+", vault) or not re.fullmatch("[a-zA-Z0-9-]+", secret):
                raise ConfigError(f"Expected a Key Vault reference for {key}.")
            expected = f"https://{vault}.vault.azure.net/secrets/{secret}"
            if json.loads(value).get("uri") != expected:
                raise ConfigError(f"Unexpected vault or secret for {key}.")
            secrets[key] = expected
            continue
        elif reference or rule not in ("string", "https", "boolean", "true", "false"):
            raise ConfigError(f"Invalid rule or unexpected reference for {key}.")
        if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\0"):
            raise ConfigError(f"Empty or invalid value for {key}.")
        if rule == "https" and (urlsplit(value).scheme != "https" or not urlsplit(value).hostname):
            raise ConfigError(f"Expected an HTTPS URL for {key}.")
        if rule == "boolean" and value not in ("true", "false"):
            raise ConfigError(f"Expected a boolean for {key}.")
        if rule in ("true", "false") and value != rule:
            raise ConfigError(f"Unexpected flag for {key} in this environment.")
        settings[key] = value
    # Resolve sensitive values only once the entire label has passed validation.
    for key, uri in secrets.items():
        value = get_json(uri + "?api-version=7.4", "https://vault.azure.net")["value"]
        if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\0"):
            raise ConfigError(f"Empty or invalid secret for {key}.")
        settings[key] = value
    return settings


def configure(env, check_only):
    store = env.get("APP_CONFIG_NAME", "")
    label = env.get("APP_CONFIG_LABEL", "")
    path = env.get("APP_SETTINGS_FILE", "")
    stack = env.get("RUNTIME_STACK", "")
    startup = env.get("STARTUP_COMMAND", "")
    settings = {}
    if store or label or path:
        if not (store and label and path):
            raise ConfigError("Specify app_config_name, app_config_label and app_settings_file together.")
        contract = json.loads(Path(path).read_text(encoding="utf-8"))
        settings = resolve(load_label(store, label), contract, env.get("KEY_VAULT_NAME", ""), env["TARGET_ENV"])
    if check_only:
        print(f"Validated {len(settings)} settings. No changes.")
        return
    if not env.get("APP_NAME") or not env.get("RESOURCE_GROUP"):
        raise ConfigError("Specify the target Web App and resource group.")
    target = ["--name", env["APP_NAME"], "--resource-group", env["RESOURCE_GROUP"]]
    if env.get("SLOT"):
        target += ["--slot", env["SLOT"]]
    if env.get("AZURE_SUBSCRIPTION_ID"):
        target += ["--subscription", env["AZURE_SUBSCRIPTION_ID"]]
    runtime = []
    if stack:
        runtime += ["--linux-fx-version", stack]
    if startup:
        runtime += ["--startup-file", startup]
    if runtime:
        az("webapp", "config", "set", *target, *runtime, "-o", "none")
    if settings:
        # Outside the workspace, mode 0600. Neither argv nor workflow outputs contain the values.
        with tempfile.TemporaryDirectory() as directory:
            with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False, encoding="utf-8") as file:
                json.dump(settings, file)
            az("webapp", "config", "appsettings", "set", *target, "--settings", "@" + file.name, "-o", "none")
    print(f"Web App configuration applied ({len(settings)} settings).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Resolve and validate without writing to Azure.")
    try:
        configure(os.environ, parser.parse_args().check)
    except ConfigError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        # No raw response, exception text or CLI output in the job log.
        sys.exit(f"Cannot load Web App configuration ({type(exc).__name__}). Check the contract, store and vault access.")
