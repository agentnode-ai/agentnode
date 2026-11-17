"""Contract tests v2 for `agentnode skill import <SKILL.md>` (P1).

Bound to VERTRAG-SKILL-IMPORT-P1-v2.md (sha256 547956f3..., task #230 /
T-0593): AK10 as observable proof (no client, no network path, no subprocess,
no install/consent/policy path, no state, static import boundary) and the
link cases L1-L5 without any skip. The v1 file test_skill_md_import.py stays
frozen and unchanged. This file is frozen once committed red.
"""
from __future__ import annotations

import ast
import os
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

import httpx
import pytest
import yaml

from agentnode_sdk.cli.main import main

SDK_DIR = Path(__file__).resolve().parents[1]
MODULE_FILE = SDK_DIR / "agentnode_sdk" / "cli" / "skill_md_import.py"

GOOD_DESC = "Helps with PDF documents in a careful way"
GOOD = (
    "---\n"
    "name: PDF Tools\n"
    f"description: {GOOD_DESC}\n"
    "publisher: acme-tools\n"
    "---\n"
    "\n"
    "# PDF Tools\n"
    "\n"
    "Read the document and answer.\n"
)


class Forbidden(AssertionError):
    pass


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
    return {"home": home, "cfg": cfg}


def tree(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def write_src(directory: Path, data: str = GOOD) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    p = directory / "SKILL.md"
    p.write_bytes(data.encode("utf-8"))
    return p


def run(argv, capsys):
    rc = main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def make_dir_link(target: Path, link: Path) -> str:
    """Directory link without any skip: symlink, else (Windows) a junction, else fail."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return "symlink"
    except OSError as first:
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            return "junction"
        pytest.fail(f"cannot create a directory link on this host: {first!r}")


def counting_raiser(counter: dict, key: str):
    def _raise(*a, **kw):
        counter[key] = counter.get(key, 0) + 1
        raise Forbidden(f"{key} reached by skill import")

    return _raise


def ok_import(tmp_path, capsys):
    p = write_src(tmp_path / "src")
    out = tmp_path / "out"
    rc, so, se = run(["skill", "import", str(p), "--out", str(out)], capsys)
    return rc, so, se, out


# ---------------------------------------------------------------- AK10 a) no client
def test_ak10a_no_client_is_constructed(tmp_path, capsys, monkeypatch):
    import agentnode_sdk.async_client as async_client_mod
    import agentnode_sdk.client as client_mod

    calls: dict = {}
    for owner, attr in [
        (client_mod.AgentNode, "AgentNode.__init__"),
        (client_mod.AgentNodeClient, "AgentNodeClient.__init__"),
        (async_client_mod.AsyncAgentNode, "AsyncAgentNode.__init__"),
        (httpx.Client, "httpx.Client.__init__"),
        (httpx.AsyncClient, "httpx.AsyncClient.__init__"),
    ]:
        monkeypatch.setattr(owner, "__init__", counting_raiser(calls, attr))
    rc, so, se, out = ok_import(tmp_path, capsys)
    assert sum(calls.values()) == 0, calls
    assert rc == 0, se


# ---------------------------------------------------------------- AK10 b) no network path
def test_ak10b_no_network_path(tmp_path, capsys, monkeypatch):
    calls: dict = {}
    for owner, attr in [
        (socket, "socket"), (socket, "create_connection"), (socket, "getaddrinfo"),
        (urllib.request, "urlopen"),
        (httpx, "request"), (httpx, "get"), (httpx, "post"),
    ]:
        monkeypatch.setattr(owner, attr, counting_raiser(calls, f"{owner.__name__}.{attr}"))
    rc, so, se, out = ok_import(tmp_path, capsys)
    assert sum(calls.values()) == 0, calls
    assert rc == 0, se


# ---------------------------------------------------------------- AK10 c) no subprocess
def test_ak10c_no_subprocess(tmp_path, capsys, monkeypatch):
    calls: dict = {}
    monkeypatch.setattr(subprocess, "Popen", counting_raiser(calls, "subprocess.Popen"))
    monkeypatch.setattr(os, "system", counting_raiser(calls, "os.system"))
    rc, so, se, out = ok_import(tmp_path, capsys)
    assert sum(calls.values()) == 0, calls
    assert rc == 0, se


# ---------------------------------------------------------------- AK10 d) no install/consent/policy path, no state
def test_ak10d_no_install_consent_policy_path_and_no_state(tmp_path, capsys, monkeypatch, isolated):
    import agentnode_sdk.guard as guard_mod
    import agentnode_sdk.installer as installer_mod
    import agentnode_sdk.policy as policy_mod

    calls: dict = {}
    for mod in (installer_mod, policy_mod, guard_mod):
        for attr, val in list(vars(mod).items()):
            if attr.startswith("__") or not callable(val):
                continue
            if getattr(val, "__module__", None) != mod.__name__:
                continue
            monkeypatch.setattr(mod, attr, counting_raiser(calls, f"{mod.__name__}.{attr}"))
    cfg_paths = [Path(os.environ[k]) for k in ("AGENTNODE_CONFIG", "AGENTNODE_LOCKFILE", "AGENTNODE_CONFIG_DIR")]
    assert not any(p.exists() for p in cfg_paths)
    rc, so, se, out = ok_import(tmp_path, capsys)
    assert sum(calls.values()) == 0, calls
    assert rc == 0, se
    assert not (isolated["home"] / ".agentnode").exists()
    assert not any(p.exists() for p in cfg_paths)


# ---------------------------------------------------------------- AK10 e) static import boundary
def test_ak10e_static_import_boundary():
    assert MODULE_FILE.is_file(), "module agentnode_sdk/cli/skill_md_import.py missing"
    parsed = ast.parse(MODULE_FILE.read_text("utf-8"))
    names = set()
    for node in ast.walk(parsed):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(("." * node.level) + (node.module or ""))
    forbidden = {"subprocess", "socket", "httpx", "requests", "urllib.request", "http.client"}
    assert not names & forbidden, names & forbidden
    assert not any(n.startswith(".") or n.startswith("agentnode_sdk") for n in names), names
    stdlib = set(sys.stdlib_module_names)
    assert all(n.split(".")[0] in stdlib or n == "yaml" for n in names), names


# ---------------------------------------------------------------- AK15 links without skip
def test_l1_out_link_to_non_empty_dir(tmp_path, capsys):
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_text("x")
    link = tmp_path / "out"
    make_dir_link(target, link)
    p = write_src(tmp_path / "src")
    rc, so, se = run(["skill", "import", str(p), "--out", str(link)], capsys)
    assert rc == 1, se
    assert se.startswith("skill import: out.not_empty: "), se
    assert sorted(os.listdir(target)) == ["keep.txt"]
    assert (target / "keep.txt").read_text() == "x"


def test_l2_input_link_to_directory(tmp_path, capsys):
    # v2b (#225, PL option A): the G8 input is a platform device file instead of a
    # directory link, because open() refuses a directory on its own; a device opens.
    import stat as _stat

    device = "NUL" if sys.platform == "win32" else "/dev/null"
    assert _stat.S_ISCHR(os.stat(device).st_mode), device
    before = tree(tmp_path)
    rc, so, se = run(["skill", "import", device, "--out", str(tmp_path / "out")], capsys)
    assert rc == 1, se
    assert se.startswith("skill import: input.not_regular_file: "), se
    assert tree(tmp_path) == before


def test_l3_input_behind_directory_link_is_followed(tmp_path, capsys):
    real = tmp_path / "real"
    write_src(real)
    link = tmp_path / "linked"
    make_dir_link(real, link)
    rc, so, se = run(["skill", "import", str(link / "SKILL.md"), "--out", str(tmp_path / "out")], capsys)
    assert rc == 0, se
    assert sorted(os.listdir(tmp_path / "out")) == ["SKILL.md", "agentnode.yaml"]


def test_l4_out_link_to_empty_dir(tmp_path, capsys):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "out"
    make_dir_link(target, link)
    p = write_src(tmp_path / "src")
    outside_before = sorted(os.listdir(tmp_path))
    rc, so, se = run(["skill", "import", str(p), "--out", str(link)], capsys)
    assert rc == 0, se
    assert sorted(os.listdir(target)) == ["SKILL.md", "agentnode.yaml"]
    assert sorted(os.listdir(tmp_path)) == outside_before
    m = yaml.safe_load((target / "agentnode.yaml").read_text("utf-8"))
    assert m["package_id"] == "pdf-tools"


def test_l5_input_hardlink_is_regular(tmp_path, capsys):
    real = write_src(tmp_path / "src")
    hard = tmp_path / "hard.md"
    os.link(real, hard)
    rc, so, se = run(["skill", "import", str(hard), "--out", str(tmp_path / "out")], capsys)
    assert rc == 0, se
    assert (tmp_path / "out" / "SKILL.md").read_bytes() == b"# PDF Tools\n\nRead the document and answer.\n"


def test_file_symlink_where_allowed_else_replaced_by_l3(tmp_path, capsys):
    """Contract v2 Ä2: a file symlink runs where the host allows it; otherwise the
    contract replaces it explicitly by following a directory link (L3) - no skip."""
    real = write_src(tmp_path / "src")
    link = tmp_path / "link.md"
    try:
        os.symlink(real, link)
        target_arg = link
    except OSError:
        dir_link = tmp_path / "dirlink"
        make_dir_link(real.parent, dir_link)
        target_arg = dir_link / "SKILL.md"
    rc, so, se = run(["skill", "import", str(target_arg), "--out", str(tmp_path / "out")], capsys)
    assert rc == 0, se
