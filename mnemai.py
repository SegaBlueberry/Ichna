#!/usr/bin/env python3
"""Mnemai: Ichna's source plugin host.

Each source plugin declares a manifest and implements one mode:

ingest
    Read a local client store during refresh and emit canonical records. Used by
    the chat sources (OpenCode, Claude Code).
live
    Answer bounded on-demand reads during recall without copying the store. Used
    by command sources (Atuin).

The host owns path capabilities, record validation and redaction profile
selection. A plugin does not redact, write the archive directly or open paths it
did not declare. The manifest schema is shared with the Go/Wazero runner."""
import importlib
import json
from pathlib import Path
import socket
import sys

sys.dont_write_bytecode = True
import ichna_config
import schema_validate as sv

REQUIRED = ("contract", "version", "id", "kind", "mode", "redaction_profile",
            "description", "capabilities")
KINDS = ("chat", "command")
MODES = ("ingest", "live")
PROFILES = ("prose", "shell")
CAPABILITY_KINDS = ("sqlite.read", "fs.read_jsonl")
PLUGIN_CONTRACT = "ichna.mnemai.plugin"
PLUGIN_VERSION = 1
SCHEMA_PATH = Path(__file__).resolve().parent / "schema/mnemai-plugin-v1.schema.json"
# Discovery is explicit and ordered: a plugin is code the user runs, so the set
# is shipped and reviewed rather than scanned from a writable directory.
PLUGIN_MODULES = (
    "plugins.mnemai.opencode",
    "plugins.mnemai.claude",
    "plugins.mnemai.atuin",
)

_REGISTRY = None
_SCHEMA = None


class PluginError(Exception):
    """A fixed, non-sensitive plugin host failure."""


def _manifest_schema():
    global _SCHEMA
    if _SCHEMA is None:
        _SCHEMA = sv.load_schema(SCHEMA_PATH)
    return _SCHEMA


def _expand(raw, home):
    text = str(raw)
    if text == "~":
        return Path(home)
    if text.startswith("~/"):
        return Path(home) / text[2:]
    return Path(text)


def _validate(module):
    manifest = getattr(module, "MANIFEST", None)
    if not isinstance(manifest, dict):
        raise AssertionError(f"{module.__name__}: missing MANIFEST")
    missing = [key for key in REQUIRED if key not in manifest]
    if missing:
        raise AssertionError(f"{module.__name__}: manifest missing {missing}")
    # The published schema is the contract; the checks below only add the few
    # rules JSON Schema cannot state cleanly (mode/kind pairing, path traversal).
    try:
        sv.validate(json.loads(json.dumps(manifest)), _manifest_schema(), _manifest_schema())
    except sv.Invalid as exc:
        raise AssertionError(f"{module.__name__}: invalid manifest: {exc}") from exc
    if manifest["kind"] not in KINDS:
        raise AssertionError(f"{module.__name__}: invalid kind")
    if manifest["mode"] not in MODES:
        raise AssertionError(f"{module.__name__}: invalid mode")
    if manifest["redaction_profile"] not in PROFILES:
        raise AssertionError(f"{module.__name__}: invalid redaction_profile")
    if manifest.get("client") and manifest["kind"] != "chat":
        raise AssertionError(f"{module.__name__}: only chat plugins declare a client")
    capabilities = manifest["capabilities"]
    for capability in capabilities:
        if capability["kind"] not in CAPABILITY_KINDS:
            raise AssertionError(f"{module.__name__}: unsupported capability kind")
        path = capability["path"]
        relative = path[2:] if isinstance(path, str) else ""
        if not relative or ".." in Path(relative).parts or Path(relative).is_absolute():
            raise AssertionError(f"{module.__name__}: capability path escapes home")
    return manifest


def registry():
    """Load, validate and cache the shipped source plugins."""
    global _REGISTRY
    if _REGISTRY is None:
        plugins = []
        for name in PLUGIN_MODULES:
            module = importlib.import_module(name)
            _validate(module)
            plugins.append(module)
        ids = [plugin.MANIFEST["id"] for plugin in plugins]
        if len(set(ids)) != len(ids):
            raise AssertionError("duplicate Mnemai plugin id")
        _REGISTRY = tuple(plugins)
    return _REGISTRY


def get(plugin_id):
    for plugin in registry():
        if plugin.MANIFEST["id"] == plugin_id:
            return plugin
    raise PluginError(f"unknown source plugin: {plugin_id}")


def profile_for(plugin_id):
    """The core redaction profile a plugin's records require."""
    return get(plugin_id).MANIFEST["redaction_profile"]


def enabled(plugin_id, path=None, environ=None, home=None):
    """Whether a plugin is enabled. Absent configuration means enabled."""
    settings = ichna_config.mnemai_settings(path, environ, home)
    if plugin_id in settings:
        return bool(settings[plugin_id])
    return True


def available(plugin_id, home=None):
    plugin = get(plugin_id)
    home = Path(home or Path.home())
    try:
        return bool(plugin.available(home))
    except Exception:
        return False


