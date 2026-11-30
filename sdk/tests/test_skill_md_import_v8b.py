"""Contract tests v8b for `agentnode skill import` (P1): a target directory that cannot be listed.

Bound to VERTRAG-SKILL-IMPORT-P1-v8.md (erratum, task #257) as corrected by VERTRAG-SKILL-IMPORT-P1-v9.md:
an existing `--out` whose contents cannot be listed is refused like a non-empty one (`out.not_empty`), as one
line with rc 1, no traceback and nothing written. Listing that one directory is made to fail in the test,
because read permission cannot be taken away on every system.

v8b replaces test_skill_md_import_v8.py, which stays byte-identical. The only change: the test's own
directory walk (`before = tree(tmp_path)`) now runs before the listing failure is switched on, so the test
never walks the unlistable target itself. In v8 that walk ran after the switch and raised the EIO error of
case U2 inside the test, before `main` was called. Frozen once committed; v1b to v8 stay unchanged.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from agentnode_sdk.cli import skill_md_import as module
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


def tree(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def run_import(tmp_path, capsys, monkeypatch, failure):
    src = tmp_path / "src"
    src.mkdir()
    p = src / "SKILL.md"
    p.write_bytes(("---\n" + HEAD + "---\n" + BODY).encode("utf-8"))
    out = tmp_path / "out"
    out.mkdir()
    real_scandir = os.scandir

    def scandir(path="."):
        if failure is not None and Path(path) == out:
            raise failure
        return real_scandir(path)

    before = tree(tmp_path)  # v8b: walked before the listing failure is switched on
    monkeypatch.setattr(module.os, "scandir", scandir)
    try:
        rc = main(["skill", "import", str(p), "--out", str(out)])
    except Exception as exc:  # noqa: BLE001 - an escaping exception is the traceback this file forbids
        rc = f"escaped {type(exc).__name__}"
    monkeypatch.undo()
    cap = capsys.readouterr()
    return rc, cap, out, before


@pytest.mark.parametrize("case,failure", [
    ("u1_permission", PermissionError(errno.EACCES, "Access is denied")),
    ("u2_io_error", OSError(errno.EIO, "I/O error")),
])
def test_a_target_that_cannot_be_listed_is_refused_as_not_empty(tmp_path, capsys, monkeypatch, case, failure):
    rc, cap, out, before = run_import(tmp_path, capsys, monkeypatch, failure)
    lines = [ln for ln in cap.err.splitlines() if ln.strip()]
    assert rc == 1, rc
    assert len(lines) == 1, lines
    assert lines[0].startswith("skill import: out.not_empty: "), lines[0][:80]
    assert "Traceback" not in cap.err
    assert list(out.iterdir()) == []
    assert tree(tmp_path) == before


def test_u3_an_empty_target_that_can_be_listed_is_used(tmp_path, capsys, monkeypatch):
    rc, cap, out, _ = run_import(tmp_path, capsys, monkeypatch, None)
    assert rc == 0, (rc, cap.err[-300:])
    assert sorted(p.name for p in out.iterdir()) == ["SKILL.md", "agentnode.yaml"]
