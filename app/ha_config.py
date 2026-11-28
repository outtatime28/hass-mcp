"""Read and edit scripts, scenes, helpers and blueprints.

Transport per resource type (all UI-managed items only):

    scripts     REST  /api/config/script/config/<id>      GET / POST / DELETE
    scenes      REST  /api/config/scene/config/<id>       GET / POST / DELETE
    helpers     WS    <domain>/list|create|update|delete  (input_*, counter,
                                                           timer, schedule)
    blueprints  WS    blueprint/list|import|save|delete

Safety model (same as the automation and dashboard tools):
  * every update/delete first writes a JSON backup to HASS_MCP_BACKUP_DIR
  * ``dry_run=True`` previews a change without touching Home Assistant
  * a best-practice linter returns warnings with every preview/save
    (warnings never block; Home Assistant's own validation is the gate)

Known limits (Home Assistant does not expose these over its API):
  * YAML-defined scripts/scenes/helpers cannot be read or edited
  * helpers backed by config entries (template, group, threshold, ...) are
    not covered; only the storage-collection helpers listed in HELPER_DOMAINS
  * the raw YAML of a *local* blueprint cannot be read back, so overwriting
    or deleting one cannot be backed up (hence ``confirm`` on delete)
"""
import copy
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from app import config
from app.config import HA_URL, get_ha_headers
from app.hass import get_client
from app.ws import call_ws, HassWebSocketError

logger = logging.getLogger(__name__)


class ConfigError(Exception):
    """Raised for user-facing errors."""


HELPER_DOMAINS = (
    "input_boolean", "input_button", "input_number", "input_select",
    "input_text", "input_datetime", "counter", "timer", "schedule",
)
BLUEPRINT_DOMAINS = ("automation", "script", "template")

