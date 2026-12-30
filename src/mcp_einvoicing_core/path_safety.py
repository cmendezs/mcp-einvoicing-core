"""Containment helpers for caller-supplied values used in file paths and URLs.

Tool arguments are untrusted: an identifier such as ``../../etc/x`` must not
select a file outside its directory, or an API endpoint other than the one the
tool is meant to call.

Public API
----------
resolve_within
    Join a file name to a root directory, refusing any result outside it.

safe_path_segment
    Validate an identifier before placing it in a URL path or file name.

reject_dot_segments
    Refuse a URL path containing ``.`` or ``..`` segments.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

from mcp_einvoicing_core.exceptions import UnsafePathError

DEFAULT_SEGMENT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"


def safe_path_segment(
    value: str, label: str = "identifier", pattern: str = DEFAULT_SEGMENT_PATTERN
) -> str:
    """Return *value* if it is safe to use as a single path segment.

    Args:
        value: The caller-supplied identifier.
        label: What the value is, used in the error message.
        pattern: Regular expression the whole value must match. The default
            accepts up to 128 ASCII letters, digits, ``.``, ``_`` and ``-``,
            starting with a letter or digit.

    Returns:
        *value*, unchanged.

    Raises:
        UnsafePathError: If the value does not match *pattern*, or contains a
            path separator or ``..`` whatever the pattern allows.
    """
    if (
        not isinstance(value, str)
        or re.fullmatch(pattern, value) is None
        or value == "."
        or any(token in value for token in ("..", "/", "\\", "\x00"))
    ):
        raise UnsafePathError(f"Invalid {label}: {value!r}")
    return value


def resolve_within(root: Path, name: str) -> Path:
    """Resolve *name* under *root*, following symlinks, and require containment.

    Args:
        root: Directory the result must stay inside. It does not need to exist.
        name: Relative file name.

    Returns:
        The resolved absolute path. The file does not need to exist.

    Raises:
        UnsafePathError: If the resolved path is *root* itself or lies outside it.
    """
    resolved_root = root.resolve()
    try:
        candidate = (resolved_root / name).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise UnsafePathError(f"Invalid file name: {name!r}") from exc
    if candidate == resolved_root or not candidate.is_relative_to(resolved_root):
        raise UnsafePathError(f"File name leaves its directory: {name!r}")
    return candidate


def reject_dot_segments(path: str) -> None:
    """Raise if a URL path contains a ``.`` or ``..`` segment, encoded or not.

    HTTP clients collapse these segments, so the request would reach a
    different endpoint than the one written in the calling code.

    Raises:
        UnsafePathError: If such a segment is present before any query or fragment.
    """
    path_only = re.split(r"[?#]", path, maxsplit=1)[0]
    if any(segment in (".", "..") for segment in re.split(r"[/\\]", unquote(path_only))):
        raise UnsafePathError("Request path contains a '.' or '..' segment")
