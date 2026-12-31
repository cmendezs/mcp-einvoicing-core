"""Compile Schematron ``.sch`` sources into the XSLT that ``rules_loader`` runs.

Uses the SchXslt2 transpiler (MIT, David Maus) shipped in ``resources/schxslt2``
and Saxon-HE from the ``[xslt2]`` extra. Compiling executes the source file's
expressions, so compile only rule files you trust.

Command line::

    mcp-einvoicing-compile-rules RULES.sch --out FOLDER --version 1.0.9

The output folder receives ``RULES.xslt`` and a ``release.json`` that states
the version. The compiled file carries the licence of its source.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from mcp_einvoicing_core.rules_loader import RELEASE_FILE
from mcp_einvoicing_core.schematron import _keep_saxon_running

__all__ = ["compile_schematron"]

_TRANSPILER = Path(__file__).parent / "resources" / "schxslt2" / "transpile.xsl"


def compile_schematron(
    source: Path | str, out_dir: Path | str, *, version: str, name: str | None = None
) -> Path:
    """Compile *source* into *out_dir* and record *version* in ``release.json``.

    Args:
        source: The ``.sch`` file. Its includes are resolved next to it.
        out_dir: The rules folder. It is created when missing.
        version: Version of the rules, reported by every later run.
        name: Output file name. Defaults to the source name with ``.xslt``.

    Returns:
        The path of the compiled stylesheet.

    Raises:
        FileNotFoundError: The source does not exist.
        ImportError: The ``[xslt2]`` extra is not installed.
        ValueError: The compilation failed, or the folder already states
            another version.
    """
    source = Path(source)
    if not source.is_file():
        raise FileNotFoundError(f"Schematron source not found: {source}.")
    if not version.strip():
        raise ValueError("A rules version is required.")
    out_dir = Path(out_dir)
    output_name = name or f"{source.stem}.xslt"
    if Path(output_name).name != output_name or output_name == RELEASE_FILE:
        raise ValueError(f"Invalid output file name: {output_name!r}.")

    release = out_dir / RELEASE_FILE
    files: list[str] = []
    if release.is_file():
        stated = json.loads(release.read_text(encoding="utf-8"))
        if not isinstance(stated, dict) or str(stated.get("version")) != version:
            raise ValueError(f"{release} states another version. Use one folder per rules version.")
        files = list(stated.get("files", []))

    try:
        from saxonche import PySaxonProcessor  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "Compiling Schematron requires: pip install mcp-einvoicing-core[xslt2]"
        ) from exc

    _keep_saxon_running()
    try:
        processor = PySaxonProcessor(license=False)
        executable = processor.new_xslt30_processor().compile_stylesheet(
            stylesheet_file=str(_TRANSPILER)
        )
        compiled = executable.transform_to_string(source_file=str(source.resolve()))
    except Exception as exc:  # saxonche raises its own untyped errors
        raise ValueError(f"Failed to compile {source.name}: {exc}") from exc
    if not compiled or "http://purl.oclc.org/dsdl/svrl" not in compiled:
        raise ValueError(f"Failed to compile {source.name}: no validation stylesheet produced.")

    out_dir.mkdir(parents=True, exist_ok=True)
    output = out_dir / output_name
    output.write_text(compiled, encoding="utf-8")
    release.write_text(
        json.dumps({"version": version, "files": sorted({*files, output_name})}, indent=2) + "\n",
        encoding="utf-8",
    )
    return output


def main(argv: list[str] | None = None) -> int:
    """Entry point of ``mcp-einvoicing-compile-rules``."""
    parser = argparse.ArgumentParser(
        prog="mcp-einvoicing-compile-rules",
        description="Compile Schematron .sch files into a rules folder.",
    )
    parser.add_argument("sources", nargs="+", type=Path, help=".sch files to compile")
    parser.add_argument("--out", required=True, type=Path, help="rules folder to write")
    parser.add_argument("--version", required=True, help="version of the rules")
    parser.add_argument("--name", help="output file name (one source only)")
    args = parser.parse_args(argv)
    if args.name and len(args.sources) > 1:
        parser.error("--name accepts a single source file")

    for source in args.sources:
        try:
            output = compile_schematron(source, args.out, version=args.version, name=args.name)
        except (OSError, ImportError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
