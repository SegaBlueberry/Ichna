#!/usr/bin/env python3
"""Cull: Ichna's pruning-policy plugin host.

The core owns pruning. A Cull policy returns one keep or drop decision per
metadata-only record, with a short reason and optional re-offer date. The core
validates and applies finalized decisions.

Policies receive no record text, open no store and have no host capabilities.
Missing, malformed or failed decisions keep the record, because drop is the
destructive outcome."""
import importlib
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
import ichna_config
import schema_validate as sv

REQUIRED = ("contract", "version", "id", "kind", "mode", "redaction_profile",
            "description", "capabilities")
PLUGIN_CONTRACT = "ichna.cull.plugin"
PLUGIN_VERSION = 1
SCHEMA_PATH = Path(__file__).resolve().parent / "schema/cull-plugin-v1.schema.json"
PLUGIN_MODULES = ("plugins.cull.age",)
FIELDS = ("id", "time", "source", "kind", "host", "session_id")
DECISIONS = ("keep", "drop")

_REGISTRY = None
_SCHEMA = None


class CullError(Exception):
    """A fixed, non-sensitive policy-host failure."""


def _manifest_schema():
    global _SCHEMA
    if _SCHEMA is None:
        _SCHEMA = sv.load_schema(SCHEMA_PATH)
    return _SCHEMA


def _validate(module):
    manifest = getattr(module, "MANIFEST", None)
    if not isinstance(manifest, dict):
        raise AssertionError(f"{module.__name__}: missing MANIFEST")
    missing = [key for key in REQUIRED if key not in manifest]
    if missing:
        raise AssertionError(f"{module.__name__}: manifest missing {missing}")
    try:
        sv.validate(json.loads(json.dumps(manifest)), _manifest_schema(), _manifest_schema())
    except sv.Invalid as exc:
        raise AssertionError(f"{module.__name__}: invalid manifest: {exc}") from exc
    if manifest["capabilities"]:
        raise AssertionError(f"{module.__name__}: a policy must not declare capabilities")
    return manifest


def registry():
    global _REGISTRY
    if _REGISTRY is None:
        plugins = []
        for name in PLUGIN_MODULES:
            module = importlib.import_module(name)
            _validate(module)
            plugins.append(module)
        ids = [plugin.MANIFEST["id"] for plugin in plugins]
        if len(set(ids)) != len(ids):
            raise AssertionError("duplicate Cull plugin id")
        _REGISTRY = tuple(plugins)
    return _REGISTRY


def get(plugin_id):
    for plugin in registry():
        if plugin.MANIFEST["id"] == plugin_id:
            return plugin
    raise CullError(f"unknown policy plugin: {plugin_id}")


def enabled(plugin_id, path=None, environ=None, home=None):
    """Whether this policy is the one configured for core pruning."""
    return ichna_config.cull_policy(path, environ, home) == plugin_id


def describe(home=None, path=None, environ=None):
    report = []
    for plugin in registry():
        manifest = plugin.MANIFEST
        report.append({
            "id": manifest["id"],
            "host": "cull",
            "kind": manifest["kind"],
            "mode": manifest["mode"],
            "redaction_profile": manifest["redaction_profile"],
            "enabled": enabled(manifest["id"], path, environ, home),
            "description": manifest["description"],
            "capabilities": [],
        })
    return sorted(report, key=lambda item: item["id"])


def inspect(plugin_id, home=None, path=None, environ=None):
    for item in describe(home, path, environ):
        if item["id"] == plugin_id:
            return item
    raise CullError(f"unknown policy plugin: {plugin_id}")


def _metadata(records):
    cleaned = []
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            raise CullError("Policy input must be metadata records with ids")
        cleaned.append({key: record.get(key) for key in FIELDS})
    return cleaned


def _keep(record_id, reason):
    return {"id": record_id, "decision": "keep", "reason": reason, "expires_at": None}


def decide(policy_id, records, options=None):
    """Return ``{"decisions": [...], "error": ...}`` for metadata-only records.

    A policy failure keeps every record. The error is a fixed code, never an
    echoed exception message that could carry private input.
    """
    options = dict(options or {})
    meta = _metadata(records)
    plugin = get(policy_id)
    try:
        raw = plugin.evaluate([dict(record) for record in meta], **options)
    except Exception:
        return {"decisions": [_keep(record["id"], "policy-error") for record in meta],
                "error": "policy-error"}
    if not isinstance(raw, list):
        return {"decisions": [_keep(record["id"], "invalid-decision") for record in meta],
                "error": "invalid-decision"}
    by_id = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        record_id = item.get("id")
        decision = item.get("decision")
        if record_id not in {record["id"] for record in meta} or decision not in DECISIONS:
            continue
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason or len(reason) > 200:
            continue
        expires_at = item.get("expires_at")
        if expires_at is not None and not isinstance(expires_at, str):
            continue
        by_id[record_id] = {"id": record_id, "decision": decision,
                            "reason": reason, "expires_at": expires_at}
    decisions = [by_id.get(record["id"], _keep(record["id"], "no-decision"))
                 for record in meta]
    return {"decisions": decisions, "error": None}


def drop_ids(policy_id, records, options=None):
    """Return only well-formed drop ids; everything else is kept."""
    result = decide(policy_id, records, options)
    return [item["id"] for item in result["decisions"] if item["decision"] == "drop"]
