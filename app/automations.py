"""Live automation editing through Home Assistant's config REST API.

Endpoints used (all UI-managed automations, i.e. those stored in
``automations.yaml`` with an ``id``):

    GET    /api/config/automation/config/<id>   read one automation's config
    POST   /api/config/automation/config/<id>   create or replace (HA validates
                                                 and reloads automatically)
    DELETE /api/config/automation/config/<id>   delete

Safety model (mirrors the dashboard tools):
  * every write/delete first saves the current config to the backup dir
  * ``dry_run=True`` previews the result without touching HA
  * a best-practice linter returns warnings with every preview/save
    (warnings never block a save; HA's own validation is the gate)
"""
import copy
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from app import config
from app.config import HA_URL, get_ha_headers
from app.hass import get_client

logger = logging.getLogger(__name__)

# HA accepts both singular and plural top-level keys (plural since 2024.10).
# We treat each pair as one logical key when merging.
_KEY_ALIASES = {
    "trigger": "triggers",
    "triggers": "trigger",
    "condition": "conditions",
    "conditions": "condition",
    "action": "actions",
    "actions": "action",
}

_SAFE_ID = re.compile(r"^[A-Za-z0-9_\-]+$")


class AutomationError(Exception):
    """Raised for user-facing automation errors."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _config_url(automation_id: str) -> str:
    return f"{HA_URL}/api/config/automation/config/{automation_id}"


async def _resolve_id(ref: str) -> str:
    """Accept an automation id or an ``automation.*`` entity_id; return the id."""
    ref = (ref or "").strip()
    if not ref:
        raise AutomationError("An automation id or entity_id is required.")

    if ref.startswith("automation."):
        client = await get_client()
        resp = await client.get(f"{HA_URL}/api/states/{ref}", headers=get_ha_headers())
        if resp.status_code == 404:
            raise AutomationError(f"No automation entity named {ref}.")
        resp.raise_for_status()
        auto_id = (resp.json().get("attributes") or {}).get("id")
        if not auto_id:
            raise AutomationError(
                f"{ref} has no id attribute, so it is not UI-editable "
                "(it is probably defined in YAML without an `id:`)."
            )
        ref = str(auto_id)

    if not _SAFE_ID.match(ref):
        raise AutomationError(f"Invalid automation id: {ref!r}")
    return ref


def _validate(cfg: Any) -> None:
    """Cheap structural checks. HA performs the authoritative validation."""
    if not isinstance(cfg, dict):
        raise AutomationError("Automation config must be an object.")
    if not isinstance(cfg.get("alias"), str) or not cfg["alias"].strip():
        raise AutomationError("Automation config needs a non-empty `alias`.")
    if "trigger" not in cfg and "triggers" not in cfg:
        raise AutomationError("Automation config needs `triggers`.")
    if "action" not in cfg and "actions" not in cfg:
        raise AutomationError("Automation config needs `actions`.")


def _merge(existing: Dict[str, Any], changes: Dict[str, Any]) -> Dict[str, Any]:
    """Shallow-merge ``changes`` into ``existing``.

    * Lists (triggers/conditions/actions) are replaced wholesale, never
      spliced — pass the full new list.
    * singular/plural key variants are treated as the same key, so sending
      ``triggers`` replaces an existing ``trigger`` instead of duplicating it.
    * Setting a key to ``None`` removes it.
    """
    merged = copy.deepcopy(existing)
    for key, value in changes.items():
        alias = _KEY_ALIASES.get(key)
        if alias:
            merged.pop(alias, None)
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def _walk(node: Any):
    """Yield every dict found anywhere inside a nested config."""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


# ---------------------------------------------------------------------------
# Best-practice linter (from the home-assistant-best-practices skill)
# ---------------------------------------------------------------------------

def lint_automation(cfg: Dict[str, Any]) -> List[str]:
    """Return human-readable best-practice warnings. Never raises."""
    warnings: List[str] = []
    try:
        triggers = _as_list(cfg.get("triggers", cfg.get("trigger")))
        actions = _as_list(cfg.get("actions", cfg.get("action")))
        mode = cfg.get("mode", "single")

        for node in _walk(cfg):
            # Template conditions that are really numeric comparisons
            if node.get("condition") == "template":
                tpl = str(node.get("value_template", ""))
                if re.search(r"\|\s*(float|int)", tpl) and re.search(r"[<>]", tpl):
                    warnings.append(
                        "Template condition does a numeric comparison; use "
                        "`condition: numeric_state` with above/below instead."
                    )
                elif "is_state(" in tpl or "now()" in tpl:
                    warnings.append(
                        "Template condition could be a native `state` / `time` "
                        "condition (validated at load, not at runtime)."
                    )

            # wait_template -> wait_for_trigger
            if "wait_template" in node:
                warnings.append(
                    "`wait_template` polls; prefer `wait_for_trigger` with a "
                    "state trigger (note: it waits for a *change*, so behaviour "
                    "differs if the state is already true)."
                )

            # device_id is fragile
            if "device_id" in node:
                warnings.append(
                    "`device_id` breaks when a device is re-added; prefer "
                    "`entity_id` (or `device_ieee` for ZHA buttons)."
                )

            # mireds were removed
            if "color_temp" in node and "color_temp_kelvin" not in node:
                warnings.append(
                    "`color_temp` (mireds) was removed in 2026.3; use "
                    "`color_temp_kelvin`."
                )

            # Removed presence triggers/conditions (2026.5)
            if node.get("type") in ("entered_home", "left_home", "is_home", "is_not_home"):
                warnings.append(
                    "Person/device-tracker `entered_home`/`left_home`/`is_home` "
                    "device triggers and conditions were removed in 2026.5; use "
                    "a `state` trigger/condition (`home` / `not_home`)."
                )

        # Mode heuristics
        waits_or_delays = any(
            isinstance(n, dict) and any(k in n for k in ("delay", "wait_for_trigger", "wait_template"))
            for n in _walk(actions)
        )
        if mode == "single" and waits_or_delays:
            warnings.append(
                "`mode: single` with delays/waits ignores re-triggers while "
                "running. For timeouts that should reset (motion lights) use "
                "`mode: restart`; for ordered processing use `queued`."
            )

        if not triggers:
            warnings.append("Automation has no triggers and will never run.")
    except Exception as exc:  # linting must never break a save
        logger.debug("lint_automation failed: %s", exc)

    # De-duplicate while preserving order
    seen, unique = set(), []
    for w in warnings:
        if w not in seen:
            seen.add(w)
            unique.append(w)
    return unique


# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------

def _backup_prefix(automation_id: Optional[str] = None) -> str:
    return f"automation_{automation_id}_" if automation_id else "automation_"


def _write_backup(automation_id: str, cfg: Dict[str, Any]) -> str:
    os.makedirs(config.HASS_MCP_BACKUP_DIR, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    backup_id = f"{_backup_prefix(automation_id)}{stamp}.json"
    with open(os.path.join(config.HASS_MCP_BACKUP_DIR, backup_id), "w") as f:
        json.dump(cfg, f, indent=2)
    return backup_id


def list_backups(ref: Optional[str] = None) -> List[Dict[str, str]]:
    """List automation backups, oldest first. ``ref`` must be an id here."""
    d = config.HASS_MCP_BACKUP_DIR
    if not os.path.isdir(d):
        return []
    if ref and not _SAFE_ID.match(ref):
        raise AutomationError(f"Invalid automation id: {ref!r}")
    # Anchor on the timestamp suffix so id "hall" never matches "hall_motion".
    if ref:
        pattern = re.compile(
            rf"^automation_{re.escape(ref)}_\d{{8}}T\d{{6}}_\d{{6}}Z\.json$"
        )
    else:
        pattern = re.compile(r"^automation_.+\.json$")
    return [
        {"backup_id": n, "path": os.path.join(d, n)}
        for n in sorted(os.listdir(d))
        if pattern.match(n)
    ]


# ---------------------------------------------------------------------------
# Public operations
# ---------------------------------------------------------------------------

async def _fetch(automation_id: str) -> Optional[Dict[str, Any]]:
    client = await get_client()
    resp = await client.get(_config_url(automation_id), headers=get_ha_headers())
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


async def get_automation_config(ref: str) -> Dict[str, Any]:
    """Read one automation's full config (triggers, conditions, actions, mode)."""
    auto_id = await _resolve_id(ref)
    cfg = await _fetch(auto_id)
    if cfg is None:
        raise AutomationError(
            f"No editable config for id {auto_id}. Automations defined by hand "
            "in YAML without an `id:` cannot be read through this API."
        )
    return {"id": auto_id, "config": cfg, "warnings": lint_automation(cfg)}


