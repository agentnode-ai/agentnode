"""Contract tests v5 for `agentnode skill import` (P1): values that cannot be built as their YAML type.

Bound to VERTRAG-SKILL-IMPORT-P1-v4.md (erratum, task #243), finding B1 of the final review #227:
a frontmatter value whose text does not fit its YAML type is refused as one line
`frontmatter.yaml_error` without the value, the key, a `line:column` position or a traceback, and
nothing is written. Valid typed values stay accepted. Frozen once committed; v1b, v2, v2b, v3 and
v4 stay unchanged.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from agentnode_sdk.cli.main import main

HEAD = "name: PDF Tools\ndescription: Helps with PDF documents in a careful way\npublisher: acme-tools\n"
BODY = "# PDF Tools\n\nRead the document and answer.\n"
MARK = "MARK-7Q"

REFUSED = {
    "int": ("token: !!int sk-MARK-7Q\n", MARK),
    "float": ("token: !!float sk-MARK-7Q\n", MARK),
    "bool": ("token: !!bool sk-MARK-7Q\n", MARK),
    "timestamp": ("token: !!timestamp sk-MARK-7Q\n", MARK),
    "map_on_sequence": ("token: !!map [sk-MARK-7Q]\n", MARK),
    "invalid_date": ("created: 2026-13-45\n", "2026-13-45"),
    "invalid_timestamp": ("created: 2026-02-30 10:00:00\n", "2026-02-30"),
    "year_zero": ("created: 0000-01-01\n", "0000-01-01"),
    "long_integer": ("count: " + "9" * 5000 + "\n", "9" * 40),
}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AGENTNODE_CONFIG", str(cfg / "config.json"))
    monkeypatch.setenv("AGENTNODE_LOCKFILE", str(cfg / "agentnode.lock"))
    monkeypatch.setenv("AGENTNODE_CONFIG_DIR", str(cfg))
    return home


def tree(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def run_import(tmp_path, capsys, extra):
    src = tmp_path / "src"
    src.mkdir()
    p = src / "SKILL.md"
    p.write_bytes(("---\n" + HEAD + extra + "---\n" + BODY).encode("utf-8"))
    out = tmp_path / "out"
    before = tree(tmp_path)
    try:
        rc = main(["skill", "import", str(p), "--out", str(out)])
    except Exception as exc:  # noqa: BLE001 - an escaping exception is the traceback this file forbids
        rc = f"escaped {type(exc).__name__}"
    cap = capsys.readouterr()
    return rc, cap, out, before


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_a_value_that_does_not_fit_its_type_is_refused_as_one_line(tmp_path, capsys, case):
    extra, secret = REFUSED[case]
    rc, cap, out, before = run_import(tmp_path, capsys, extra)
    lines = [ln for ln in cap.err.splitlines() if ln.strip()]
    assert rc == 1, rc
    assert "Traceback" not in cap.err
    assert len(lines) == 1, len(lines)
    assert lines[0].startswith("skill import: frontmatter.yaml_error: "), lines[0][:80]
    assert "nicht zu seinem YAML-Typ passt" in lines[0]
    assert not re.search(r"\d+:\d+", lines[0])
    assert secret not in cap.err and secret not in cap.out
    assert not out.exists()
    assert tree(tmp_path) == before


def test_valid_typed_values_stay_accepted(tmp_path, capsys):
    rc, cap, out, _ = run_import(tmp_path, capsys, "count: !!int 5\ncreated: 2026-11-17\n")
    assert rc == 0, cap.err
    assert sorted(p.name for p in out.iterdir()) == ["SKILL.md", "agentnode.yaml"]