def client_names():
    """Wire ``client`` values contributed by registered chat plugins."""
    names = set()
    for plugin in registry():
        manifest = plugin.MANIFEST
        if manifest["kind"] != "chat":
            continue
        if isinstance(manifest.get("client"), str):
            names.add(manifest["client"])
        for alias in manifest.get("client_aliases", ()):
            if isinstance(alias, str):
                names.add(alias)
    return frozenset(names)


def live_sources(path=None, environ=None, home=None):
    """Enabled live plugin ids, in registry order."""
    return tuple(plugin.MANIFEST["id"] for plugin in registry()
                 if plugin.MANIFEST["mode"] == "live"
                 and enabled(plugin.MANIFEST["id"], path, environ, home))


class HostContext:
    """Host-side capabilities handed to one plugin invocation.

    The context is the only way a plugin touches the archive or a source store.
    ``guard`` enforces the manifest's declared read capabilities, so a plugin
    cannot widen its own reach at runtime.
    """

    def __init__(self, conn, home, host, manifest):
        self.conn = conn
        self.home = Path(home)
        self.host = host
        self.manifest = manifest

    def _query(self):
        import query
        return query

    @property
    def IchnaError(self):
        return self._query().IchnaError

    def guard(self, kind, path):
        """Return a resolved path, or refuse one the manifest did not declare."""
        target = Path(path).expanduser().resolve()
        for capability in self.manifest["capabilities"]:
            if capability["kind"] != kind:
                continue
            root = _expand(capability["path"], self.home).resolve()
            if target == root or root in target.parents:
                return target
        raise self._query().IchnaError("Plugin requested an undeclared path; refused")

    def read_sqlite(self, path):
        target = self.guard("sqlite.read", path)
        return self._query().source_snapshot(target)

    def emit(self, record):
        return self._query().put_record(self.conn, record)

    def redact(self, record):
        """Apply the manifest's declared profile to one record.

        The host, not the plugin, owns this step, so a plugin cannot choose a
        weaker profile or skip redaction for content that will be exported,
        ranked or sent to a peer.
        """
        import redact
        return redact.apply_record(record, self.manifest["redaction_profile"])

    def text_content(self, content):
        return self._query().text_content(content)

    def timestamp(self, value):
        return self._query().timestamp(value)

    def stable_id(self, *parts):
        return self._query().stable_id(*parts)

    def origin(self, path):
        return str(Path(path).resolve())


def ingest(conn, home=None, host=None):
    """Run every enabled ingest plugin and return the number of changed rows."""
    home = Path(home or Path.home())
    host = socket.gethostname() if host is None else host
    total = 0
    for plugin in registry():
        manifest = plugin.MANIFEST
        if manifest["mode"] != "ingest" or not enabled(manifest["id"], home=home):
            continue
        total += plugin.ingest(HostContext(conn, home, host, manifest), home)
    return total


def ingest_one(plugin_id, conn, home=None, host=None, path=None):
    """Run one ingest plugin directly. Used by the compatibility entry points."""
    plugin = get(plugin_id)
    manifest = plugin.MANIFEST
    if manifest["mode"] != "ingest":
        raise PluginError(f"source plugin {plugin_id} is not an ingest plugin")
    home = Path(home or Path.home())
    host = socket.gethostname() if host is None else host
    return plugin.ingest(HostContext(conn, home, host, manifest), home, path=path)


def live_search(plugin_id, text, queried_pc, **options):
    plugin = get(plugin_id)
    if plugin.MANIFEST["mode"] != "live":
        raise PluginError(f"source plugin {plugin_id} is not a live plugin")
    return plugin.search(text, queried_pc=queried_pc, **options)


def live_recent(plugin_id, queried_pc, **options):
    plugin = get(plugin_id)
    if plugin.MANIFEST["mode"] != "live":
        raise PluginError(f"source plugin {plugin_id} is not a live plugin")
    return plugin.recent(queried_pc=queried_pc, **options)


def describe(home=None, path=None, environ=None):
    """Return the plugin inventory as sorted, JSON-ready mappings."""
    home = Path(home or Path.home())
    report = []
    for plugin in registry():
        manifest = plugin.MANIFEST
        try:
            present = bool(plugin.available(home))
        except Exception:
            present = False
        report.append({
            "id": manifest["id"],
            "host": "mnemai",
            "kind": manifest["kind"],
            "mode": manifest["mode"],
            "redaction_profile": manifest["redaction_profile"],
            "enabled": enabled(manifest["id"], path, environ, home),
            "available": present,
            "description": manifest["description"],
            "capabilities": [dict(capability) for capability in manifest["capabilities"]],
            "client": manifest.get("client"),
        })
    return sorted(report, key=lambda item: (item["kind"], item["id"]))


def inspect(plugin_id, home=None, path=None, environ=None):
    for item in describe(home, path, environ):
        if item["id"] == plugin_id:
            return item
    raise PluginError(f"unknown source plugin: {plugin_id}")
