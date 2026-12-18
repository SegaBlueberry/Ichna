#!/usr/bin/env python3
"""Read-only validation for Ichna configuration.

CLI: config_check.py [--path FILE] [--json]

Resolves the configuration file, parses TOML, validates it against the published
schema, applies built-in defaults and reports effective values and warnings. It
does not open the archive, contact a peer, write files or read credential values;
only whether the named environment variable is present is reported. Exit status
is 0 for a valid configuration (warnings allowed) and 2 for an invalid one.

Precedence is --path, ICHNA_CONFIG, $XDG_CONFIG_HOME/ichna/ichna.toml, then
~/.config/ichna/ichna.toml. Individual setting overrides are not supported."""
import argparse
import copy
import json
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
import ichna_config as ec
import schema_validate as sv


CONFIG_CONTRACT = ec.CONFIG_CONTRACT
CONFIG_VERSION = ec.CONFIG_VERSION
REPORT_VERSION = 1
SCHEMA_PATH = ec.SCHEMA_PATH
# Backward-compatible names for callers and tests that import them from here.
DEFAULTS = ec.DEFAULTS
SECTIONS = ec.SECTIONS
ConfigError = ec.ConfigError
config_path = ec.config_path
load = ec.load
endpoint_scope = ec.endpoint_scope


def _issue(code, text):
    return {"code": code, "text": text}


def check(config, *, environ=None, archive_exists=None, local_host=None):
    """Validate a parsed configuration; return the report mapping."""
    environ = os.environ if environ is None else environ
    errors, warnings = [], []
    effective, sources = ec.merge_defaults(config)
    for key, origin in ec.default_sources().items():
        sources.setdefault(key, origin)
    if config.get("peers"):
        sources["peers"] = "file"

    try:
        schema = sv.load_schema(SCHEMA_PATH)
        sv.validate(config, schema, schema)
    except sv.Invalid as error:
        errors.append(_issue("invalid_schema", str(error)))
    except AssertionError as error:  # a broken schema is not the user's fault
        errors.append(_issue("schema_unavailable", f"contract check unavailable: {error}"))

    peers = effective.get("peers") or []
    names, addresses = set(), set()
    for peer in peers:
        if not isinstance(peer, dict):
            continue
        name = peer.get("name")
        if name in names:
            errors.append(_issue("duplicate_peer", f"peer name {name!r} is listed twice"))
        names.add(name)
        route = (str(peer.get("user") or environ.get("USER") or "").lower(),
                 str(peer.get("address") or "").lower())
        if route in addresses:
            errors.append(_issue("duplicate_address",
                                 f"peer address for {name!r} is already configured"))
        addresses.add(route)
        if local_host and name == local_host:
            warnings.append(_issue("peer_is_local",
                                   f"peer {name!r} matches this machine's hostname"))

    recall = effective["recall"]
    if recall["mode"] == "ranked" and effective["inference"]["provider"] == "none":
        errors.append(_issue("ranked_without_provider",
                             "recall.mode is ranked but inference.provider is none"))
    if recall["local_only"] and peers:
        warnings.append(_issue("unused_peers",
                               "recall.local_only is true, so configured peers are never searched"))

    inference = effective["inference"]
    if inference["provider"] == "openai-compatible":
        scope = endpoint_scope(inference.get("endpoint") or "")
        if scope == "invalid":
            errors.append(_issue("invalid_endpoint", "inference.endpoint is not a usable URL"))
        elif scope in ("public", "named") and not inference["allow_remote"]:
            errors.append(_issue(
                "remote_endpoint_requires_opt_in",
                "inference.endpoint is not provably local; set allow_remote = true "
                "to accept that redacted private text leaves this machine"))
        if scope != "loopback" and str(inference.get("endpoint") or "").startswith("http://"):
            warnings.append(_issue(
                "plaintext_endpoint",
                "inference.endpoint uses http; traffic is visible to other observers"))
        variable = inference.get("api_key_env")
        if variable and not environ.get(variable):
            warnings.append(_issue(
                "missing_credential",
                f"{variable} is not set; ranked search fails until it is"))
    elif (inference.get("endpoint") or inference.get("model")) and \
            inference["provider"] == "none":
        warnings.append(_issue("inference_disabled",
                               "inference settings are present but provider is none"))

    if archive_exists is False:
        warnings.append(_issue("archive_missing",
                               "archive does not exist yet; search fails until it is created"))

    return {
        "contract": CONFIG_CONTRACT,
        "version": CONFIG_VERSION,
        "report_version": REPORT_VERSION,
        "valid": not errors,
        "effective": effective,
        "sources": sources,
        "warnings": warnings,
        "errors": errors,
        "archive_exists": archive_exists,
        "api_key_present": bool(inference.get("api_key_env") and
                                environ.get(inference["api_key_env"])),
    }


def _flatten(value, prefix=""):
    for key, item in value.items():
        label = f"{prefix}{key}"
        if isinstance(item, dict):
            yield from _flatten(item, label + ".")
        elif not isinstance(item, list):
            yield label, item


def render(report, *, path, present):
    lines = [f"Config: {path} ({'present' if present else 'not present; using built-in defaults'})",
             f"Contract: {report['contract']} v{report['version']}"]
    lines.append("")
    lines.append("Effective values")
    for label, value in _flatten(report["effective"]):
        if label.startswith("inference.api_key_env"):
            name = value or "(unset)"
            lines.append(f"  {label} = {name} "
                         f"({'set' if report['api_key_present'] else 'not set'})")
            continue
        origin = report["sources"].get(label, "default")
        lines.append(f"  {label} = {value!r} ({origin})")
    peers = report["effective"].get("peers") or []
    lines.append("  peers = " + (", ".join(str(peer.get("name")) for peer in peers)
                                 if peers else "none configured"))
    lines.append("")
    for title, items in (("Warnings", report["warnings"]), ("Errors", report["errors"])):
        if items:
            lines.append(title)
            lines.extend(f"  - {item['text']} [{item['code']}]" for item in items)
            lines.append("")
    lines.append("Valid configuration." if report["valid"] else "Invalid configuration.")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="config_check.py",
        description="Validate Ichna configuration without opening the archive "
                    "or contacting a peer.")
    parser.add_argument("--path", help="configuration file to check")
    parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    args = parser.parse_args(argv)

    path = config_path(args.path)
    present = path.is_file()
    try:
        config = load(path) if present else {}
    except ConfigError as error:
        report = {"contract": CONFIG_CONTRACT, "version": CONFIG_VERSION,
                  "report_version": REPORT_VERSION, "valid": False,
                  "effective": copy.deepcopy(DEFAULTS), "sources": {},
                  "warnings": [],
                  "errors": [_issue("parse_error", str(error))],
                  "archive_exists": None, "api_key_present": False}
    else:
        if present and not isinstance(config, dict):
            config = {}
        try:
            archive = Path(str((config.get("archive") or {}).get(
                "path", DEFAULTS["archive"]["path"]))).expanduser()
            exists = archive.exists()
        except (OSError, ValueError, TypeError):
            exists = None
        report = check(config, archive_exists=exists,
                       local_host=os.environ.get("HOSTNAME") or None)

    if args.json:
        payload = dict(report, config_path=str(path), config_present=present)
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(render(report, path=path, present=present))
    return 0 if report["valid"] else 2


if __name__ == "__main__":
    sys.exit(main())
