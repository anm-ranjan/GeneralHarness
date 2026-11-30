"""Machine-local MCP server settings, set from Settings > MCP.

agent_config.yaml's ``mcp`` section (``enabled`` and ``servers``) is the
installed default. Saving in Settings writes ``<data>/mcp_settings.json``
(data/ is host-local and survives syncs), which then replaces that section on
this machine until "Use config default" deletes it. Every change is applied
at once: servers are started, stopped or restarted in the background
(backend/agent/mcp_tools.py), and their tools are offered from the next model
request. Server stderr goes to ``<logs>/mcp/<name>.log``.

Server ``env`` and ``headers`` values whose name looks secret (KEY, TOKEN,
SECRET, PASSWORD, AUTH, COOKIE) are never returned: the UI gets ``MASK`` and
sending ``MASK`` back keeps the saved value. The file is a protected path
(``utils.is_protected_path``), so agent tools never read or change it.
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

import mcp_tools
import utils

FILE_NAME = "mcp_settings.json"
MASK = "********"
_SECRET = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH|COOKIE)", re.I)
_lock = threading.Lock()


class SettingsError(ValueError):
    pass


def _path() -> Path:
    return Path(utils.DATA_DIR) / FILE_NAME


def log_dir() -> str:
    return os.path.join(utils.LOG_DIR, "mcp")


def _read_file() -> dict | None:
    try:
        data = json.loads(_path().read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_file(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), "utf-8")
    try:
        os.chmod(tmp, 0o600)  # may hold tokens
    except OSError:
        pass
    os.replace(tmp, path)


def _config() -> tuple[bool, list[dict], str]:
    return mcp_tools.config_from_yaml(utils.CONFIG)


def effective() -> tuple[str, bool, list[dict], str]:
    """(source, enabled, servers, error): Settings when saved, else agent_config.yaml."""
    saved = _read_file()
    if saved is not None:
        try:
            return "settings", bool(saved.get("enabled")), mcp_tools.normalize_servers(saved.get("servers")), ""
        except mcp_tools.ConfigError as exc:
            return "settings", False, [], str(exc)
    enabled, servers, error = _config()
    return "config", enabled, servers, error


def apply_saved() -> None:
    """Start/stop servers to match the settings in effect (non-blocking)."""
    _source, enabled, servers, _error = effective()
    mcp_tools.manager.configure(enabled, servers, log_dir())


def _masked(spec: dict) -> dict:
    out = dict(spec)
    for field in ("env", "headers"):
        out[field] = {k: (MASK if _SECRET.search(k) and v else v) for k, v in spec[field].items()}
    return out


def _unmask(spec: dict, old: dict | None) -> dict:
    for field in ("env", "headers"):
        previous = (old or {}).get(field) or {}
        spec[field] = {k: (previous.get(k, "") if v == MASK else v) for k, v in spec[field].items()}
    return spec


def current() -> dict:
    source, enabled, servers, error = effective()
    config_enabled, config_servers, config_error = _config()
    ok, missing = mcp_tools.available()
    status = {row["name"]: row for row in mcp_tools.manager.status()}
    return {
        "source": source,
        "enabled": enabled,
        "error": error,
        "package_ok": ok,
        "package_error": missing,
        "servers": [{**_masked(s), "status": status.get(s["name"], {"state": "off" if not (enabled and s["enabled"]) else "stopped"})}
                    for s in servers],
        "config": {"enabled": config_enabled, "servers": [s["name"] for s in config_servers], "error": config_error},
        "approval_choices": list(mcp_tools.APPROVAL_CHOICES),
    }


def save(values: dict) -> dict:
    """Replace the MCP settings of this machine with {enabled, servers}."""
    if not isinstance(values, dict):
        raise SettingsError("Expected {enabled, servers}.")
    with _lock:
        _source, _enabled, old_servers, _error = effective()
        old = {s["name"]: s for s in old_servers}
        try:
            servers = mcp_tools.normalize_servers(values.get("servers") or [])
        except mcp_tools.ConfigError as exc:
            raise SettingsError(str(exc)) from None
        servers = [_unmask(s, old.get(s["name"])) for s in servers]
        _write_file({"enabled": bool(values.get("enabled")), "servers": servers})
        apply_saved()
    return current()


def reset() -> dict:
    """Back to agent_config.yaml."""
    with _lock:
        try:
            _path().unlink()
        except FileNotFoundError:
            pass
        apply_saved()
    return current()


def restart(name: str) -> dict:
    if not mcp_tools.manager.restart(name):
        raise SettingsError(f"MCP server {name!r} is not running; enable it first.")
    return current()
