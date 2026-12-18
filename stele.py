#!/usr/bin/env python3
"""Stele: Ichna's sink plugin host.

A sink receives a bounded, already-redacted selection from the core and writes
it to an operator-named destination. The shipped jsonl sink replaces one JSONL
file atomically with mode 0600.

A sink does not open the archive, delete records or choose a redaction profile.
Version 1 grants fs.write_jsonl under a declared home-relative root."""
import importlib
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
import ichna_config
import redact
import schema_validate as sv

REQUIRED = ("contract", "version", "id", "kind", "mode", "redaction_profile",
            "description", "capabilities")
PLUGIN_CONTRACT = "ichna.stele.plugin"
PLUGIN_VERSION = 1
SCHEMA_PATH = Path(__file__).resolve().parent / "schema/stele-plugin-v1.schema.json"
PLUGIN_MODULES = ("plugins.stele.jsonl",)
MAX_RECORDS = 5000
MAX_BYTES = 8 * 1024 * 1024

_REGISTRY = None
_SCHEMA = None


class SteleError(Exception):
    """A fixed, non-sensitive sink-host failure."""


def _expand(raw, home):
    text = str(raw)
    if text == "~":
        return Path(home)
    if text.startswith("~/"):
        return Path(home) / text[2:]
    return Path(text)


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
    for capability in manifest["capabilities"]:
        relative = capability["path"][2:]
        if relative and (".." in Path(relative).parts or Path(relative).is_absolute()):
            raise AssertionError(f"{module.__name__}: capability path escapes home")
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
            raise AssertionError("duplicate Stele plugin id")
        _REGISTRY = tuple(plugins)
    return _REGISTRY


def get(plugin_id):
    for plugin in registry():
        if plugin.MANIFEST["id"] == plugin_id:
            return plugin
    raise SteleError(f"unknown sink plugin: {plugin_id}")


def enabled(plugin_id, path=None, environ=None, home=None):
    settings = ichna_config.stele_settings(path, environ, home)
    if plugin_id in settings:
        return bool(settings[plugin_id])
    return True


def describe(home=None, path=None, environ=None):
    home = Path(home or Path.home())
    report = []
    for plugin in registry():
        manifest = plugin.MANIFEST
        report.append({
            "id": manifest["id"],
            "host": "stele",
            "kind": manifest["kind"],
            "mode": manifest["mode"],
            "redaction_profile": manifest["redaction_profile"],
            "enabled": enabled(manifest["id"], path, environ, home),
            "description": manifest["description"],
            "capabilities": [dict(capability) for capability in manifest["capabilities"]],
        })
    return sorted(report, key=lambda item: item["id"])


def inspect(plugin_id, home=None, path=None, environ=None):
    for item in describe(home, path, environ):
        if item["id"] == plugin_id:
            return item
    raise SteleError(f"unknown sink plugin: {plugin_id}")


class HostContext:
    """Host-side write capability handed to one sink invocation."""

    def __init__(self, home, manifest):
        self.home = Path(home)
        self.manifest = manifest

    def guard_write(self, destination):
        target = Path(destination).expanduser().resolve()
        for capability in self.manifest["capabilities"]:
            root = _expand(capability["path"], self.home).resolve()
            if target == root or root in target.parents:
                return target
        raise SteleError("Sink requested an undeclared destination; refused")

    def write_lines(self, target, lines):
        data = "".join(lines).encode("utf-8")
        if len(data) > MAX_BYTES:
            raise SteleError("Sink output exceeds the byte bound")
        parent = target.parent
        if not parent.exists():
            parent.mkdir(parents=True, mode=0o700)
        import os
        import tempfile
        fd, temp = tempfile.mkstemp(prefix="." + target.name + ".", dir=parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, target)
            directory = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
        return {"records": len(lines), "bytes": len(data)}


def export_records(records, destination, sink_id="jsonl", home=None, path=None,
                   environ=None):
    """Redact, validate and hand records to one sink.

    The core prepares the bounded selection. This function still applies the
    manifest's declared profile so a caller cannot bypass redaction by passing
    raw records directly to the sink.
    """
    if not isinstance(records, list) or len(records) > MAX_RECORDS:
        raise SteleError("Sink input is not a bounded record list")
    plugin = get(sink_id)
    if not enabled(sink_id, path, environ, home or Path.home()):
        raise SteleError(f"sink plugin {sink_id} is disabled")
    manifest = plugin.MANIFEST
    cleaned = []
    for record in records:
        if not isinstance(record, dict):
            raise SteleError("Sink input contains a non-record value")
        cleaned.append(redact.apply_record(record, manifest["redaction_profile"]))
    ctx = HostContext(home or Path.home(), manifest)
    result = plugin.export(ctx, cleaned, destination)
    if not isinstance(result, dict) or set(result) != {"records", "bytes"}:
        raise SteleError("Sink returned an invalid result")
    return result
