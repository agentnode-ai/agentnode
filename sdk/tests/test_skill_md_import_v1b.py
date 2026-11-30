"""Contract tests for `agentnode skill import <SKILL.md>` (P1).

Bound to the frozen contract VERTRAG-SKILL-IMPORT-P1.md (sha256 825d3a41...,
task #223 / T-0591) and the conditions A1-A14 of review T-0590. This file is
frozen once committed red; additions go into a new file.
"""
from __future__ import annotations

import ast
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agentnode_sdk.cli.main import main

SDK_DIR = Path(__file__).resolve().parents[1]
MODULE_FILE = SDK_DIR / "agentnode_sdk" / "cli" / "skill_md_import.py"
MAX = 262144
HINT = "Nur SKILL.md übernommen; im Text referenzierte Dateien (z. B. scripts/) sind nicht Teil des Pakets."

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


def golden(name="PDF Tools", package_id="pdf-tools", publisher="acme-tools",
           summary=GOOD_DESC, description=GOOD_DESC):
    return {
        "manifest_version": "0.3",
        "package_id": package_id,
        "package_type": "skill",
        "name": name,
        "publisher": publisher,
        "version": "1.0.0",
        "summary": summary,
        "description": description,
        "runtime": "none",
        "install_mode": "prompt_only",
        "hosting_type": "agentnode_hosted",
        "capabilities": {
            "tools": [],
            "resources": [],
            "prompts": [
                {"name": "main", "description": summary, "template": "SKILL.md", "arguments": []}
            ],
        },
        "tags": [],
        "categories": [],
        "compatibility": {"frameworks": ["generic"]},
        "permissions": {
            "network": {"level": "none", "allowed_domains": []},
            "filesystem": {"level": "none"},
            "code_execution": {"level": "none"},
            "data_access": {"level": "input_only"},
            "user_approval": {"required": "never"},
            "external_integrations": [],
        },
    }


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("AGENTNODE_CONFIG", str(cfg / "config.json"))
    monkeypatch.setenv("AGENTNODE_LOCKFILE", str(cfg / "agentnode.lock"))
    monkeypatch.setenv("AGENTNODE_CONFIG_DIR", str(cfg))
    return home


