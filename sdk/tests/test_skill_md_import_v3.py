"""Contract tests v3 for `agentnode skill import` (P1): the two conditions of review #231.

F1 (contract v1 §8.1): the publisher must match its format over the WHOLE value; a trailing
newline must not pass, and `your-publisher-slug` followed by a newline must not slip past the
placeholder refusal. F2 (contract v1 §10): maliciously deep YAML in the frontmatter is refused
as one named line (`frontmatter.yaml_error`), never a RecursionError traceback, and nothing is
written. Frozen once committed red; earlier files v1b/v2/v2b stay unchanged.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from agentnode_sdk.cli.main import main

DESC = "Helps with PDF documents in a careful way"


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


def refused(tmp_path, capsys, text, code, *extra):
    src = tmp_path / "src"
    src.mkdir()
    p = src / "SKILL.md"
    p.write_bytes(text.encode("utf-8"))
    out = tmp_path / "out"
    before = tree(tmp_path)
    rc = main(["skill", "import", str(p), "--out", str(out), *extra])
    cap = capsys.readouterr()
    lines = [ln for ln in cap.err.splitlines() if ln.strip()]
    assert rc == 1, (rc, cap.out, cap.err)
    assert len(lines) == 1, cap.err
    assert lines[0].startswith(f"skill import: {code}: "), cap.err
    assert "Traceback" not in cap.err and "RecursionError" not in cap.err
    assert not out.exists()
    assert tree(tmp_path) == before


def doc(publisher_line="", extra_fm=""):
    return ("---\nname: PDF Tools\ndescription: " + DESC + "\n" + publisher_line + extra_fm
            + "---\n# PDF Tools\n\nRead the document and answer.\n")


# ---------------------------------------------------------------- F1
@pytest.mark.parametrize("value", ['"acme-tools\\n"', '"your-publisher-slug\\n"', '"acme-tools\\r\\n"'])
def test_f1_publisher_in_file_with_trailing_newline_is_refused(tmp_path, capsys, value):
    refused(tmp_path, capsys, doc(f"publisher: {value}\n"), "publisher.invalid")


@pytest.mark.parametrize("value", ["acme-tools\n", "your-publisher-slug\n"])
def test_f1_publisher_option_with_trailing_newline_is_refused(tmp_path, capsys, value):
    refused(tmp_path, capsys, doc(), "publisher.invalid", "--publisher", value)


def test_f1_valid_publisher_still_accepted(tmp_path, capsys):
    src = tmp_path / "src"
    src.mkdir()
    p = src / "SKILL.md"
    p.write_text(doc("publisher: acme-tools\n"), encoding="utf-8")
    out = tmp_path / "out"
    assert main(["skill", "import", str(p), "--out", str(out)]) == 0
    m = yaml.safe_load((out / "agentnode.yaml").read_text("utf-8"))
    assert m["publisher"] == "acme-tools"


# ---------------------------------------------------------------- F2
DEPTH = 5000


@pytest.mark.parametrize("deep", [
    "x: " + "[" * DEPTH + "]" * DEPTH + "\n",
    "x: " + "{a: " * DEPTH + "1" + "}" * DEPTH + "\n",
], ids=["sequences", "mappings"])
def test_f2_deep_yaml_is_refused_as_one_line_and_writes_nothing(tmp_path, capsys, deep):
    assert len(deep.encode()) < 262144
    limit = sys.getrecursionlimit()
    refused(tmp_path, capsys, doc("publisher: acme-tools\n", deep), "frontmatter.yaml_error")
    assert sys.getrecursionlimit() == limit
