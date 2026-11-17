"""Contract tests v6 for `agentnode skill import` (P1): output that survives any stream encoding.

Bound to VERTRAG-SKILL-IMPORT-P1-v5.md (erratum, task #244), finding B2 of the final review #227:
a character the stream cannot encode is written as a backslash escape; an encoding problem never
changes the exit code (rc 0 after a successful write, one line and rc 1 for a refusal) and never
ends in a traceback. The streams are replaced by strict TextIOWrappers over BytesIO, which is how
a Windows pipe without UTF-8 behaves. Frozen once committed; v1b and v2 to v5 stay unchanged.
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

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


def run_import(tmp_path, monkeypatch, encoding, extra="", body=BODY, out_name="out"):
    src = tmp_path / "src"
    src.mkdir()
    p = src / "SKILL.md"
    p.write_bytes(("---\n" + HEAD + extra + "---\n" + body).encode("utf-8"))
    out = tmp_path / out_name
    raw_out, raw_err = io.BytesIO(), io.BytesIO()
    w_out = io.TextIOWrapper(raw_out, encoding=encoding, errors="strict", newline="\n")
    w_err = io.TextIOWrapper(raw_err, encoding=encoding, errors="strict", newline="\n")
    monkeypatch.setattr(sys, "stdout", w_out)
    monkeypatch.setattr(sys, "stderr", w_err)
    before = tree(tmp_path)
    try:
        rc = main(["skill", "import", str(p), "--out", str(out)])
    except Exception as exc:  # noqa: BLE001 - an escaping exception is the traceback this file forbids
        rc = f"escaped {type(exc).__name__}"
    for w in (w_out, w_err):
        try:
            w.flush()
        except Exception:  # noqa: BLE001 - a half-written buffer must not hide the verdict on rc
            pass
    monkeypatch.undo()
    stdout = raw_out.getvalue().decode(encoding, errors="replace")
    stderr = raw_err.getvalue().decode(encoding, errors="replace")
    return rc, stdout, stderr, out, before


def written(out: Path):
    return out.is_dir() and sorted(p.name for p in out.iterdir()) == ["SKILL.md", "agentnode.yaml"]


def test_s1_unencodable_key_on_cp1252_is_escaped_and_rc_stays_0(tmp_path, monkeypatch):
    rc, stdout, stderr, out, _ = run_import(tmp_path, monkeypatch, "cp1252", extra="日本語: x\n")
    assert rc == 0, (rc, stderr)
    assert written(out)
    assert "\\u65e5\\u672c\\u8a9e" in stdout
    assert "agentnode validate" in stdout


def test_s2_unencodable_out_path_on_cp1252_is_escaped_and_rc_stays_0(tmp_path, monkeypatch):
    rc, stdout, stderr, out, _ = run_import(tmp_path, monkeypatch, "cp1252", out_name="ziel-日本")
    assert rc == 0, (rc, stderr)
    assert written(out)
    assert "ziel-\\u65e5\\u672c" in stdout


def test_s3_umlauts_on_ascii_stdout_are_escaped_and_rc_stays_0(tmp_path, monkeypatch):
    rc, stdout, stderr, out, _ = run_import(tmp_path, monkeypatch, "ascii")
    assert rc == 0, (rc, stderr)
    assert written(out)
    assert "N\\xe4chster Schritt" in stdout


def test_s4_refusal_on_ascii_stderr_stays_one_line_and_rc_1(tmp_path, monkeypatch):
    rc, stdout, stderr, out, before = run_import(tmp_path, monkeypatch, "ascii", body="\n\n")
    lines = [ln for ln in stderr.splitlines() if ln.strip()]
    assert rc == 1, rc
    assert len(lines) == 1, lines
    assert lines[0].startswith("skill import: body.empty: ")
    assert "au\\xdfer" in lines[0]
    assert "Traceback" not in stderr
    assert not out.exists()
    assert tree(tmp_path) == before


def test_s5_encodable_characters_are_not_escaped(tmp_path, monkeypatch):
    rc, stdout, stderr, out, _ = run_import(tmp_path, monkeypatch, "utf-8", extra="日本語: x\n")
    assert rc == 0, (rc, stderr)
    assert written(out)
    assert "日本語" in stdout
    assert "\\u65e5" not in stdout
