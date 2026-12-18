#!/usr/bin/env python3
"""Cull policy plugin: drop records older than a retention window.

The rule is simple and auditable. Unknown or invalid timestamps
are kept, because the policy cannot prove they are old. The core still performs
the backup and deletion; this plugin only returns decisions.
"""
from datetime import datetime, timedelta, timezone

MANIFEST = {
    "contract": "ichna.cull.plugin",
    "version": 1,
    "id": "age",
    "kind": "policy",
    "mode": "evaluate",
    "redaction_profile": "metadata",
    "description": "Drop records older than a retention window; keep unknown dates.",
    "capabilities": (),
}


def _parse(value):
    text = str(value or "")
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def evaluate(records, retention_days=180, now=None):
    if retention_days < 0:
        raise ValueError("retention_days must be nonnegative")
    current = now or datetime.now(timezone.utc)
    if isinstance(current, str):
        current = _parse(current)
    if current is None:
        raise ValueError("invalid now")
    cutoff = current - timedelta(days=retention_days)
    decisions = []
    for record in records:
        moment = _parse(record.get("time"))
        if moment is None:
            decisions.append({"id": record["id"], "decision": "keep",
                              "reason": "unknown-time", "expires_at": None})
        elif moment < cutoff:
            decisions.append({"id": record["id"], "decision": "drop",
                              "reason": "older-than-retention", "expires_at": None})
        else:
            decisions.append({"id": record["id"], "decision": "keep",
                              "reason": "within-retention", "expires_at": None})
    return decisions
