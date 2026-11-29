"""Optionally pull bot secrets from Azure Key Vault into ``os.environ``.

On `uris-assistant` (the Azure VM), the bot runs with a system-assigned Managed
Identity that has `get`/`list` on secrets in `kv-uri-assistant`. Local dev keeps
using `bot/.env`. Set ``BOT_USE_KEY_VAULT=1`` + ``AZURE_KEY_VAULT_NAME=...`` to
enable the fetch. Existing env values are never overwritten — useful for
local override and for non-secret keys that always live in env.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger(__name__)

# env var name -> Key Vault secret name. KV secret names can't contain
# underscores, so we use kebab-case for the vault side.
_SECRET_MAP: dict[str, str] = {
    "SLACK_BOT_TOKEN": "slack-bot-token",
    "SLACK_APP_TOKEN": "slack-app-token",
    "SLACK_SIGNING_SECRET": "slack-signing-secret",
    "SLACK_USER_TOKEN": "slack-user-token",
    "SLACK_XOXC_TOKEN": "slack-xoxc-token",
    "SLACK_XOXD_TOKEN": "slack-xoxd-token",
    # cursor-agent CLI auth — created at https://cursor.com/dashboard.
    # Inherited by cursor-agent subprocesses since spawn_agent() doesn't
    # override env=. ToS requires API-key auth (not OAuth/JWT) for headless.
    "CURSOR_API_KEY": "cursor-api-key",
    # MCP-side secrets — read by bot/mcp_setup.py to render .cursor/mcp.json
    # for cursor-agent. Each MCP package picks them up via its own env-var name.
    "NOTION_TOKEN": "notion-token",
    # `bot_gh` GH token: used both by the github MCP (for cursor-agent's
    # github tools — see mcp_setup.py, which prefers this over the urh PAT)
    # AND by bot.github_auto_approve for approving your-org/* PRs.
    # On the VM there's no urh PAT in env at all - it's a work-only box.
    "GITHUB_BOT_GH_TOKEN": "github-bot_gh-pat",
}


def secret_map() -> dict[str, str]:
    """Public copy of the env -> KV-secret mapping (used by the push script)."""
    return dict(_SECRET_MAP)


def populate_from_key_vault() -> int:
    """Fetch known secrets from Azure Key Vault into env. Returns count loaded.

    No-op unless ``BOT_USE_KEY_VAULT`` is truthy. Skips keys already set in env
    so a local override (or a partial .env on the VM) wins. Failures to fetch a
    single secret are logged but don't abort startup — config validation will
    surface any genuinely-missing required values.
    """
    flag = os.environ.get("BOT_USE_KEY_VAULT", "").strip().lower()
    if flag not in ("1", "true", "yes", "on"):
        return 0

    vault = os.environ.get("AZURE_KEY_VAULT_NAME", "").strip()
    if not vault:
        log.warning("BOT_USE_KEY_VAULT set but AZURE_KEY_VAULT_NAME is empty")
        return 0

    try:
        from azure.identity import DefaultAzureCredential
        from azure.keyvault.secrets import SecretClient
    except ImportError as e:
        raise RuntimeError(
            "BOT_USE_KEY_VAULT=1 requires azure-identity + azure-keyvault-secrets "
            "(see bot/requirements.txt)"
        ) from e

    url = f"https://{vault}.vault.azure.net/"
    client = SecretClient(vault_url=url, credential=DefaultAzureCredential())

    n = 0
    for env_name, secret_name in _SECRET_MAP.items():
        if os.environ.get(env_name, "").strip():
            continue
        try:
            sec = client.get_secret(secret_name)
        except Exception as e:  # 404, network, auth — log and continue
            log.debug("kv miss %s (%s): %s", env_name, secret_name, e)
            continue
        if sec.value:
            os.environ[env_name] = sec.value
            n += 1
    log.info("loaded %d secret(s) from key vault %s", n, vault)
    return n
