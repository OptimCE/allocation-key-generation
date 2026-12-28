"""What makes a key standard for a regulator, as the algorithms need it.

Read from the SHARED ``reference/key-rules.json`` at the monorepo root, the file crm-backend
judges the keys with: one file, many readers. Here it only narrows down what is generated.
Whether a key is standard is crm-backend's to say, and nothing here says it.

A regulator without an entry has no rules: its communities get every key the algorithms find.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from algorithms.base import KeyType, StandardKeys
from core.config import settings

_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "reference" / "key-rules.json"

# How the algorithms compute an iteration: pro rata on what is left to cover, and equal
# shares among every participant. A regulator that wants something else needs code there; it
# is refused here rather than silently ignored.
_CALCULATION = {"prorata_base": "REMAINING", "egalitarian_counts": "ALL_PARTICIPANTS"}


def _config_path() -> Path:
    configured = settings.KEY_RULES_CONFIG_PATH.strip()
    return Path(configured) if configured else _DEFAULT_CONFIG_PATH


@lru_cache(maxsize=1)
def load() -> dict[str, StandardKeys]:
    """The standard keys of each regulator that has rules, by code. Read once.

    Called when the worker starts, so that a missing or wrong file stops it there instead
    of generating keys the regulator does not recognise.
    """
    path = _config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RuntimeError(
            f"key rules not found at {path}. Set KEY_RULES_CONFIG_PATH to the shared "
            "reference/key-rules.json (required in containers)."
        ) from None
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"key rules at {path} are not valid JSON: {exc}") from exc

    standard_keys: dict[str, StandardKeys] = {}
    for regulator, rules in raw.items():
        wanted = {name: rules["calculation"][name] for name in _CALCULATION}
        if wanted != _CALCULATION:
            raise RuntimeError(
                f"key rules at {path}: {regulator} asks for a calculation this service does "
                f"not have ({wanted})."
            )
        standard_keys[regulator] = StandardKeys(
            max_iterations=rules["max_iterations"],
            key_types=frozenset(KeyType(name) for name in rules["key_types"]),
            full_injection=rules["standard"]["full_injection"],
            same_specific_shares=rules["standard"]["same_specific_shares"],
        )
    return standard_keys


def standard_keys(regulator: str | None) -> StandardKeys | None:
    """What a community's regulator calls a standard key; None when it has no rules."""
    return load().get(regulator or "")
