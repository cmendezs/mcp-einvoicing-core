"""Operator-folder rule sets and the Schematron compile command."""

import json

import pytest

from mcp_einvoicing_core.rules_compiler import compile_schematron, main
from mcp_einvoicing_core.rules_loader import load_rules, run_rule_set

ENV = "TEST_RULES_DIR"
SCH = """<?xml version="1.0" encoding="UTF-8"?>
<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
  <pattern>
    <rule context="/doc">
      <assert id="T-1" flag="fatal" test="id">An id is required.</assert>
      <assert id="T-2" flag="warning" test="note">A note
        is advised.</assert>
    </rule>
  </pattern>
</schema>
"""


@pytest.fixture
def folder(tmp_path, monkeypatch):
    pytest.importorskip("saxonche")
    source = tmp_path / "rules.sch"
    source.write_text(SCH, encoding="utf-8")
    out = tmp_path / "compiled"
    compile_schematron(source, out, version="1.2.0")
    monkeypatch.setenv(ENV, str(out))
    return out


def _run(document: bytes, stylesheet: str = "rules.xslt", **kwargs):
    return run_rule_set("test", lambda: load_rules(ENV, stylesheet, **kwargs), document)


def test_compiled_rules_run_and_report_their_version(folder):
    outcome = _run(b"<doc/>")

    assert (outcome.engine, outcome.passed, outcome.version) == ("run", False, "1.2.0")
    assert [m.rule_id for m in outcome.errors] == ["T-1"]
    assert outcome.warnings[0].text == "A note is advised."
    assert _run(b"<doc><id>1</id></doc>").passed is True


@pytest.mark.parametrize(
    ("value", "reason"),
    [(None, f"{ENV} is not set."), ("/no/such/folder", f"{ENV} does not name a folder.")],
)
def test_missing_folder_is_unavailable(monkeypatch, value, reason):
    if value is None:
        monkeypatch.delenv(ENV, raising=False)
    else:
        monkeypatch.setenv(ENV, value)

    outcome = _run(b"<doc/>")

    assert (outcome.engine, outcome.passed, outcome.reason) == ("unavailable", None, reason)


def test_missing_stylesheet_or_version_is_unavailable(folder):
    assert _run(b"<doc/>", "other.xslt").reason == f"other.xslt is missing from the {ENV} folder."

    (folder / "release.json").write_text("{}", encoding="utf-8")
    assert _run(b"<doc/>").reason == "release.json does not state a version."
    assert _run(b"<doc/>", require_version=False).engine == "unavailable"

    (folder / "release.json").unlink()
    assert _run(b"<doc/>").engine == "unavailable"
    outcome = _run(b"<doc><id>1</id></doc>", require_version=False)
    assert (outcome.engine, outcome.version) == ("run", None)


@pytest.mark.parametrize(
    "content",
    [
        "not xml",
        '<x:stylesheet xmlns:x="http://www.w3.org/1999/XSL/Transform" version="1.0"/>',
        "<!-- http://purl.oclc.org/dsdl/svrl --> <broken",
    ],
)
def test_a_file_that_is_not_compiled_rules_never_passes(folder, content):
    (folder / "bad.xslt").write_text(content, encoding="utf-8")

    outcome = _run(b"<doc/>", "bad.xslt")

    assert (outcome.engine, outcome.passed) == ("unavailable", None)


def test_compile_refuses_to_mix_versions(folder, tmp_path, capsys):
    source = tmp_path / "rules.sch"

    assert main([str(source), "--out", str(folder), "--version", "2.0"]) == 1
    assert "another version" in capsys.readouterr().err
    assert main([str(source), "--out", str(folder), "--version", "1.2.0", "--name", "b.xslt"]) == 0
    release = json.loads((folder / "release.json").read_text(encoding="utf-8"))
    assert release == {"version": "1.2.0", "files": ["b.xslt", "rules.xslt"]}
