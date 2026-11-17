"""Contract tests v7 for `agentnode skill import` (P1): showing a key never fails, secrets in any case.

Bound to VERTRAG-SKILL-IMPORT-P1-v6.md (erratum, task #246), findings B8 and B10 of the repeated final
review #245: a key that is not a string is shown as its repr, or as `<TypeName>` when that repr cannot be
built, and showing a key never changes the exit code after a successful write. The secret check of v5 is
repeated here without regard to case. Frozen once committed; v1b and v2 to v6 stay unchanged.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from agentnode_sdk.cli.main import main

HEAD = "name: PDF Tools\ndescription: Helps with PDF documents in a careful way\npublisher: acme-tools\n"
BODY = "# PDF Tools\n\nRead the document and answer.\n"
LISTED = "Nicht übernommene Frontmatter-Schlüssel: "

LONG_KEYS = {
    "k1_hex_5000": "? 0x" + "F" * 5000 + "\n: x\n",
    "k2_bin_16000": "? 0b" + "1" * 16000 + "\n: x\n",
}
MARKERS = ["sk-MARK-7Q", "SK-mark-7q", "Sk-MaRk-7Q"]
TYPES = ["int", "float", "bool", "timestamp"]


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


def written(out: Path):
    return out.is_dir() and sorted(p.name for p in out.iterdir()) == ["SKILL.md", "agentnode.yaml"]


@pytest.mark.parametrize("case", sorted(LONG_KEYS))
def test_a_key_whose_text_cannot_be_built_is_shown_as_its_type_and_rc_stays_0(tmp_path, capsys, case):
    rc, cap, out, _ = run_import(tmp_path, capsys, LONG_KEYS[case])
    assert rc == 0, (rc, cap.err[-300:])
    assert written(out)
    listed = [ln for ln in cap.out.splitlines() if ln.startswith(LISTED)]
    assert listed == [LISTED + "<int>"], [ln[:120] for ln in listed]
    assert "Nächster Schritt: agentnode validate" in cap.out
    assert "Traceback" not in cap.err


def test_k3_a_small_integer_key_is_still_shown_as_its_number(tmp_path, capsys):
    rc, cap, out, _ = run_import(tmp_path, capsys, "? 5\n: x\n")
    assert rc == 0, (rc, cap.err[-300:])
    assert written(out)
    listed = [ln for ln in cap.out.splitlines() if ln.startswith(LISTED)]
    assert listed == [LISTED + "5"], listed


@pytest.mark.parametrize("marker", MARKERS)
@pytest.mark.parametrize("typ", TYPES)
def test_m_a_refused_value_shows_its_secret_in_no_case(tmp_path, capsys, typ, marker):
    rc, cap, out, before = run_import(tmp_path, capsys, f"token: !!{typ} {marker}\n")
    lines = [ln for ln in cap.err.splitlines() if ln.strip()]
    assert rc == 1, rc
    assert len(lines) == 1, len(lines)
    assert lines[0].startswith("skill import: frontmatter.yaml_error: "), lines[0][:80]
    assert "mark-7q" not in (cap.out + cap.err).lower(), "secret shown"
    assert not out.exists()
    assert tree(tmp_path) == before