_SAFE_ID = re.compile(r"^[A-Za-z0-9_\-]+$")
_SCRIPT_ID = re.compile(r"^[a-z0-9_]+$")
_BLUEPRINT_PATH = re.compile(r"^[A-Za-z0-9_\-]+(/[A-Za-z0-9_\-]+)*\.yaml$")
_BACKUP_NAME = re.compile(
    r"^(?P<kind>script|scene|helper)_(?P<ident>[A-Za-z0-9_\-]+)_"
    r"(?P<stamp>\d{8}T\d{6}_\d{6}Z)\.json$"
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _walk(node: Any):
    """Yield every dict nested anywhere inside ``node``."""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _dedupe(items: List[str]) -> List[str]:
    seen, out = set(), []
    for i in items:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_") or "item"


# ---------------------------------------------------------------------------
# Linters (best practices from the home-assistant-best-practices skill)
# ---------------------------------------------------------------------------

def _lint_nodes(cfg: Any) -> List[str]:
    """Rules that apply to any config containing actions/conditions."""
    warnings: List[str] = []
    for node in _walk(cfg):
        if node.get("condition") == "template":
            tpl = str(node.get("value_template", ""))
            uses_trigger = "trigger." in tpl
            if re.search(r"\|\s*(float|int)", tpl) and re.search(r"[<>]", tpl) and not uses_trigger:
                warnings.append(
                    "Template condition does a numeric comparison; use "
                    "`condition: numeric_state` with above/below instead."
                )
            elif ("is_state(" in tpl or "now()" in tpl) and not uses_trigger:
                warnings.append(
                    "Template condition could be a native `state` / `time` condition."
                )
        if "wait_template" in node:
            warnings.append(
                "`wait_template` polls; prefer `wait_for_trigger` with a state "
                "trigger (it waits for a *change*, so behaviour differs if the "
                "state is already true)."
            )
        if "device_id" in node:
            warnings.append(
                "`device_id` breaks when a device is re-added; prefer `entity_id`."
            )
        if "color_temp" in node and "color_temp_kelvin" not in node:
            warnings.append(
                "`color_temp` (mireds) was removed in 2026.3; use `color_temp_kelvin`."
            )
    return warnings


def lint_script(cfg: Dict[str, Any]) -> List[str]:
    warnings: List[str] = []
    try:
        seq = cfg.get("sequence")
        if not seq:
            warnings.append("Script has an empty `sequence` and will do nothing.")
        warnings += _lint_nodes(cfg)
        if cfg.get("mode") in ("queued", "parallel") and "max" not in cfg:
            warnings.append(
                "`mode: queued/parallel` defaults to max 10 runs; set `max` "
                "deliberately if that matters."
            )
    except Exception as exc:  # linting must never break a save
        logger.debug("lint_script failed: %s", exc)
    return _dedupe(warnings)


def lint_scene(cfg: Dict[str, Any]) -> List[str]:
    warnings: List[str] = []
    try:
        entities = cfg.get("entities") or {}
        if not entities:
            warnings.append("Scene has no entities and will do nothing.")
        for ent, val in entities.items():
            state = val.get("state") if isinstance(val, dict) else val
            if state in ("unavailable", "unknown"):
                warnings.append(
                    f"{ent} is stored as '{state}' - the scene will set it to "
                    "that state. Re-capture the scene or fix the entity."
                )
        warnings += [w for w in _lint_nodes(entities) if "color_temp" in w]
    except Exception as exc:
        logger.debug("lint_scene failed: %s", exc)
    return _dedupe(warnings)


# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------

def _write_backup(kind: str, ident: str, data: Any, domain: Optional[str] = None) -> str:
    os.makedirs(config.HASS_MCP_BACKUP_DIR, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    file_ident = f"{domain}__{ident}" if domain else ident
    backup_id = f"{kind}_{file_ident}_{stamp}.json"
    envelope = {
        "kind": kind,
        "id": ident,
        "domain": domain,
        "saved_at": stamp,
        "data": data,
    }
    with open(os.path.join(config.HASS_MCP_BACKUP_DIR, backup_id), "w") as f:
        json.dump(envelope, f, indent=2)
    return backup_id


def list_backups(kind: Optional[str] = None, item_id: Optional[str] = None) -> List[Dict[str, str]]:
    """List backups, oldest first. ``item_id`` for helpers is ``domain__id``."""
    d = config.HASS_MCP_BACKUP_DIR
    if kind is not None and kind not in ("script", "scene", "helper"):
        raise ConfigError("kind must be one of: script, scene, helper")
    if item_id is not None and not _SAFE_ID.match(item_id):
        raise ConfigError(f"Invalid id: {item_id!r}")
    if not os.path.isdir(d):
        return []
    out = []
    for name in sorted(os.listdir(d)):
        m = _BACKUP_NAME.match(name)
        if not m:
            continue
        if kind and m["kind"] != kind:
            continue
        if item_id and m["ident"] != item_id:  # exact match, not a prefix
            continue
        out.append({"backup_id": name, "kind": m["kind"], "id": m["ident"],
                    "path": os.path.join(d, name)})
    return out


def _read_backup(backup_id: str) -> Dict[str, Any]:
    if not _BACKUP_NAME.match(backup_id or ""):
        raise ConfigError("Invalid backup_id.")
    path = os.path.join(config.HASS_MCP_BACKUP_DIR, backup_id)
    if not os.path.isfile(path):
        raise ConfigError(f"Backup not found: {backup_id}")
    with open(path) as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# REST-managed resources: scripts and scenes
# ---------------------------------------------------------------------------

def _validate_script(cfg: Any) -> None:
    if not isinstance(cfg, dict):
        raise ConfigError("Script config must be an object.")
    if not isinstance(cfg.get("alias"), str) or not cfg["alias"].strip():
        raise ConfigError("Script config needs a non-empty `alias`.")
    if "sequence" not in cfg:
        raise ConfigError("Script config needs a `sequence`.")


def _validate_scene(cfg: Any) -> None:
    if not isinstance(cfg, dict):
        raise ConfigError("Scene config must be an object.")
    if not isinstance(cfg.get("name"), str) or not cfg["name"].strip():
        raise ConfigError("Scene config needs a non-empty `name`.")
    if not isinstance(cfg.get("entities"), dict):
        raise ConfigError("Scene config needs an `entities` object.")


def _merge_flat(existing: Dict[str, Any], changes: Dict[str, Any]) -> Dict[str, Any]:
    """Shallow merge; lists are replaced wholesale; None removes a key."""
    merged = copy.deepcopy(existing)
    for key, value in changes.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def _merge_scene(existing: Dict[str, Any], changes: Dict[str, Any]) -> Dict[str, Any]:
    """Like _merge_flat, but ``entities`` merges per entity: new/changed
    entities are set, and an entity set to None is removed."""
    changes = dict(changes)
    ent_changes = changes.pop("entities", None)
    merged = _merge_flat(existing, changes)
    if ent_changes is not None:
        if not isinstance(ent_changes, dict):
            raise ConfigError("`entities` must be an object of entity_id -> state/attributes.")
        entities = copy.deepcopy(merged.get("entities") or {})
        for ent, val in ent_changes.items():
            if val is None:
                entities.pop(ent, None)
            else:
                entities[ent] = val
        merged["entities"] = entities
    return merged


@dataclass(frozen=True)
class _RestKind:
    name: str
    id_re: "re.Pattern[str]"
    validate: Callable[[Any], None]
    merge: Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]
    lint: Callable[[Dict[str, Any]], List[str]]


_KINDS: Dict[str, _RestKind] = {
    "script": _RestKind("script", _SCRIPT_ID, _validate_script, _merge_flat, lint_script),
    "scene": _RestKind("scene", _SAFE_ID, _validate_scene, _merge_scene, lint_scene),
}


def _rest_url(kind: str, ident: str) -> str:
    return f"{HA_URL}/api/config/{kind}/config/{ident}"


async def _fetch(kind: str, ident: str) -> Optional[Dict[str, Any]]:
    client = await get_client()
    resp = await client.get(_rest_url(kind, ident), headers=get_ha_headers())
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


async def _save(kind: str, ident: str, cfg: Dict[str, Any]) -> None:
    client = await get_client()
    resp = await client.post(_rest_url(kind, ident), headers=get_ha_headers(), json=cfg)
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("message") or resp.text
        except Exception:
            detail = resp.text
        raise ConfigError(f"Home Assistant rejected the {kind} config: {detail}")


async def _registry_unique_id(entity_id: str) -> Optional[str]:
    try:
        entry = await call_ws("config/entity_registry/get", entity_id=entity_id)
    except HassWebSocketError:
        return None
    return (entry or {}).get("unique_id")


async def _resolve(kind: str, ref: str) -> str:
    """Turn an id or ``<kind>.*`` entity_id into the config id."""
    spec = _KINDS[kind]
    ref = (ref or "").strip()
    if not ref:
        raise ConfigError(f"A {kind} id or entity_id is required.")

    if ref.startswith(f"{kind}."):
        entity_id = ref
        if kind == "scene":
            client = await get_client()
            resp = await client.get(f"{HA_URL}/api/states/{entity_id}", headers=get_ha_headers())
            if resp.status_code == 404:
                raise ConfigError(f"No scene entity named {entity_id}.")
            resp.raise_for_status()
            ref = str((resp.json().get("attributes") or {}).get("id") or "")
            if not ref:
                raise ConfigError(
                    f"{entity_id} has no id attribute, so it is not UI-editable "
                    "(it was defined in YAML or created at runtime by scene.create)."
                )
        else:
            # A script's config key is its original object id; the entity
            # may have been renamed since, so ask the entity registry first.
            ref = await _registry_unique_id(entity_id) or entity_id.split(".", 1)[1]

    if not spec.id_re.match(ref):
        raise ConfigError(f"Invalid {kind} id: {ref!r}")
    return ref


async def get_config(kind: str, ref: str) -> Dict[str, Any]:
    ident = await _resolve(kind, ref)
    cfg = await _fetch(kind, ident)
    if cfg is None:
        raise ConfigError(
            f"No editable config for {kind} id {ident}. Items defined by hand in "
            "YAML cannot be read through this API."
        )
    return {"id": ident, "config": cfg, "warnings": _KINDS[kind].lint(cfg)}


async def _new_id(kind: str, cfg: Dict[str, Any]) -> str:
    if kind == "scene":
        return str(int(time.time() * 1000))
    base = _slug(cfg.get("alias", ""))
    candidate, n = base, 2
    while await _fetch("script", candidate) is not None:
        candidate = f"{base}_{n}"
        n += 1
        if n > 50:
            raise ConfigError("Could not find a free script id; pass script_id explicitly.")
    return candidate


async def create_config(
    kind: str, cfg: Dict[str, Any], ident: Optional[str] = None, dry_run: bool = False
) -> Dict[str, Any]:
    spec = _KINDS[kind]
    spec.validate(cfg)
    if ident is None:
        ident = await _new_id(kind, cfg)
    elif not spec.id_re.match(ident):
        raise ConfigError(f"Invalid {kind} id: {ident!r}")
    elif await _fetch(kind, ident) is not None:
        raise ConfigError(f"A {kind} with id {ident} already exists; use update.")

    warnings = spec.lint(cfg)
    out: Dict[str, Any] = {"id": ident, "config": cfg, "warnings": warnings}
    if kind == "script":
        out["entity_id"] = f"script.{ident}"
    if dry_run:
        return {"dry_run": True, **out}
    await _save(kind, ident, cfg)
    return {"saved": True, **out}


async def update_config(
    kind: str, ref: str, changes: Dict[str, Any], dry_run: bool = False
) -> Dict[str, Any]:
    spec = _KINDS[kind]
    if not isinstance(changes, dict) or not changes:
        raise ConfigError("`changes` must be a non-empty object.")
    ident = await _resolve(kind, ref)
    existing = await _fetch(kind, ident)
    if existing is None:
        raise ConfigError(f"No editable config for {kind} id {ident}.")

    merged = spec.merge(existing, changes)
    spec.validate(merged)
    warnings = spec.lint(merged)

    if dry_run:
        return {"dry_run": True, "id": ident, "before": existing,
                "after": merged, "warnings": warnings}

    backup_id = _write_backup(kind, ident, existing)
    await _save(kind, ident, merged)
    return {"saved": True, "id": ident, "backup_id": backup_id,
            "config": merged, "warnings": warnings}


async def delete_config(kind: str, ref: str) -> Dict[str, Any]:
    ident = await _resolve(kind, ref)
    existing = await _fetch(kind, ident)
    if existing is None:
        raise ConfigError(f"No editable config for {kind} id {ident}.")
    backup_id = _write_backup(kind, ident, existing)
    client = await get_client()
    resp = await client.delete(_rest_url(kind, ident), headers=get_ha_headers())
    resp.raise_for_status()
    return {"deleted": True, "id": ident, "backup_id": backup_id}


# ---------------------------------------------------------------------------
# Helpers (WebSocket storage collections)
# ---------------------------------------------------------------------------

_RESERVED_HELPER_KEYS = {"id", "type", "message_type"}


def _check_helper_domain(domain: str) -> None:
    if domain not in HELPER_DOMAINS:
        raise ConfigError(
            f"Unsupported helper domain {domain!r}. Supported: {', '.join(HELPER_DOMAINS)}."
        )


def _check_helper_payload(domain: str, payload: Dict[str, Any]) -> None:
    bad = (_RESERVED_HELPER_KEYS | {f"{domain}_id"}) & set(payload)
    if bad:
        raise ConfigError(f"Remove reserved key(s) from the helper config: {sorted(bad)}")


async def _helper_items(domain: str) -> List[Dict[str, Any]]:
    try:
        return await call_ws(f"{domain}/list") or []
    except HassWebSocketError as e:
        raise ConfigError(f"Could not list {domain} helpers: {e}")


async def _resolve_helper_id(domain: str, ref: str) -> str:
    ref = (ref or "").strip()
    if not ref:
        raise ConfigError("A helper id or entity_id is required.")
    if "." in ref:
        if not ref.startswith(f"{domain}."):
            raise ConfigError(f"{ref} is not a {domain} entity.")
        ref = await _registry_unique_id(ref) or ref.split(".", 1)[1]
    if not _SAFE_ID.match(ref):
        raise ConfigError(f"Invalid helper id: {ref!r}")
    return ref


async def _find_helper(domain: str, helper_id: str) -> Dict[str, Any]:
    for item in await _helper_items(domain):
        if item.get("id") == helper_id:
            return item
    raise ConfigError(
        f"No UI-created {domain} helper with id {helper_id}. Helpers defined in "
        "YAML cannot be edited through this API."
    )


async def list_helpers(domain: Optional[str] = None) -> Dict[str, Any]:
    if domain is not None:
        _check_helper_domain(domain)
    helpers: List[Dict[str, Any]] = []
    unavailable: List[str] = []
    for d in ([domain] if domain else HELPER_DOMAINS):
        try:
            items = await call_ws(f"{d}/list") or []
        except HassWebSocketError as e:
            if domain:
                raise ConfigError(f"Could not list {d} helpers: {e}")
            unavailable.append(d)  # integration not loaded on this install
            continue
        for item in items:
            helpers.append({**item, "domain": d, "entity_id": f"{d}.{item.get('id')}"})
    return {"count": len(helpers), "helpers": helpers, "unavailable_domains": unavailable}


async def create_helper(domain: str, cfg: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
    _check_helper_domain(domain)
    if not isinstance(cfg, dict) or not isinstance(cfg.get("name"), str) or not cfg["name"].strip():
        raise ConfigError("Helper config needs a non-empty `name`.")
    _check_helper_payload(domain, cfg)
    if dry_run:
        return {"dry_run": True, "domain": domain, "config": cfg}
    try:
        created = await call_ws(f"{domain}/create", **cfg)
    except HassWebSocketError as e:
        raise ConfigError(f"Home Assistant rejected the helper: {e}")
    item_id = (created or {}).get("id")
    return {"saved": True, "domain": domain, "id": item_id,
            "entity_id": f"{domain}.{item_id}" if item_id else None, "config": created}


async def update_helper(
    domain: str, ref: str, changes: Dict[str, Any], dry_run: bool = False
) -> Dict[str, Any]:
    _check_helper_domain(domain)
    if not isinstance(changes, dict) or not changes:
        raise ConfigError("`changes` must be a non-empty object.")
    _check_helper_payload(domain, changes)

    helper_id = await _resolve_helper_id(domain, ref)
    before = await _find_helper(domain, helper_id)
    after = {**before, **changes}

    if dry_run:
        return {"dry_run": True, "domain": domain, "id": helper_id,
                "before": before, "after": after}

    backup_id = _write_backup("helper", helper_id, before, domain=domain)
    try:
        updated = await call_ws(f"{domain}/update", **{f"{domain}_id": helper_id}, **changes)
    except HassWebSocketError as e:
        raise ConfigError(f"Home Assistant rejected the update: {e}")
    return {"saved": True, "domain": domain, "id": helper_id,
            "backup_id": backup_id, "config": updated}


async def delete_helper(domain: str, ref: str) -> Dict[str, Any]:
    _check_helper_domain(domain)
    helper_id = await _resolve_helper_id(domain, ref)
    before = await _find_helper(domain, helper_id)
    backup_id = _write_backup("helper", helper_id, before, domain=domain)
    try:
        await call_ws(f"{domain}/delete", **{f"{domain}_id": helper_id})
    except HassWebSocketError as e:
        raise ConfigError(f"Home Assistant refused to delete the helper: {e}")
    return {"deleted": True, "domain": domain, "id": helper_id, "backup_id": backup_id}


# ---------------------------------------------------------------------------
# Blueprints (WebSocket)
# ---------------------------------------------------------------------------

def _check_blueprint_domain(domain: str) -> None:
    if domain not in BLUEPRINT_DOMAINS:
        raise ConfigError(f"Blueprint domain must be one of: {', '.join(BLUEPRINT_DOMAINS)}.")


def _norm_blueprint_path(path: str) -> str:
    path = (path or "").strip()
    if path and not path.endswith(".yaml"):
        path += ".yaml"
    if not _BLUEPRINT_PATH.match(path):
        raise ConfigError(
            "Blueprint path must look like `author/name.yaml` "
            "(letters, digits, _ and - only)."
        )
    return path


async def list_blueprints(domain: Optional[str] = None) -> Dict[str, Any]:
    if domain is not None:
        _check_blueprint_domain(domain)
    blueprints: List[Dict[str, Any]] = []
    for d in ([domain] if domain else ("automation", "script")):
        try:
            result = await call_ws("blueprint/list", domain=d) or {}
        except HassWebSocketError as e:
            raise ConfigError(f"Could not list {d} blueprints: {e}")
        for path, entry in sorted(result.items()):
            md = (entry or {}).get("metadata") or {}
            blueprints.append({
                "domain": d,
                "path": path,
                "name": md.get("name"),
                "description": md.get("description"),
                "source_url": md.get("source_url"),
                "inputs": list((md.get("input") or {}).keys()),
                "error": (entry or {}).get("error"),
            })
    return {"count": len(blueprints), "blueprints": blueprints}


async def get_blueprint(domain: str, path: str) -> Dict[str, Any]:
    _check_blueprint_domain(domain)
    path = _norm_blueprint_path(path)
    try:
        result = await call_ws("blueprint/list", domain=domain) or {}
    except HassWebSocketError as e:
        raise ConfigError(f"Could not list {domain} blueprints: {e}")
    if path not in result:
        raise ConfigError(f"No {domain} blueprint at {path}.")
    entry = result[path] or {}
    md = entry.get("metadata") or {}
    note = (
        "Home Assistant exposes blueprint metadata and inputs, not the raw "
        "YAML of a local file."
    )
    if md.get("source_url"):
        note += (" This blueprint has a source_url, so import_blueprint with "
                 "dry_run=true returns the current upstream YAML.")
    return {"domain": domain, "path": path, "metadata": md,
            "error": entry.get("error"), "note": note}


async def import_blueprint(url: str, dry_run: bool = False) -> Dict[str, Any]:
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        raise ConfigError("`url` must be an http(s) URL to a blueprint.")
    try:
        preview = await call_ws("blueprint/import", url=url)
    except HassWebSocketError as e:
        raise ConfigError(f"Could not import blueprint: {e}")

    md = ((preview or {}).get("blueprint") or {}).get("metadata") or {}
    domain = md.get("domain")
    suggested = (preview or {}).get("suggested_filename") or ""
    errors = (preview or {}).get("validation_errors")
    summary = {
        "name": md.get("name"),
        "domain": domain,
        "suggested_path": suggested if suggested.endswith(".yaml") else f"{suggested}.yaml",
        "inputs": list((md.get("input") or {}).keys()),
        "validation_errors": errors,
        "raw_yaml": (preview or {}).get("raw_data"),
    }
    if dry_run:
        return {"dry_run": True, **summary}
    if errors:
        raise ConfigError(f"Blueprint failed validation, not saved: {errors}")
    if domain not in BLUEPRINT_DOMAINS or not suggested:
        raise ConfigError("Imported blueprint is missing a domain or filename.")

    path = _norm_blueprint_path(suggested)
    try:
        await call_ws("blueprint/save", domain=domain, path=path,
                      yaml=summary["raw_yaml"], source_url=url, allow_override=False)
    except HassWebSocketError as e:
        raise ConfigError(f"Could not save blueprint: {e}")
    summary.pop("raw_yaml")
    return {"saved": True, "path": path, **summary}


async def save_blueprint(
    domain: str, path: str, yaml_content: str,
    source_url: Optional[str] = None, allow_override: bool = False,
) -> Dict[str, Any]:
    _check_blueprint_domain(domain)
    path = _norm_blueprint_path(path)
    if not isinstance(yaml_content, str) or "blueprint:" not in yaml_content:
        raise ConfigError("`yaml_content` must be blueprint YAML with a `blueprint:` section.")
    payload: Dict[str, Any] = {"domain": domain, "path": path, "yaml": yaml_content,
                               "allow_override": bool(allow_override)}
    if source_url:
        payload["source_url"] = source_url
    try:
        result = await call_ws("blueprint/save", **payload)
    except HassWebSocketError as e:
        raise ConfigError(f"Home Assistant rejected the blueprint: {e}")
    return {"saved": True, "domain": domain, "path": path, "result": result,
            "warning": ("Overwritten blueprints cannot be backed up; re-import from "
                        "source_url to roll back." if allow_override else None)}


async def delete_blueprint(domain: str, path: str, confirm: bool = False) -> Dict[str, Any]:
    _check_blueprint_domain(domain)
    path = _norm_blueprint_path(path)
    if not confirm:
        raise ConfigError(
            "Blueprint deletion cannot be backed up. Ask the user, then call again "
            "with confirm=true. (Home Assistant also refuses if automations use it.)"
        )
    try:
        await call_ws("blueprint/delete", domain=domain, path=path)
    except HassWebSocketError as e:
        raise ConfigError(f"Home Assistant refused to delete the blueprint: {e}")
    return {"deleted": True, "domain": domain, "path": path}


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------

async def restore_backup(backup_id: str) -> Dict[str, Any]:
    """Restore a script, scene or helper from a backup file.

    The current version is backed up first, so a restore is itself undoable.
    """
    env = _read_backup(backup_id)
    kind, ident, domain, data = env.get("kind"), env.get("id"), env.get("domain"), env.get("data")

    if kind in _KINDS:
        _KINDS[kind].validate(data)
        current = await _fetch(kind, ident)
        pre = _write_backup(kind, ident, current) if current is not None else None
        await _save(kind, ident, data)
        return {"restored": True, "kind": kind, "id": ident,
                "from_backup": backup_id, "pre_restore_backup_id": pre, "config": data}

    if kind == "helper":
        _check_helper_domain(domain)
        fields = {k: v for k, v in (data or {}).items() if k not in _RESERVED_HELPER_KEYS}
        existing = next((i for i in await _helper_items(domain) if i.get("id") == ident), None)
        pre = _write_backup("helper", ident, existing, domain=domain) if existing else None
        try:
            if existing:
                result = await call_ws(f"{domain}/update", **{f"{domain}_id": ident}, **fields)
            else:
                result = await call_ws(f"{domain}/create", **fields)
        except HassWebSocketError as e:
            raise ConfigError(f"Home Assistant rejected the restore: {e}")
        new_id = (result or {}).get("id", ident)
        out = {"restored": True, "kind": "helper", "domain": domain, "id": new_id,
               "from_backup": backup_id, "pre_restore_backup_id": pre, "config": result}
        if new_id != ident:
            out["warning"] = (f"The helper was recreated with id {new_id} (original {ident}); "
                              "its entity_id and history may differ from before.")
        return out

    raise ConfigError("Backup has an unknown kind.")
