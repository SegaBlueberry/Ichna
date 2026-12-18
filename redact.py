#!/usr/bin/env python3
"""Redaction engine for Ichna plugins, surfaces and exports.

A Mnemai source plugin declares a redaction profile and the host applies it
before data reaches an archive wire message, model, export or peer.

Profiles:
prose
    Masks private-key blocks, token prefixes, bearer credentials, URL userinfo
    and credential assignments; scrubs credential-named mapping keys recursively.
shell
    Tokenizes one shell command; withholds ambiguous syntax (substitutions,
    heredocs, control characters, operators, nested shells) and masks assignment
    values, credential flags and URL userinfo.
metadata
    Keeps cwd path structure while removing home usernames, assignment components
    and recognizable secrets. Host must be a DNS name or IP literal.

Profiles are deterministic and fail closed: ambiguous input becomes
``[withheld]``. Redaction is best-effort and not a secrecy guarantee."""
import re
import sys

sys.dont_write_bytecode = True

import atuin_redact as _shell

# Version of the complete profile set. Recall reports carry this so a change in
# the rules is visible rather than inferred. Schema 3 caps it at 16 characters.
PROFILE_VERSION = "2"
PROFILES = ("prose", "shell", "metadata")

WITHHELD = _shell.WITHHELD
REDACTED = _shell.REDACTED
MAX_METADATA = _shell.MAX_METADATA

# ---------------------------------------------------------------------------
# prose profile
# ---------------------------------------------------------------------------
# Export sanitization applies to ALL string values, including provenance and
# metadata. Unknown secrets and natural-language private information cannot be
# guaranteed safe.
TOKEN = re.compile(r"(?<![\w-])(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,})(?![\w-])")
BEARER = re.compile(r"\b(Bearer\s+)([^\s\"'<>`,;]+)", re.I)
USERINFO = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^\s/@]+(?::[^\s/@]*)?@", re.I)
ASSIGNMENT = re.compile(
    r'''(?P<key>["']?\b[\w.-]*(?:api[_-]?key|access[_-]?key|secret|token|password|passwd|credential)[\w.-]*["']?\s*[:=]\s*)(?P<value>"[^"\n]*"|'[^'\n]*'|[^\s,;\n}\]]+)''', re.I)
PEM = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|\Z)", re.S)
OTHER_TOKEN = re.compile(r"(?<![\w-])(?:AKIA[A-Z0-9]{16}|ASIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,}|xox[baprs]-[A-Za-z0-9-]{10,}|mfa\.[A-Za-z0-9_-]{20,}|[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{25,})(?![\w-])")
CREDENTIAL_KEY = re.compile(r"(?:api[_-]?key|access[_-]?key|secret|token|password|passwd|credential|private[_-]?key)", re.I)


def placeholder(value):
    value = value.strip().strip("\"'")
    lower = value.lower()
    return (not value or value.startswith(("$", "${", "{env:", "${{", "<")) or
            lower in {"redacted", "[redacted]", "***", "xxx", "none", "null", "changeme", "placeholder",
                      "your_api_key", "your-api-key", "your_token", "your-token"} or
            lower.startswith(("your_", "your-", "example", "dummy", "replace_me", "replace-me")))


def sanitize(text):
    text = PEM.sub("[REDACTED PRIVATE KEY]", text)
    text = OTHER_TOKEN.sub("[REDACTED]", text)
    text = TOKEN.sub("[REDACTED]", text)
    text = USERINFO.sub(r"\1[REDACTED]@", text)
    text = BEARER.sub(lambda m: m[1] + (m[2] if placeholder(m[2]) else "[REDACTED]"), text)

    def assignment(m):
        value = m["value"]
        if placeholder(value):
            return m[0]
        quote = value[0] if value.startswith(('"', "'")) else ""
        return m["key"] + quote + "[REDACTED]" + quote
    return ASSIGNMENT.sub(assignment, text)


def sanitized(value):
    if isinstance(value, str):
        return sanitize(value)
    if isinstance(value, list):
        return [sanitized(v) for v in value]
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if CREDENTIAL_KEY.search(str(k)) and v not in (None, "") and
                    not (isinstance(v, str) and placeholder(v)) else sanitized(v))
                for k, v in value.items()}
    return value


# ---------------------------------------------------------------------------
# shell and metadata profiles (audited implementation lives in atuin_redact)
# ---------------------------------------------------------------------------
def redact_command(text):
    """Redact one shell command; ambiguous syntax becomes ``[withheld]``."""
    return _shell.redact_command(text)


def redact_metadata(cwd, host):
    """Redact cwd/host provenance; invalid fields become ``[withheld]``."""
    return _shell.redact_metadata(cwd, host)


# ---------------------------------------------------------------------------
# profile dispatch
# ---------------------------------------------------------------------------
def apply(value, profile="prose"):
    """Apply one named profile to a scalar value."""
    if profile == "prose":
        return sanitize(value) if isinstance(value, str) else sanitized(value)
    if profile == "shell":
        return redact_command(value) if isinstance(value, str) else WITHHELD
    if profile == "metadata":
        return redact_metadata(value if isinstance(value, str) else "", "")["cwd"]
    raise ValueError("unknown redaction profile")


def apply_record(record, profile="prose"):
    """Return a copy of ``record`` with its content fields redacted.

    Text-bearing fields are redacted with the record's profile; provenance
    fields are always treated as metadata, because their shape is the same for
    every source. Unknown string fields are treated as prose, so a new field
    cannot bypass redaction by being added to a record later.
    """
    if profile not in PROFILES:
        raise ValueError("unknown redaction profile")
    result = {}
    for key, value in record.items():
        if key in ("text", "command", "snippet"):
            result[key] = apply(value, profile) if isinstance(value, str) else value
        elif key == "cwd":
            result[key] = redact_metadata(value if isinstance(value, str) else "", "")["cwd"]
        else:
            result[key] = sanitize(value) if isinstance(value, str) else value
    return result
