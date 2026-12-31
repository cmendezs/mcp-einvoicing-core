"""Rule sets read from folders the operator supplies.

Some official rule files may not be redistributed (the OpenPeppol rules and
several national rules), so neither core nor a country package ships them. The
operator puts the compiled stylesheets in a folder and names it in an
environment variable. A missing folder or file gives the result
``unavailable``, never a pass.

Usage::

    def load() -> tuple[BaseStructuredValidator, str | None]:
        return load_rules("PEPPOL_BIS_ARTEFACTS_DIR", "PEPPOL-EN16931-UBL.xslt")

    outcome = run_rule_set("peppol-bis", load, xml_bytes)

A folder holds compiled XSLT files and a ``release.json`` that states the
version, for example ``{"version": "3.0.20"}``. The
``mcp-einvoicing-compile-rules`` command writes both from ``.sch`` sources.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Literal

from lxml import etree
from pydantic import BaseModel, Field

from mcp_einvoicing_core.exceptions import EInvoicingError
from mcp_einvoicing_core.schematron import (
    BaseStructuredValidator,
    ValidationMessage,
    load_schematron_validator,
)

__all__ = [
    "RELEASE_FILE",
    "RuleLoader",
    "RuleMessage",
    "RuleSetRun",
    "RulesUnavailableError",
    "load_rules",
    "read_rules_version",
    "rules_file",
    "rules_folder",
    "run_rule_set",
]

RELEASE_FILE = "release.json"
_SVRL_MARKER = b"http://purl.oclc.org/dsdl/svrl"


class RuleMessage(BaseModel):
    """One finding of a rule set."""

    rule_id: str
    location: str
    text: str


class RuleSetRun(BaseModel):
    """Outcome of one rule set. ``passed`` is null when it did not run."""

    name: str
    version: str | None = None
    engine: Literal["run", "unavailable"]
    passed: bool | None = None
    reason: str | None = None
    errors: list[RuleMessage] = Field(default_factory=list)
    warnings: list[RuleMessage] = Field(default_factory=list)


class RulesUnavailableError(EInvoicingError):
    """A rule set cannot be loaded in this environment."""


#: Returns a ready validator and the version of the rules it holds.
RuleLoader = Callable[[], "tuple[BaseStructuredValidator, str | None]"]


def rules_folder(env: str) -> Path:
    """Return the folder named by the environment variable *env*.

    Raises:
        RulesUnavailableError: The variable is not set or names no folder.
    """
    value = os.environ.get(env, "").strip()
    if not value:
        raise RulesUnavailableError(f"{env} is not set.")
    path = Path(value).expanduser()
    if not path.is_dir():
        raise RulesUnavailableError(f"{env} does not name a folder.")
    return path


def rules_file(folder: Path, relative: str, env: str) -> Path:
    """Return the file *relative* inside *folder*, which *env* names.

    Raises:
        RulesUnavailableError: The file is missing.
    """
    path = folder / relative
    if not path.is_file():
        raise RulesUnavailableError(f"{relative} is missing from the {env} folder.")
    return path


def read_rules_version(folder: Path, env: str, *, required: bool = True) -> str | None:
    """Return the version stated in ``release.json``.

    Args:
        folder: The rules folder.
        env: The environment variable that names it, used in messages.
        required: When False, a missing ``release.json`` gives None. A file
            that is present but states no version is refused in both cases.

    Raises:
        RulesUnavailableError: The version cannot be read.
    """
    if not required and not (folder / RELEASE_FILE).is_file():
        return None
    release = rules_file(folder, RELEASE_FILE, env)
    try:
        version = json.loads(release.read_text(encoding="utf-8"))["version"]
    except (ValueError, KeyError, TypeError) as exc:
        raise RulesUnavailableError(f"{RELEASE_FILE} does not state a version.") from exc
    if not isinstance(version, str | int | float) or not str(version).strip():
        raise RulesUnavailableError(f"{RELEASE_FILE} does not state a version.")
    return str(version)


@lru_cache(maxsize=32)
def _compiled(path: Path, mtime_ns: int, size: int) -> BaseStructuredValidator:
    # A stylesheet that writes no SVRL report would report no finding, which
    # would read as a pass.
    if _SVRL_MARKER not in path.read_bytes():
        raise RulesUnavailableError(f"{path.name} is not a compiled Schematron stylesheet.")
    return load_schematron_validator(path)


def load_rules(
    env: str, stylesheet: str, *, require_version: bool = True
) -> tuple[BaseStructuredValidator, str | None]:
    """Load the compiled stylesheet *stylesheet* from the folder *env* names.

    Args:
        env: Environment variable naming the rules folder.
        stylesheet: Path of the compiled XSLT inside that folder.
        require_version: Whether ``release.json`` must be present.

    Returns:
        The validator and the rules version.

    Raises:
        RulesUnavailableError: The folder, the stylesheet or the version is missing.
        ImportError: The stylesheet needs the ``[xslt2]`` extra.
        ValueError: The stylesheet cannot be compiled.
    """
    folder = rules_folder(env)
    path = rules_file(folder, stylesheet, env)
    version = read_rules_version(folder, env, required=require_version)
    stat = path.stat()
    return _compiled(path, stat.st_mtime_ns, stat.st_size), version


def run_rule_set(name: str, load: RuleLoader, document: bytes) -> RuleSetRun:
    """Run one rule set. A failure to load or run is ``unavailable``, never a pass."""
    try:
        validator, version = load()
        result = validator.validate(document)
    except (RulesUnavailableError, ImportError, OSError, ValueError, etree.LxmlError) as exc:
        return RuleSetRun(name=name, engine="unavailable", reason=str(exc))
    return RuleSetRun(
        name=name,
        version=version,
        engine="run",
        passed=result.is_valid,
        errors=[_message(m) for m in result.errors],
        warnings=[_message(m) for m in result.warnings],
    )


def _message(raw: ValidationMessage) -> RuleMessage:
    return RuleMessage(rule_id=raw.rule_id, location=raw.location, text=" ".join(raw.text.split()))
