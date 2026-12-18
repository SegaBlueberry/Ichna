#!/usr/bin/env python3
"""Single owner of Ichna configuration: path, parse, defaults and peers.

The configuration file is declarative data, never executable code. This module
owns the resolution order, the built-in defaults and the peer roster so the
runtime helpers (``sync``, ``recall``) and the read-only checker share exactly
one definition. ``config_check.py`` imports these names rather than restating
them.

The effective configuration is cached per file signature. Short-lived CLIs
resolve it once when they load the module. A long-lived process that changes the
file, the environment or the path must call :func:`reset`.
"""
import copy
import ipaddress
import os
from pathlib import Path
import re
import sys
import tomllib
from urllib.parse import urlsplit

sys.dont_write_bytecode = True
import schema_validate as sv


CONFIG_CONTRACT = "ichna.config"
CONFIG_VERSION = 1
SCHEMA_PATH = Path(__file__).resolve().parent / "schema/ichna-config.schema.json"
POSITION = re.compile(r"\(at line (\d+), column (\d+)\)")
MAX_PEERS = 32

DEFAULTS = {
    "archive": {
        "path": "~/.local/share/ichna/archive.sqlite3",
        "mode": "0600",
    },
    "recall": {
        "mode": "quick",
        "max_results": 32,
        "deadline_seconds": 45,
        "local_only": False,
    },
    "peers": [],
    "plugins": {
        # Per-plugin enable flags for the Mnemai source host. Every shipped
        # plugin defaults to enabled and reports availability separately; a
        # plugin id set to false is skipped.
        "mnemai": {
            "opencode": True,
            "claude": True,
            "atuin": True,
        },
        # Stele sinks are opt-in at invocation: the flag enables the host, but
        # every export still names an explicit destination.
        "stele": {
            "jsonl": True,
        },
        # The core owns deletion. "age" delegates the decision to the Cull
        # plugin; "none" keeps the built-in age rule and loads no policy plugin.
        "cull": {
            "policy": "age",
        },
    },
    "remote": {
        "runtime": "~/.local/share/ichna",
    },
    "inference": {
        "provider": "none",
        "endpoint": None,
        "model": None,
        "thinking_models": [],
        "api_key_env": None,
        "allow_remote": False,
        "timeout_seconds": 120,
    },
}
SECTIONS = tuple(DEFAULTS)

_cache = None


class ConfigError(Exception):
    """A fixed, non-sensitive configuration failure."""


def config_path(explicit=None, environ=None, home=None):
    """Resolve the configuration file, highest precedence first."""
    environ = os.environ if environ is None else environ
    if explicit:
        return Path(explicit).expanduser()
    if environ.get("ICHNA_CONFIG"):
        return Path(environ["ICHNA_CONFIG"]).expanduser()
    root = environ.get("XDG_CONFIG_HOME") or str(Path(home or Path.home()) / ".config")
    return Path(root).expanduser() / "ichna/ichna.toml"


def _merge(base, given, prefix=""):
    merged = copy.deepcopy(base)
    sources = {}
    for key, value in given.items():
        if key not in merged:
            # Unknown keys are a schema error. They are never merged, so their
            # values cannot be echoed by the report.
            continue
        label = f"{prefix}{key}"
        current = merged[key]
        if isinstance(current, dict) and isinstance(value, dict):
            nested, sub = _merge(current, value, label + ".")
            merged[key] = nested
            sources.update(sub)
        elif isinstance(current, list) and isinstance(value, list):
            merged[key] = copy.deepcopy(value)
            sources[label] = "file"
        elif not isinstance(value, dict) and \
                (current is None or isinstance(current, type(value))):
            merged[key] = copy.deepcopy(value)
            sources[label] = "file"
    return merged, sources


def _default_sources(value, prefix="", found=None):
    found = {} if found is None else found
    for key, item in value.items():
        label = f"{prefix}{key}"
        if isinstance(item, dict):
            _default_sources(item, label + ".", found)
        elif not isinstance(item, list):
            found.setdefault(label, "default")
    return found


