"""Settings for the search SDK (Python 3.11+ standard library only)."""

import os
from pathlib import Path
import tomllib


def _env_bool(name: str) -> bool:
    value = os.environ[name].strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean (0/1, false/true, no/yes, off/on)")


def load_tool_network_config() -> dict:
    """Load [tools] from SAC_TOOLS_CONFIG or optional ./sac-tools.toml.

    Explicitly configured files must exist. Environment values override TOML.
    SearchTools validates the final values before creating its workspace.
    """
    explicit = os.environ.get("SAC_TOOLS_CONFIG")
    path = Path(explicit) if explicit else Path.cwd() / "sac-tools.toml"
    settings = {}
    if explicit or path.exists():
        with path.open("rb") as handle:
            document = tomllib.load(handle)
        if set(document) - {"tools"}:
            raise ValueError("Only the [tools] section is supported")
        settings = document.get("tools", {})
        allowed = {"timeout_s", "max_retries", "search_fetch_multiplier", "auto_save",
                   "max_concurrency", "max_batch_size", "max_resource_bytes"}
        if not isinstance(settings, dict) or set(settings) - allowed:
            raise ValueError("Unsupported [tools] setting")
        settings = dict(settings)
    if "SAC_TOOL_TIMEOUT_S" in os.environ:
        settings["timeout_s"] = float(os.environ["SAC_TOOL_TIMEOUT_S"])
    if "SAC_TOOL_MAX_RETRIES" in os.environ:
        settings["max_retries"] = int(os.environ["SAC_TOOL_MAX_RETRIES"])
    if "SAC_SEARCH_FETCH_MULTIPLIER" in os.environ:
        settings["search_fetch_multiplier"] = int(os.environ["SAC_SEARCH_FETCH_MULTIPLIER"])
    if "SAC_SANITIZE_SEARCH_QUERY" in os.environ:
        settings["sanitize_search_query"] = _env_bool("SAC_SANITIZE_SEARCH_QUERY")
    if "SAC_AUTO_SAVE" in os.environ:
        settings["auto_save"] = _env_bool("SAC_AUTO_SAVE")
    if "SAC_MAX_RESOURCE_BYTES" in os.environ:
        settings["max_resource_bytes"] = int(os.environ["SAC_MAX_RESOURCE_BYTES"])
    if "SAC_MAX_CONCURRENCY" in os.environ:
        settings["max_concurrency"] = int(os.environ["SAC_MAX_CONCURRENCY"])
    if "SAC_MAX_BATCH_SIZE" in os.environ:
        settings["max_batch_size"] = int(os.environ["SAC_MAX_BATCH_SIZE"])
    if "SAC_SEARCH_BLOCKED_DOMAINS" in os.environ:
        settings["blocked_domains"] = tuple(
            domain.strip() for domain in os.environ["SAC_SEARCH_BLOCKED_DOMAINS"].split(",")
            if domain.strip()
        )
    return settings