async def _save(auto_id: str, cfg: Dict[str, Any]) -> None:
    client = await get_client()
    resp = await client.post(_config_url(auto_id), headers=get_ha_headers(), json=cfg)
    if resp.status_code >= 400:
        # HA returns a useful validation message in the body
        try:
            detail = resp.json().get("message") or resp.text
        except Exception:
            detail = resp.text
        raise AutomationError(f"Home Assistant rejected the config: {detail}")


async def create_automation(
    cfg: Dict[str, Any],
    automation_id: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Create a new automation. Fails if the id already exists."""
    _validate(cfg)
    auto_id = automation_id or str(int(time.time() * 1000))
    if not _SAFE_ID.match(auto_id):
        raise AutomationError(f"Invalid automation id: {auto_id!r}")

    warnings = lint_automation(cfg)
    if await _fetch(auto_id) is not None:
        raise AutomationError(
            f"An automation with id {auto_id} already exists; use update_automation."
        )

    if dry_run:
        return {"dry_run": True, "id": auto_id, "config": cfg, "warnings": warnings}

    await _save(auto_id, cfg)
    return {"saved": True, "id": auto_id, "config": cfg, "warnings": warnings}


async def update_automation(
    ref: str,
    changes: Dict[str, Any],
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Merge ``changes`` into an existing automation (see ``_merge`` rules)."""
    if not isinstance(changes, dict) or not changes:
        raise AutomationError("`changes` must be a non-empty object.")

    auto_id = await _resolve_id(ref)
    existing = await _fetch(auto_id)
    if existing is None:
        raise AutomationError(f"No editable config for id {auto_id}.")

    merged = _merge(existing, changes)
    _validate(merged)
    warnings = lint_automation(merged)

    if dry_run:
        return {
            "dry_run": True,
            "id": auto_id,
            "before": existing,
            "after": merged,
            "warnings": warnings,
        }

    backup_id = _write_backup(auto_id, existing)
    await _save(auto_id, merged)
    return {
        "saved": True,
        "id": auto_id,
        "backup_id": backup_id,
        "config": merged,
        "warnings": warnings,
    }


async def delete_automation(ref: str) -> Dict[str, Any]:
    """Delete an automation (config is backed up first)."""
    auto_id = await _resolve_id(ref)
    existing = await _fetch(auto_id)
    if existing is None:
        raise AutomationError(f"No editable config for id {auto_id}.")

    backup_id = _write_backup(auto_id, existing)
    client = await get_client()
    resp = await client.delete(_config_url(auto_id), headers=get_ha_headers())
    resp.raise_for_status()
    return {"deleted": True, "id": auto_id, "backup_id": backup_id}


async def restore_automation(backup_id: str) -> Dict[str, Any]:
    """Restore an automation from a backup file (recreates it if deleted)."""
    if not re.fullmatch(r"automation_[A-Za-z0-9_\-]+_\d{8}T\d{6}_\d{6}Z\.json", backup_id or ""):
        raise AutomationError("Invalid backup_id.")
    path = os.path.join(config.HASS_MCP_BACKUP_DIR, backup_id)
    if not os.path.isfile(path):
        raise AutomationError(f"Backup not found: {backup_id}")

    auto_id = backup_id[len("automation_"):].rsplit("_", 2)[0]
    with open(path) as f:
        cfg = json.load(f)
    _validate(cfg)

    current = await _fetch(auto_id)
    pre_restore = _write_backup(auto_id, current) if current is not None else None
    await _save(auto_id, cfg)
    return {
        "restored": True,
        "id": auto_id,
        "from_backup": backup_id,
        "pre_restore_backup_id": pre_restore,
        "config": cfg,
    }