def default_sources():
    return _default_sources(DEFAULTS)


def merge_defaults(config):
    """Return (effective, sources); never validates and never raises on values."""
    return _merge(DEFAULTS, config if isinstance(config, dict) else {})


def load(path):
    """Parse a TOML file; return the mapping. Raises ConfigError on failure."""
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except FileNotFoundError:
        raise ConfigError("configuration file does not exist") from None
    except IsADirectoryError:
        raise ConfigError("configuration path is a directory") from None
    except PermissionError:
        raise ConfigError("configuration file is not readable") from None
    except OSError:
        raise ConfigError("configuration file could not be read") from None
    except UnicodeDecodeError:
        raise ConfigError("configuration file is not valid UTF-8") from None
    except Exception as error:  # tomllib.TOMLDecodeError, without echoing content
        match = POSITION.search(str(error))
        where = f" at line {match.group(1)}, column {match.group(2)}" if match else ""
        raise ConfigError("configuration is not valid TOML" + where) from None


def validate_schema(config):
    """Validate a parsed mapping against the published schema.

    Raises :class:`schema_validate.Invalid` for a rejected document and
    :class:`AssertionError` when the shipped schema itself is unusable.
    """
    schema = sv.load_schema(SCHEMA_PATH)
    sv.validate(config, schema, schema)


def _signature(path):
    try:
        info = path.stat()
        return (str(path), info.st_mtime_ns, info.st_size)
    except OSError:
        return (str(path), None, None)


def effective(path=None, environ=None, home=None):
    """Return the validated effective configuration, cached by file signature.

    Raises :class:`ConfigError` on a parse or schema failure so a runtime helper
    fails closed rather than acting on a partly understood file.
    """
    global _cache
    resolved = config_path(path, environ, home)
    signature = _signature(resolved)
    if _cache is not None and _cache[0] == signature:
        return _cache[1]
    if signature[1] is None:  # absent: built-in defaults are the whole story
        merged, _ = merge_defaults({})
    else:
        raw = load(resolved)
        if not isinstance(raw, dict):
            raise ConfigError("configuration root must be a table")
        try:
            validate_schema(raw)
        except sv.Invalid:
            raise ConfigError("configuration does not match the schema") from None
        except AssertionError:
            raise ConfigError("configuration contract check unavailable") from None
        merged, _ = merge_defaults(raw)
    _cache = (signature, merged)
    return merged


def reset():
    """Forget the cached effective configuration."""
    global _cache
    _cache = None


def roster(path=None, environ=None, home=None):
    """Return the peer inventory as a list of normalized mappings.

    Each entry has ``name``, ``transport``, ``address`` and ``user`` (``None``
    when unset). No peers configured means an empty roster: a fresh install is
    local-only until the user names peers explicitly.
    """
    configured = effective(path, environ, home).get("peers") or []
    return [dict(name=peer.get("name"), transport=peer.get("transport"),
                 address=peer.get("address"), user=peer.get("user"))
            for peer in configured if isinstance(peer, dict)]


def peer_names(path=None, environ=None, home=None):
    return tuple(peer["name"] for peer in roster(path, environ, home) if peer["name"])


def peer_target(peer):
    """Return the ssh destination for a normalized roster entry."""
    if peer.get("user"):
        return f"{peer['user']}@{peer['address']}"
    return peer["address"]


def known_hosts(path=None, environ=None, home=None):
    return frozenset(peer_names(path, environ, home))


def remote_runtime(path=None, environ=None, home=None):
    """The directory on each peer that holds the Ichna runtime entry points."""
    return effective(path, environ, home).get("remote", {}).get("runtime") or \
        DEFAULTS["remote"]["runtime"]