def tree(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def src(tmp_path, data, name="SKILL.md"):
    d = tmp_path / "src"
    d.mkdir(exist_ok=True)
    p = d / name
    p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return p


def run(argv, capsys):
    rc = main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def do_import(tmp_path, capsys, data, *extra, out_name="out"):
    p = src(tmp_path, data)
    out = tmp_path / out_name
    rc, so, se = run(["skill", "import", str(p), "--out", str(out), *extra], capsys)
    return rc, so, se, out


def assert_rejected(tmp_path, capsys, data, code, *extra):
    # v1b erratum (#225, PL option B): create the source file first, then take the
    # "before" listing; v1 took it before do_import created the source file.
    p = src(tmp_path, data)
    out = tmp_path / "out"
    before = tree(tmp_path)
    rc, so, se = run(["skill", "import", str(p), "--out", str(out), *extra], capsys)
    assert rc == 1, (rc, so, se)
    lines = [ln for ln in se.splitlines() if ln.strip()]
    assert len(lines) == 1, se
    assert lines[0].startswith(f"skill import: {code}: "), se
    assert "Traceback" not in se
    assert not out.exists()
    assert tree(tmp_path) == before
    return so, se


def fm(**fields):
    lines = ["---"] + [f"{k}: {v}" for k, v in fields.items()] + ["---", "", "# Title", "", "Body text.", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- AK1 / A14
class TestSuccess:
    def test_golden_manifest_and_validate(self, tmp_path, capsys):
        rc, so, se, out = do_import(tmp_path, capsys, GOOD)
        assert rc == 0, se
        assert sorted(os.listdir(out)) == ["SKILL.md", "agentnode.yaml"]
        manifest = yaml.safe_load((out / "agentnode.yaml").read_bytes().decode("utf-8"))
        assert manifest == golden()
        assert list(manifest) == list(golden())
        from agentnode_sdk.cli.validate import validate_package_dir
        res = validate_package_dir(out)
        assert not res.has_errors, [(c.label, c.detail) for c in res.checks if not c.passed]
        assert "pdf-tools" in so
        assert HINT in so
        assert "agentnode validate" in so

    def test_existing_empty_out_dir_is_used(self, tmp_path, capsys):
        (tmp_path / "out").mkdir()
        rc, so, se, out = do_import(tmp_path, capsys, GOOD)
        assert rc == 0, se
        assert sorted(os.listdir(out)) == ["SKILL.md", "agentnode.yaml"]

    def test_publisher_from_option(self, tmp_path, capsys):
        rc, so, se, out = do_import(tmp_path, capsys, GOOD.replace("publisher: acme-tools\n", ""),
                                    "--publisher", "acme-tools")
        assert rc == 0, se
        assert yaml.safe_load((out / "agentnode.yaml").read_text("utf-8"))["publisher"] == "acme-tools"

    def test_no_frontmatter_uses_heading_and_paragraph(self, tmp_path, capsys):
        data = "# Contract Reviewer\n\nReviews contracts and lists the risky clauses.\n"
        rc, so, se, out = do_import(tmp_path, capsys, data, "--publisher", "acme-tools")
        assert rc == 0, se
        m = yaml.safe_load((out / "agentnode.yaml").read_text("utf-8"))
        assert m["name"] == "Contract Reviewer"
        assert m["package_id"] == "contract-reviewer"
        assert m["summary"] == "Reviews contracts and lists the risky clauses."

    def test_long_description_truncates_summary_only(self, tmp_path, capsys):
        desc = ("word " * 60).strip()
        rc, so, se, out = do_import(tmp_path, capsys, fm(name="Long Skill", description=desc, publisher="acme-tools"))
        assert rc == 0, se
        m = yaml.safe_load((out / "agentnode.yaml").read_text("utf-8"))
        assert m["summary"] == desc[:200].rstrip()
        assert m["description"] == desc
        assert m["capabilities"]["prompts"][0]["description"] == m["summary"]
        assert "200" in so

    def test_description_whitespace_is_normalized(self, tmp_path, capsys):
        data = fm(name="Spacey", description='"A  description\\twith   odd   spacing inside"', publisher="acme-tools")
        rc, so, se, out = do_import(tmp_path, capsys, data)
        assert rc == 0, se
        m = yaml.safe_load((out / "agentnode.yaml").read_text("utf-8"))
        assert m["description"] == "A description with odd spacing inside"
        assert m["summary"] == "A description with odd spacing inside"


# ---------------------------------------------------------------- AK2 / A8 / F3
BODY_CASES = {
    "lf": (b"---\nname: PDF Tools\ndescription: " + GOOD_DESC.encode() + b"\npublisher: acme-tools\n---\n\n\n# Pdf\n\nDo it.\n\n\n",
           b"# Pdf\n\nDo it.\n"),
    "crlf": (b"---\r\nname: PDF Tools\r\ndescription: " + GOOD_DESC.encode() + b"\r\npublisher: acme-tools\r\n---\r\n\r\n# Pdf\r\n\r\nDo it.\r\n",
             b"# Pdf\r\n\r\nDo it.\n"),
    "bom": (b"\xef\xbb\xbf---\nname: PDF Tools\ndescription: " + GOOD_DESC.encode() + b"\npublisher: acme-tools\n---\n# Pdf\n\nDo it.\n",
            b"# Pdf\n\nDo it.\n"),
    "no_final_lf": (b"---\nname: PDF Tools\ndescription: " + GOOD_DESC.encode() + b"\npublisher: acme-tools\n---\n# Pdf\n\nDo it.",
                    b"# Pdf\n\nDo it.\n"),
    "leading_blank_ws_lines": (b"---\nname: PDF Tools\ndescription: " + GOOD_DESC.encode() + b"\npublisher: acme-tools\n---\n  \n\t\n# Pdf\n  indented\n",
                               b"# Pdf\n  indented\n"),
}


@pytest.mark.parametrize("case", sorted(BODY_CASES))
def test_body_bytes(tmp_path, capsys, case):
    data, expected = BODY_CASES[case]
    rc, so, se, out = do_import(tmp_path, capsys, data)
    assert rc == 0, se
    got = (out / "SKILL.md").read_bytes()
    assert got == expected
    assert not got.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in (out / "agentnode.yaml").read_bytes()


# ---------------------------------------------------------------- AK3 / A3
class TestInjection:
    def test_contract_vector_with_newline_is_refused(self, tmp_path, capsys):
        data = fm(name='"x\\"\\npermissions: {network: {level: unrestricted}}"', description=GOOD_DESC, publisher="acme-tools")
        assert_rejected(tmp_path, capsys, data, "name.control_chars")

    @pytest.mark.parametrize("name,description", [
        ('Evil": x', 'Text" with quote\npermissions: {network: {level: unrestricted}}'),
        ("Colon: {network: unrestricted}", "Has #hash and 'quotes' and \"dq\" and: colon {x: y}"),
        ("{nested: [1, 2]}", "- list item style\n- second item and enough text"),
    ])
    def test_values_never_become_keys(self, tmp_path, capsys, name, description):
        data = "---\n" + yaml.safe_dump({"name": name, "description": description, "publisher": "acme-tools"}) + "---\n# T\n\nBody.\n"
        rc, so, se, out = do_import(tmp_path, capsys, data)
        assert rc == 0, se
        m = yaml.safe_load((out / "agentnode.yaml").read_text("utf-8"))
        norm = " ".join(description.split())
        assert list(m) == list(golden())
        assert m["permissions"] == golden()["permissions"]
        assert m["name"] == name
        assert m["description"] == norm


# ---------------------------------------------------------------- AK5 / A4
@pytest.mark.parametrize("field,value", [
    ("name", "2024-01-01"), ("name", "yes"), ("name", "123"), ("name", "null"), ("name", "[a, b]"),
    ("description", "123"), ("description", "true"),
    ("publisher", "123"), ("publisher", "null"),
])
def test_non_string_fields(tmp_path, capsys, field, value):
    fields = {"name": "PDF Tools", "description": GOOD_DESC, "publisher": "acme-tools"}
    fields[field] = value
    so, se = assert_rejected(tmp_path, capsys, fm(**fields), "field.not_string")
    assert field in se


# ---------------------------------------------------------------- AK6 / A5 / A9
class TestYaml:
    def test_anchor_alias(self, tmp_path, capsys):
        data = "---\nname: &a PDF Tools\ndescription: " + GOOD_DESC + "\npublisher: acme-tools\nother: *a\n---\n# T\n\nB.\n"
        assert_rejected(tmp_path, capsys, data, "frontmatter.alias")

    def test_anchor_without_alias(self, tmp_path, capsys):
        data = "---\nname: PDF Tools\ndescription: " + GOOD_DESC + "\npublisher: acme-tools\nx: &a 1\n---\n# T\n\nB.\n"
        assert_rejected(tmp_path, capsys, data, "frontmatter.alias")

    def test_duplicate_key(self, tmp_path, capsys):
        data = "---\nname: PDF Tools\nname: Other Name\ndescription: " + GOOD_DESC + "\npublisher: acme-tools\n---\n# T\n\nB.\n"
        assert_rejected(tmp_path, capsys, data, "frontmatter.duplicate_key")

    def test_nested_duplicate_key(self, tmp_path, capsys):
        data = "---\nname: PDF Tools\ndescription: " + GOOD_DESC + "\npublisher: acme-tools\nmetadata:\n  a: 1\n  a: 2\n---\n# T\n\nB.\n"
        assert_rejected(tmp_path, capsys, data, "frontmatter.duplicate_key")

    def test_yaml_error_shows_position_not_value(self, tmp_path, capsys):
        secret = "SUPERSECRET-VALUE-4711"
        data = f"---\ntoken: {secret}\nname: [unclosed {secret}\n---\n# T\n\nB.\n"
        so, se = assert_rejected(tmp_path, capsys, data, "frontmatter.yaml_error")
        assert secret not in se and secret not in so
        assert re.search(r"\d+:\d+", se)

    def test_python_tag_rejected(self, tmp_path, capsys):
        data = "---\nname: !!python/object/apply:os.system ['echo hi']\n---\n# T\n\nB.\n"
        assert_rejected(tmp_path, capsys, data, "frontmatter.yaml_error")

    def test_not_mapping(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, "---\n- a\n- b\n---\n# T\n\nB.\n", "frontmatter.not_mapping")

    def test_unclosed(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, "---\nname: PDF Tools\n# T\n\nBody.\n", "frontmatter.unclosed")

    def test_empty_block_is_unclosed(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, "---\n---\n# T\n\nBody.\n", "frontmatter.unclosed")

    def test_unmapped_keys_are_named_masked_without_values(self, tmp_path, capsys):
        data = ("---\nname: PDF Tools\ndescription: " + GOOD_DESC + "\npublisher: acme-tools\n"
                "license: SECRET-LICENSE-VALUE\n\"evil\\e[31mkey\": v\nallowed-tools: [Bash, Read]\n---\n# T\n\nB.\n")
        rc, so, se, out = do_import(tmp_path, capsys, data)
        assert rc == 0, se
        assert "license" in so
        assert "SECRET-LICENSE-VALUE" not in so + se
        assert "\x1b" not in so + se
        assert "allowed-tools" in so
        assert "Bash" not in so
        m = yaml.safe_load((out / "agentnode.yaml").read_text("utf-8"))
        assert m["permissions"] == golden()["permissions"]

    def test_many_unmapped_keys_are_capped(self, tmp_path, capsys):
        extra = "".join(f"k{i:02d}: v\n" for i in range(30))
        data = "---\nname: PDF Tools\ndescription: " + GOOD_DESC + "\npublisher: acme-tools\n" + extra + "---\n# T\n\nB.\n"
        rc, so, se, out = do_import(tmp_path, capsys, data)
        assert rc == 0, se
        assert "k00" in so and "k29" not in so
        assert "10" in so


# ---------------------------------------------------------------- AK4 / A6 input
class TestInput:
    def test_directory(self, tmp_path, capsys):
        d = tmp_path / "srcdir"
        d.mkdir()
        before = tree(tmp_path)
        rc, so, se = run(["skill", "import", str(d), "--out", str(tmp_path / "out")], capsys)
        assert rc == 1 and se.startswith("skill import: input.not_regular_file: ")
        assert tree(tmp_path) == before

    def test_missing_file(self, tmp_path, capsys):
        rc, so, se = run(["skill", "import", str(tmp_path / "nope.md"), "--out", str(tmp_path / "out")], capsys)
        assert rc == 1 and se.startswith("skill import: input.not_regular_file: ")
        assert not (tmp_path / "out").exists()

    def test_too_large(self, tmp_path, capsys):
        data = GOOD.encode() + b"a" * (MAX + 1 - len(GOOD.encode()))
        assert len(data) == MAX + 1
        assert_rejected(tmp_path, capsys, data, "input.too_large")

    def test_exactly_max_is_accepted(self, tmp_path, capsys):
        data = GOOD.encode() + b"a" * (MAX - len(GOOD.encode()))
        assert len(data) == MAX
        rc, so, se, out = do_import(tmp_path, capsys, data)
        assert rc == 0, se

    def test_nul_byte(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, GOOD.encode() + b"\x00x\n", "input.nul_byte")

    def test_not_utf8(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, GOOD.encode() + b"\xff\xfe\n", "input.not_utf8")

    def test_input_with_dotdot_path_is_the_persons_choice(self, tmp_path, capsys):
        p = src(tmp_path, GOOD)
        weird = tmp_path / "src" / ".." / "src" / p.name
        rc, so, se = run(["skill", "import", str(weird), "--out", str(tmp_path / "out")], capsys)
        assert rc == 0, se

    def test_symlink_to_file_is_followed_and_to_dir_refused(self, tmp_path, capsys):
        p = src(tmp_path, GOOD)
        link = tmp_path / "link.md"
        dlink = tmp_path / "dlink"
        try:
            os.symlink(p, link)
            os.symlink(tmp_path / "src", dlink, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks not creatable on this host: {exc!r}")
        rc, so, se = run(["skill", "import", str(link), "--out", str(tmp_path / "out")], capsys)
        assert rc == 0, se
        rc, so, se = run(["skill", "import", str(dlink), "--out", str(tmp_path / "out2")], capsys)
        assert rc == 1 and se.startswith("skill import: input.not_regular_file: ")


# ---------------------------------------------------------------- AK4 metadata
class TestMetadata:
    def test_name_missing(self, tmp_path, capsys):
        data = "---\ndescription: " + GOOD_DESC + "\npublisher: acme-tools\n---\nNo heading here, only text.\n"
        assert_rejected(tmp_path, capsys, data, "name.missing")

    @pytest.mark.parametrize("name", ["ab", "x" * 101, '"  ab  "'])
    def test_name_length(self, tmp_path, capsys, name):
        assert_rejected(tmp_path, capsys, fm(name=name, description=GOOD_DESC, publisher="acme-tools"), "name.length")

    def test_name_control_chars(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, fm(name='"Abc\\x07def"', description=GOOD_DESC, publisher="acme-tools"),
                        "name.control_chars")

    def test_summary_missing(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, "---\nname: PDF Tools\npublisher: acme-tools\n---\n# Only Heading\n",
                        "summary.missing")

    def test_summary_too_short(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, fm(name="PDF Tools", description="Too short", publisher="acme-tools"),
                        "summary.too_short")

    @pytest.mark.parametrize("name", ["!!!", "--X--", "ÄÖÜ ß"])
    def test_package_id_invalid(self, tmp_path, capsys, name):
        assert_rejected(tmp_path, capsys, fm(name=f'"{name}"', description=GOOD_DESC, publisher="acme-tools"),
                        "package_id.invalid")

    @pytest.mark.parametrize("name,expected", [
        ("PDF Tools", "pdf-tools"),
        ("  Ünïcode  Skill ", "ncode-skill"),
        (("word " * 9).strip(), "word-word-word-word-word-word-word-word"),
        ("A_B c--d", "ab-c-d"),
    ])
    def test_slug_parity(self, tmp_path, capsys, name, expected):
        rc, so, se, out = do_import(tmp_path, capsys, fm(name=f'"{name}"', description=GOOD_DESC, publisher="acme-tools"))
        assert rc == 0, se
        assert yaml.safe_load((out / "agentnode.yaml").read_text("utf-8"))["package_id"] == expected

    def test_body_empty(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, "---\nname: PDF Tools\ndescription: " + GOOD_DESC + "\npublisher: acme-tools\n---\n \n\n",
                        "body.empty")

    def test_whitespace_only_file(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, "  \n\n", "body.empty", "--publisher", "acme-tools")


# ---------------------------------------------------------------- AK7 / A2
PLACEHOLDER_CASES = [
    ("{{topic}}", True), ("{{ topic }}", True), ("{{1x}}", True), ("{{" + "a" * 70 + "}}", True),
    ("{{{{x}}}}", True), ("```\n{{x}}\n```", True),
    ("{{ }}", False), ("{{a-b}}", False), ("{x}", False), ("{{ abc", False),
]


@pytest.mark.parametrize("snippet,refused", PLACEHOLDER_CASES, ids=[repr(c[0])[:24] for c in PLACEHOLDER_CASES])
def test_placeholders(tmp_path, capsys, snippet, refused):
    data = GOOD + "\n" + snippet + "\n"
    if refused:
        assert_rejected(tmp_path, capsys, data, "body.placeholder")
    else:
        rc, so, se, out = do_import(tmp_path, capsys, data)
        assert rc == 0, se


def test_placeholder_message_masks_name(tmp_path, capsys):
    so, se = assert_rejected(tmp_path, capsys, GOOD + "\n{{topic}} and {{other}}\n", "body.placeholder")
    assert "topic" in se and "2" in se


# ---------------------------------------------------------------- AK8 / A1 publisher
class TestPublisher:
    BASE = {"name": "PDF Tools", "description": GOOD_DESC}

    def data(self, pub=None):
        f = dict(self.BASE)
        if pub is not None:
            f["publisher"] = pub
        return fm(**f)

    def test_both_equal(self, tmp_path, capsys):
        rc, so, se, out = do_import(tmp_path, capsys, self.data("acme-tools"), "--publisher", "acme-tools")
        assert rc == 0, se

    def test_conflict(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, self.data("acme-tools"), "publisher.conflict", "--publisher", "other-pub")

    def test_conflict_is_exact_not_normalized(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, self.data("acme-tools"), "publisher.invalid", "--publisher", "ACME-tools")

    def test_missing(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, self.data(), "publisher.missing")

    @pytest.mark.parametrize("bad", ["Bad_Pub", "ab", "-acme", "a" * 41, '"acme tools"'])
    def test_invalid_in_file(self, tmp_path, capsys, bad):
        assert_rejected(tmp_path, capsys, self.data(bad), "publisher.invalid")

    def test_invalid_in_file_not_overridden_by_valid_option(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, self.data("Bad_Pub"), "publisher.invalid", "--publisher", "acme-tools")

    @pytest.mark.parametrize("bad", ["AB", "x", "acme_tools"])
    def test_invalid_option(self, tmp_path, capsys, bad):
        assert_rejected(tmp_path, capsys, self.data(), "publisher.invalid", "--publisher", bad)

    def test_placeholder_slug_from_file(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, self.data("your-publisher-slug"), "publisher.placeholder")

    def test_placeholder_slug_from_option(self, tmp_path, capsys):
        assert_rejected(tmp_path, capsys, self.data(), "publisher.placeholder", "--publisher", "your-publisher-slug")

    def test_author_is_not_a_publisher(self, tmp_path, capsys):
        data = "---\nname: PDF Tools\ndescription: " + GOOD_DESC + "\nauthor: acme-tools\nmetadata:\n  publisher: acme-tools\n---\n# T\n\nB.\n"
        assert_rejected(tmp_path, capsys, data, "publisher.missing")


# ---------------------------------------------------------------- AK4 / A7 output, repetition
class TestOutput:
    def test_parent_missing(self, tmp_path, capsys):
        p = src(tmp_path, GOOD)
        before = tree(tmp_path)
        rc, so, se = run(["skill", "import", str(p), "--out", str(tmp_path / "missing" / "child")], capsys)
        assert rc == 1 and se.startswith("skill import: out.parent_missing: ")
        assert tree(tmp_path) == before

    def test_out_not_empty(self, tmp_path, capsys):
        out = tmp_path / "out"
        out.mkdir()
        (out / "keep.txt").write_text("x")
        p = src(tmp_path, GOOD)
        before = tree(tmp_path)
        rc, so, se = run(["skill", "import", str(p), "--out", str(out)], capsys)
        assert rc == 1 and se.startswith("skill import: out.not_empty: ")
        assert tree(tmp_path) == before
        assert (out / "keep.txt").read_text() == "x"

    def test_out_is_a_file(self, tmp_path, capsys):
        out = tmp_path / "out"
        out.write_text("x")
        p = src(tmp_path, GOOD)
        rc, so, se = run(["skill", "import", str(p), "--out", str(out)], capsys)
        assert rc == 1 and se.startswith("skill import: out.not_empty: ")
        assert out.read_text() == "x"

    def test_out_is_source_dir(self, tmp_path, capsys):
        p = src(tmp_path, GOOD)
        before = tree(tmp_path)
        rc, so, se = run(["skill", "import", str(p), "--out", str(p.parent)], capsys)
        assert rc == 1 and se.startswith("skill import: out.not_empty: ")
        assert tree(tmp_path) == before

    def test_dotdot_out_resolving_to_non_empty_dir(self, tmp_path, capsys):
        p = src(tmp_path, GOOD)
        before = tree(tmp_path)
        rc, so, se = run(["skill", "import", str(p), "--out", str(tmp_path / "src" / ".." / "src")], capsys)
        assert rc == 1 and se.startswith("skill import: out.not_empty: ")
        assert tree(tmp_path) == before

    def test_repeat_import_is_refused_and_keeps_first_result(self, tmp_path, capsys):
        rc, so, se, out = do_import(tmp_path, capsys, GOOD)
        assert rc == 0, se
        first = {n: (out / n).read_bytes() for n in os.listdir(out)}
        rc, so, se = run(["skill", "import", str(tmp_path / "src" / "SKILL.md"), "--out", str(out)], capsys)
        assert rc == 1 and se.startswith("skill import: out.not_empty: ")
        assert {n: (out / n).read_bytes() for n in os.listdir(out)} == first

    def test_validation_happens_before_anything_is_created(self, tmp_path, capsys):
        p = src(tmp_path, fm(name="PDF Tools", description=GOOD_DESC, publisher="acme-tools"))
        before = tree(tmp_path)
        rc, so, se = run(["skill", "import", str(p), "--out", str(tmp_path / "out"), "--publisher", "other-pub"], capsys)
        assert rc == 1 and se.startswith("skill import: publisher.conflict: ")
        assert tree(tmp_path) == before

    def test_symlink_out_to_non_empty_dir(self, tmp_path, capsys):
        target = tmp_path / "target"
        target.mkdir()
        (target / "x.txt").write_text("x")
        link = tmp_path / "out"
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks not creatable on this host: {exc!r}")
        p = src(tmp_path, GOOD)
        rc, so, se = run(["skill", "import", str(p), "--out", str(link)], capsys)
        assert rc == 1 and se.startswith("skill import: out.not_empty: ")
        assert sorted(os.listdir(target)) == ["x.txt"]

    @pytest.mark.parametrize("pre_create", [False, True])
    def test_write_failure_removes_only_own_files(self, tmp_path, capsys, monkeypatch, pre_create):
        import builtins
        import importlib
        mod = importlib.import_module("agentnode_sdk.cli.skill_md_import")
        real_open = builtins.open

        def failing_open(path, mode="r", *a, **kw):
            if "x" in mode and str(path).endswith("SKILL.md"):
                raise OSError("disk full (test)")
            return real_open(path, mode, *a, **kw)

        monkeypatch.setattr(mod, "open", failing_open, raising=False)
        out = tmp_path / "out"
        if pre_create:
            out.mkdir()
        p = src(tmp_path, GOOD)
        before = tree(tmp_path)
        rc, so, se = run(["skill", "import", str(p), "--out", str(out)], capsys)
        assert rc == 1 and se.startswith("skill import: out.write_failed: ")
        assert tree(tmp_path) == before


# ---------------------------------------------------------------- AK9 / A10
def test_only_skill_md_is_taken(tmp_path, capsys):
    p = src(tmp_path, "---\nname: PDF Tools\ndescription: " + GOOD_DESC + "\npublisher: acme-tools\nallowed-tools: [Bash]\n---\n# T\n\nRun scripts/run.py.\n")
    (p.parent / "scripts").mkdir()
    (p.parent / "scripts" / "run.py").write_text("print('x')\n")
    (p.parent / "reference.md").write_text("ref\n")
    out = tmp_path / "out"
    rc, so, se = run(["skill", "import", str(p), "--out", str(out)], capsys)
    assert rc == 0, se
    assert tree(out) == ["SKILL.md", "agentnode.yaml"]
    assert HINT in so
    assert "allowed-tools" in so
    m = yaml.safe_load((out / "agentnode.yaml").read_text("utf-8"))
    assert m["permissions"] == golden()["permissions"]


# ---------------------------------------------------------------- AK10 / A11 / §11 consent + policy
class TestNoSideEffects:
    def test_no_network_no_subprocess(self, tmp_path, capsys, monkeypatch):
        def boom(*a, **kw):
            raise AssertionError("network or subprocess used by skill import")

        monkeypatch.setattr(socket, "socket", boom)
        monkeypatch.setattr(socket, "create_connection", boom)
        monkeypatch.setattr(subprocess, "Popen", boom)
        rc, so, se, out = do_import(tmp_path, capsys, GOOD)
        assert rc == 0, se

    def test_no_state_written(self, tmp_path, capsys, isolated):
        rc, so, se, out = do_import(tmp_path, capsys, GOOD)
        assert rc == 0, se
        assert not (isolated / ".agentnode").exists()
        assert not (tmp_path / "cfg").exists()

    def test_install_consent_and_policy_paths_are_not_called(self, tmp_path, capsys, monkeypatch):
        import agentnode_sdk.client as client_mod
        import agentnode_sdk.guard as guard_mod
        import agentnode_sdk.installer as installer_mod
        import agentnode_sdk.policy as policy_mod

        def boom(*a, **kw):
            raise AssertionError("install/consent/policy path used by skill import")

        for mod in (installer_mod, policy_mod, guard_mod, client_mod):
            for attr, val in list(vars(mod).items()):
                if callable(val) and getattr(val, "__module__", None) == mod.__name__ and not attr.startswith("__"):
                    monkeypatch.setattr(mod, attr, boom)
        rc, so, se, out = do_import(tmp_path, capsys, GOOD)
        assert rc == 0, se

    def test_module_imports_only_stdlib_and_yaml(self):
        assert MODULE_FILE.is_file(), "module agentnode_sdk/cli/skill_md_import.py missing"
        tree_ = ast.parse(MODULE_FILE.read_text("utf-8"))
        names = set()
        for node in ast.walk(tree_):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(("." * node.level) + (node.module or ""))
        forbidden = {"subprocess", "socket", "httpx", "requests", "urllib.request", "http.client",
                     "agentnode_sdk.client", "agentnode_sdk.installer", "agentnode_sdk.policy", "agentnode_sdk.guard"}
        assert not names & forbidden, names & forbidden
        assert not any(n.startswith(".") or n.startswith("agentnode_sdk") for n in names), names
        assert "yaml" in names


# ---------------------------------------------------------------- AK11 / A13 dispatch, AK12 parser
class TestCli:
    def test_import_never_falls_back_to_list(self, tmp_path, capsys, monkeypatch):
        from agentnode_sdk.cli import commands

        def boom(*a, **kw):
            raise AssertionError("cmd_skill_list called")

        monkeypatch.setattr(commands, "cmd_skill_list", boom)
        rc, so, se, out = do_import(tmp_path, capsys, GOOD)
        assert rc == 0, se

    def test_skill_without_action_still_lists(self, monkeypatch, capsys):
        from agentnode_sdk.cli import commands
        calls = []
        monkeypatch.setattr(commands, "cmd_skill_list", lambda *a, **kw: calls.append(1) or 0)
        assert main(["skill"]) == 0
        assert main(["skill", "list"]) == 0
        assert calls == [1, 1]

    def test_out_is_required(self, tmp_path, capsys):
        p = src(tmp_path, GOOD)
        with pytest.raises(SystemExit) as exc:
            main(["skill", "import", str(p)])
        assert exc.value.code == 2
        assert "--out" in capsys.readouterr().err

    @pytest.mark.parametrize("flag", [["--arg", "topic=x"], ["--force"]])
    def test_no_arg_or_force_option(self, tmp_path, capsys, flag):
        p = src(tmp_path, GOOD)
        with pytest.raises(SystemExit) as exc:
            main(["skill", "import", str(p), "--out", str(tmp_path / "out"), *flag])
        assert exc.value.code == 2
        assert "unrecognized arguments" in capsys.readouterr().err
        assert not (tmp_path / "out").exists()

    def test_help(self, capsys):
        with pytest.raises(SystemExit) as exc:
            main(["skill", "import", "-h"])
        assert exc.value.code == 0
        text = capsys.readouterr().out
        assert "--out" in text and "--publisher" in text and "--arg" not in text

    def test_skill_group_help_unchanged_for_existing_actions(self, capsys):
        with pytest.raises(SystemExit):
            main(["skill", "show", "-h"])
        text = capsys.readouterr().out
        assert "--render" in text and "--raw" in text
