"""
Configurable business policies, versioned.

Three layers, kept apart on purpose:

* **Hard financial controls** - customer and currency identity, open
  balances, the cash cap, holds, approvals, the controls.  They are code
  (``agent/policy.py``, ``services/controls.py``) and cannot be configured.
* **Matching algorithms** - Python, deterministic (``matching/``).
* **Configurable business policies** - this file: tolerances, the optional
  matching strategies and the settlement-fee policy.  Defaults equal the
  engine's historical constants, so the default configuration changes
  nothing.

The active configuration is loaded from ``AR_RULES_CONFIG`` (a path), else
``data/rules/rules_config.json`` (written by the Settings page), else the
packaged default.  Every saved change is a new version; a run records the
version it used, so a later change never silently re-interprets a past run.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = ["DEFAULT_FILE", "user_file", "load_rules", "activate", "save_rules", "rules_sha", "active_rules"]

DEFAULT_FILE = Path(__file__).with_name("rules_config.json")
_ACTIVE: dict[str, Any] | None = None

#: matching key -> constant in rules/policies.py
_POLICY_CONSTANTS = {
    "amount_tolerance_cents": "AMOUNT_TOLERANCE_CENTS",
    "rounding_tolerance_cents": "ROUNDING_TOLERANCE_CENTS",
    "small_residual_write_off_cents": "SMALL_RESIDUAL_WRITE_OFF_CENTS",
    "max_candidates_per_bank_receipt": "MAX_CANDIDATES_PER_BANK_RECEIPT",
    "max_partial_residual_ratio": "MAX_PARTIAL_RESIDUAL_RATIO",
    "min_partial_residual_cents": "MIN_PARTIAL_RESIDUAL_CENTS",
}
#: Accepted range of each matching value; outside it the value is refused.
_BOUNDS = {
    "amount_tolerance_cents": (0, 100),
    "rounding_tolerance_cents": (0, 100),
    "small_residual_write_off_cents": (0, 10_000),
    "max_candidates_per_bank_receipt": (10, 200),
    "max_partial_residual_ratio": (0.0, 0.5),
    "min_partial_residual_cents": (0, 10_000),
}


def user_file() -> Path:
    from ar_reconciliation.config import PROJECT_ROOT

    return Path(os.environ.get("AR_RULES_CONFIG") or PROJECT_ROOT / "data" / "rules" / "rules_config.json")


def rules_sha(rules: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()


def validate_rules(rules: dict[str, Any]) -> list[str]:
    problems = []
    matching = rules.get("matching", {})
    for key, (low, high) in _BOUNDS.items():
        value = matching.get(key)
        if value is None or not isinstance(value, (int, float)) or not low <= value <= high:
            problems.append(f"matching.{key} must be a number between {low} and {high}.")
    for channel, policy in rules.get("fees", {}).get("channels", {}).items():
        pct = policy.get("max_pct")
        if not isinstance(pct, (int, float)) or not 0 <= pct <= 10:
            problems.append(f"fees.channels.{channel}.max_pct must be between 0 and 10.")
    return problems


def load_rules(path: Path | None = None) -> dict[str, Any]:
    """The configuration in force: the user file if present, else the packaged default."""
    candidate = Path(path) if path else user_file()
    source = candidate if candidate.exists() else DEFAULT_FILE
    rules = json.loads(source.read_text(encoding="utf-8"))
    problems = validate_rules(rules)
    if problems:
        raise ValueError(f"Invalid rules configuration {source.name}: " + " ".join(problems))
    rules["_source"] = str(source)
    return rules


def activate(rules: dict[str, Any] | None = None) -> dict[str, Any]:
    """Make a configuration the one the engine uses (sets the policy constants)."""
    global _ACTIVE
    from ar_reconciliation.rules import policies

    rules = rules or load_rules()
    for key, constant in _POLICY_CONSTANTS.items():
        setattr(policies, constant, rules["matching"][key])
    _ACTIVE = rules
    return rules


def active_rules() -> dict[str, Any]:
    return _ACTIVE if _ACTIVE is not None else activate()


def save_rules(rules: dict[str, Any], author: str, path: Path | None = None) -> dict[str, Any]:
    """Save a changed configuration as a new version (the previous file is kept)."""
    rules = copy.deepcopy(rules)
    rules.pop("_source", None)
    problems = validate_rules(rules)
    if problems:
        raise ValueError(" ".join(problems))
    stamp = datetime.now(timezone.utc).strftime("%Y.%m.%d-%H%M%S")
    rules["version"] = f"{stamp}-{rules_sha(rules)[:6]}"
    rules["saved_by"] = author
    target = Path(path) if path else user_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        previous = json.loads(target.read_text(encoding="utf-8"))
        (target.parent / f"rules_config.{previous.get('version', 'previous')}.json").write_text(
            json.dumps(previous, indent=2), encoding="utf-8")
    target.write_text(json.dumps(rules, indent=2), encoding="utf-8")
    return rules