def remote_script(name, path=None, environ=None, home=None):
    """Return a shell-safe remote path to ``name`` under the configured runtime.

    A leading ``~`` or ``$HOME`` is left for the *remote* shell to expand, and
    the result is double-quoted. The schema forbids whitespace and quotes in the
    runtime, so the quoting cannot be escaped by a configured value.
    """
    runtime = remote_runtime(path, environ, home)
    expanded = "$HOME" + runtime[1:] if runtime.startswith("~/") else runtime
    return '"' + expanded.rstrip("/") + "/" + name + '"'


def _expand(raw, home):
    """Expand a leading ``~`` or ``$HOME/`` against an explicit home directory."""
    text = str(raw)
    if text == "~":
        return Path(home)
    if text.startswith("~/"):
        return Path(home) / text[2:]
    if text == "$HOME":
        return Path(home)
    if text.startswith("$HOME/"):
        return Path(home) / text[len("$HOME/"):]
    return Path(text)


def mnemai_settings(path=None, environ=None, home=None):
    """Return per-plugin enable flags from ``[plugins.mnemai]``.

    Built-in defaults are present, so this mapping is complete; an explicit
    file value overrides one id. Availability is reported separately.
    """
    return dict(effective(path, environ, home).get("plugins", {}).get("mnemai", {}) or {})


def stele_settings(path=None, environ=None, home=None):
    """Return sink enable flags from ``[plugins.stele]``."""
    return dict(effective(path, environ, home).get("plugins", {}).get("stele", {}) or {})


def cull_policy(path=None, environ=None, home=None):
    """Return the configured pruning policy id (``age`` or ``none``)."""
    return str(effective(path, environ, home).get("plugins", {}).get("cull", {}).get("policy", "age"))


def archive_path(path=None, environ=None, home=None):
    """Return the configured private archive path, expanded.

    Absent configuration falls back to :data:`DEFAULTS`, so an unconfigured
    install still has one deterministic archive location.
    """
    home = Path.home() if home is None else Path(home)
    raw = effective(path, environ, home)["archive"]["path"]
    return _expand(raw, home)


def deadline_seconds(path=None, environ=None, home=None):
    return effective(path, environ, home)["recall"]["deadline_seconds"]


def recall_mode(path=None, environ=None, home=None):
    return effective(path, environ, home)["recall"]["mode"]


def recall_local_only(path=None, environ=None, home=None):
    return effective(path, environ, home)["recall"]["local_only"]


def endpoint_scope(endpoint):
    """Classify an inference endpoint without any name resolution.

    'loopback' and 'private' are provably local literals. Anything else, including
    every hostname except localhost, is treated as remote because this check must
    not perform DNS lookups.
    """
    try:
        host = urlsplit(endpoint).hostname
    except (TypeError, ValueError):
        return "invalid"
    if not host:
        return "invalid"
    if host == "localhost":
        return "loopback"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "named"
    if address.is_loopback:
        return "loopback"
    if address.is_private or address.is_link_local:
        return "private"
    return "public"


def inference(path=None, environ=None, home=None):
    """Return the normalized inference settings, or ``None`` when disabled.

    ``provider = "none"`` (the default) yields ``None``: quick search needs no
    endpoint, key or network. An ``openai-compatible`` provider yields the
    endpoint, the ordered model chain (first is primary), the credential
    variable *name*, the thinking-model set and the timeout.
    """
    config = effective(path, environ, home)["inference"]
    if config.get("provider") != "openai-compatible":
        return None
    models = config.get("model")
    if isinstance(models, str):
        models = [models]
    thinking = config.get("thinking_models") or []
    return {
        "provider": "openai-compatible",
        "endpoint": config.get("endpoint"),
        "models": list(models or []),
        "api_key_env": config.get("api_key_env"),
        "allow_remote": bool(config.get("allow_remote")),
        "timeout_seconds": config.get("timeout_seconds"),
        "thinking_models": list(thinking),
    }


def inference_models(path=None, environ=None, home=None):
    """Return the configured model chain as a tuple, empty when inference is off."""
    settings = inference(path, environ, home)
    return tuple(settings["models"]) if settings else ()

