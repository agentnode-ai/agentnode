"""Contract tests v4 for `agentnode skill import` (P1): the frontmatter depth limit.

Bound to VERTRAG-SKILL-IMPORT-P1-v3.md (erratum, sha256 412d5335..., task #238), conditions A1/A2
of review #236: at most 64 nesting levels, the top-level frontmatter mapping counts as level 1;
depth 64 is accepted, depth 65 is refused as one line `frontmatter.yaml_error` without a
`line:column` position, without a traceback and without writing anything. Frozen once committed;
v1b, v2, v2b and v3 stay unchanged.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml

from agentnode_sdk.cli.main import main

HEAD = "name: PDF Tools\ndescription: Helps with PDF documents in a careful way\npublisher: acme-tools\n"
BODY = "# PDF Tools\n\nRead the document and answer.\n"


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


def flow_sequence(depth):
    inner = depth - 1  # the top-level frontmatter mapping is level 1
    return "x: " + "[" * inner + "1" + "]" * inner + "\n"


def flow_mapping(depth):
    inner = depth - 1
    return "x: " + "{a: " * inner + "1" + "}" * inner + "\n"


def block_mapping(depth):
    inner = depth - 1  # mappings below the top-level one
    lines = ["x:"]
    for i in range(1, inner):
        lines.append("  " * i + f"k{i}:")
    lines.append("  " * inner + "v: 1")
    return "\n".join(lines) + "\n"


FORMS = {"flow_sequence": flow_sequence, "flow_mapping": flow_mapping, "block_mapping": block_mapping}


def measured_depth(text):
    depth = best = 0
    for ev in yaml.parse(text, Loader=yaml.SafeLoader):
        if isinstance(ev, yaml.CollectionStartEvent):
            depth += 1
            best = max(best, depth)
        elif isinstance(ev, yaml.CollectionEndEvent):
            depth -= 1
    return best


def tree(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def run_import(tmp_path, capsys, extra):
    src = tmp_path / "src"
    src.mkdir()
    p = src / "SKILL.md"
    p.write_bytes(("---\n" + HEAD + extra + "---\n" + BODY).encode("utf-8"))
    out = tmp_path / "out"
    before = tree(tmp_path)
    rc = main(["skill", "import", str(p), "--out", str(out)])
    cap = capsys.readouterr()
    return rc, cap, out, before


@pytest.mark.parametrize("form", sorted(FORMS))
def test_the_fixtures_have_the_depth_they_claim(form):
    for depth in (64, 65):
        assert measured_depth(HEAD + FORMS[form](depth)) == depth


@pytest.mark.parametrize("form", sorted(FORMS))
def test_depth_64_is_accepted(tmp_path, capsys, form):
    rc, cap, out, _ = run_import(tmp_path, capsys, FORMS[form](64))
    assert rc == 0, cap.err
    assert sorted(p.name for p in out.iterdir()) == ["SKILL.md", "agentnode.yaml"]


@pytest.mark.parametrize("form", sorted(FORMS))
def test_depth_65_is_refused_as_one_line_without_position(tmp_path, capsys, form):
    limit = sys.getrecursionlimit()
    rc, cap, out, before = run_import(tmp_path, capsys, FORMS[form](65))
    lines = [ln for ln in cap.err.splitlines() if ln.strip()]
    assert rc == 1, (cap.out, cap.err)
    assert len(lines) == 1, cap.err
    assert lines[0].startswith("skill import: frontmatter.yaml_error: "), cap.err
    assert "zu tief verschachtelt" in lines[0]
    assert not re.search(r"\d+:\d+", lines[0]), lines[0]
    assert "Traceback" not in cap.err
    assert not out.exists()
    assert tree(tmp_path) == before
    assert sys.getrecursionlimit() == limit
