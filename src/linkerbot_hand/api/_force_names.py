"""Canonical public tactile selectors, shared without protocol dependencies."""

from typing import Literal, TypeAlias

from .errors import ValidationError

ForceField: TypeAlias = Literal[
    "fn", "fns", "ft", "fts", "fd", "fds", "px", "xyz", "xs", "ys", "zs", "t"
]
FORCE_FIELDS: tuple[ForceField, ...] = (
    "fn",
    "fns",
    "ft",
    "fts",
    "fd",
    "fds",
    "px",
    "xyz",
    "xs",
    "ys",
    "zs",
    "t",
)
DEFAULT_FORCE_FIELDS: tuple[ForceField, ...] = ("fn", "fns")


def validate_force_field(name: str) -> None:
    if not isinstance(name, str) or name not in FORCE_FIELDS:
        raise ValidationError(
            "force fields must be lowercase " + ", ".join(FORCE_FIELDS) + "; "
            "pass the timeout as timeout=..."
        )
