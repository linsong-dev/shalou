"""Canonical Shalou v1.3.5 space and read-scope contract.

The truth source defines eleven core spaces split into two cognitive
chambers and one non-cognitive third chamber.  ``state`` and ``raw_file``
remain readable only for migration/maintenance and are not valid semantic
read or write targets for Diegin workflows.
"""
from __future__ import annotations

# A1_DELIVER_PRE: contract and human-readable docs are written and read back.
# Development-runtime implementation is authoritative before source export.
from typing import Iterable, Optional, Tuple


SPACE_RAW_CHAT = "raw_chat"
SPACE_CODEX = "codex"
SPACE_CASE_PROTOTYPE = "case_prototype"
SPACE_ANOMALY_VAULT = "anomaly_vault"
SPACE_RULE = "rule"
SPACE_PATTERN = "pattern"
SPACE_ABSTRACT = "abstract"
SPACE_TRADE = "trade"
SPACE_GOAL = "goal"
SPACE_VERIFICATION = "verification"
SPACE_ENGINE_STATE = "engine_state"

UPPER_CHAMBER_SPACES: Tuple[str, ...] = (
    SPACE_RAW_CHAT,
    SPACE_CODEX,
    SPACE_CASE_PROTOTYPE,
    SPACE_ANOMALY_VAULT,
)
LOWER_CHAMBER_SPACES: Tuple[str, ...] = (
    SPACE_RULE,
    SPACE_PATTERN,
    SPACE_ABSTRACT,
    SPACE_TRADE,
    SPACE_GOAL,
    SPACE_VERIFICATION,
)
THIRD_CHAMBER_SPACES: Tuple[str, ...] = (SPACE_ENGINE_STATE,)

CANONICAL_SPACES: Tuple[str, ...] = (
    UPPER_CHAMBER_SPACES + LOWER_CHAMBER_SPACES + THIRD_CHAMBER_SPACES
)
COGNITIVE_SPACES: Tuple[str, ...] = (
    UPPER_CHAMBER_SPACES + LOWER_CHAMBER_SPACES
)
LEGACY_SPACES: Tuple[str, ...] = ("state", "raw_file")

DEFAULT_READ_PURPOSE = "pre_strategy"
READ_PROFILES = {
    # Truth source 4.2 R01/R02 and Diegin pre-strategy interface:
    # lower execution knowledge used for the current decision.
    "pre_strategy": (
        SPACE_RULE,
        SPACE_PATTERN,
        SPACE_TRADE,
        SPACE_GOAL,
    ),
    # Constancy gate restores tasks and progress snapshots.
    "constancy": (SPACE_CODEX, SPACE_GOAL),
    # Verification reads all cognitive spaces. engine_state is excluded from
    # vector retrieval and must be read through dedicated R09/R12/R16-R18 APIs.
    "verification": COGNITIVE_SPACES,
    # Pre-strategy direction pre-judgement is the only raw_chat read path.
    "direction": (SPACE_RAW_CHAT,),
    # Role-specific profiles mirrored from the Diegin truth interfaces.
    "attack7": (SPACE_RULE, SPACE_GOAL),
    "shousan": (
        SPACE_PATTERN,
        SPACE_CASE_PROTOTYPE,
        SPACE_CODEX,
        SPACE_VERIFICATION,
        SPACE_GOAL,
    ),
    "governor": (
        SPACE_RULE,
        SPACE_PATTERN,
        SPACE_CODEX,
        SPACE_GOAL,
    ),
    "self_mirror": (
        SPACE_CODEX,
        SPACE_ANOMALY_VAULT,
        SPACE_RULE,
        SPACE_PATTERN,
        SPACE_GOAL,
    ),
    "seal": COGNITIVE_SPACES,
}


def _normalise(names: Iterable[str]) -> Tuple[str, ...]:
    return tuple(dict.fromkeys(str(name or "").strip() for name in names))


def validate_read_spaces(spaces: Iterable[str]) -> Tuple[str, ...]:
    """Return an explicit semantic read scope or fail closed."""
    if isinstance(spaces, str):
        spaces = (spaces,)
    values = _normalise(spaces)
    invalid = [name for name in values if name not in COGNITIVE_SPACES]
    if invalid:
        raise ValueError(
            "shalou_read_scope_forbidden: %s" % ",".join(invalid or ["<empty>"])
        )
    return values


def resolve_read_spaces(
    spaces: Optional[Iterable[str]] = None,
    purpose: Optional[str] = None,
) -> Tuple[str, ...]:
    """Resolve explicit spaces or a named Diegin read profile.

    The no-argument path deliberately uses the narrow pre-strategy profile
    rather than restoring the old all-space semantic search.
    """
    if spaces is not None:
        return validate_read_spaces(spaces)
    name = str(purpose or DEFAULT_READ_PURPOSE)
    try:
        return READ_PROFILES[name]
    except KeyError as exc:
        raise ValueError("shalou_read_purpose_unknown: %s" % name) from exc


def chamber_of(space: str) -> str:
    value = str(space or "")
    if value in UPPER_CHAMBER_SPACES:
        return "upper"
    if value in LOWER_CHAMBER_SPACES:
        return "lower"
    if value in THIRD_CHAMBER_SPACES:
        return "third"
    if value in LEGACY_SPACES:
        return "legacy"
    return "unknown"
