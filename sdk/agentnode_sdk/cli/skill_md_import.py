"""`agentnode skill import <SKILL.md>`: turn one local SKILL.md into an ANP skill package.

Contract: VERTRAG-SKILL-IMPORT-P1 (v1) with the errata -v2, -v3 (depth limit), -v4 (values
that do not fit their YAML type), -v5 (output that survives any stream encoding), -v6
(showing a key never fails), -v7 (escape form) and -v8 (a target that cannot be listed); a later
version wins over an earlier one. The import is
passive: it reads one file and writes `agentnode.yaml` and `SKILL.md` into a new or
empty directory. It never executes, installs, publishes, opens a network connection,
starts a subprocess, or touches `~/.agentnode`; validation, publishing, installation,
consent and policy stay on their existing paths.

Only the standard library and PyYAML are imported here (contract v2 AK10 e).
"""
from __future__ import annotations

import os
import re
import stat
import sys
import unicodedata
from pathlib import Path

import yaml

MAX_BYTES = 262144  # same per-file limit as the catalog skill import (K1)

_FM_OPEN = re.compile(r"\A---[ \t]*\r?\n")
_FM = re.compile(r"\A---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|\Z)")
_HEADING = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_LEADING_BLANK = re.compile(r"\A\s*\n")

# A placeholder is whatever either renderer treats as one (contract §7).
_P_K1 = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]{0,63})\}\}")
_P_SERVE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")

_PACKAGE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,58}[a-z0-9]$")
_PUBLISHER = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}$")
_PUBLISHER_PLACEHOLDER = "your-publisher-slug"

_MAPPED_KEYS = ("name", "description", "publisher")
_MAX_LISTED_KEYS = 20
_MAX_DEPTH = 64  # frontmatter nesting limit; deeper YAML is refused before it is composed
_MAX_NAME_SHOWN = 64

HINT = "Nur SKILL.md übernommen; im Text referenzierte Dateien (z. B. scripts/) sind nicht Teil des Pakets."


class _Refused(Exception):
    def __init__(self, code: str, text: str):
        super().__init__(code)
        self.code = code
        self.text = text


class _DuplicateKey(Exception):
    pass


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a key appearing twice in one mapping."""


def _construct_unique_mapping(loader, node, deep=False):
    loader.flatten_mapping(node)
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in seen
        except TypeError:
            raise yaml.constructor.ConstructorError(
                None, None, "unhashable mapping key", key_node.start_mark
            ) from None
        if duplicate:
            raise _DuplicateKey()
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


def _say(line: str, stream) -> None:
    """Write one line in the stream's own encoding (contract v5 E1).

    A character the stream cannot encode is written as a backslash escape, so an output
    encoding never turns a written package into rc 1 or a refusal into a traceback."""
    try:
        stream.write(line + "\n")
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        stream.write((line + "\n").encode(encoding, "backslashreplace").decode(encoding))


def _mask(value: object) -> str:
    """A key or placeholder name made safe for a terminal: escaped and bounded."""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = repr(value)
        except Exception:  # noqa: BLE001 - contract v6 E1: e.g. an int beyond Python's digit limit; show the type only
            text = f"<{type(value).__name__}>"
    out = []
    for ch in text:
        if ch.isprintable():
            out.append(ch)
        elif ord(ch) <= 0xFF:
            out.append(f"\\x{ord(ch):02x}")
        else:
            out.append(f"\\u{ord(ch):04x}")
    shown = "".join(out)
    if len(shown) > _MAX_NAME_SHOWN:
        shown = shown[:_MAX_NAME_SHOWN] + "…"
    return shown


def _read_input(file: str) -> str:
    try:
        st = os.stat(file)
    except OSError:
        raise _Refused("input.not_regular_file", "Eingabe ist keine vorhandene reguläre Datei") from None
    if not stat.S_ISREG(st.st_mode):
        raise _Refused("input.not_regular_file", "Eingabe ist keine reguläre Datei")
    try:
        with open(file, "rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
    except OSError:
        raise _Refused("input.not_regular_file", "Eingabe ist nicht lesbar") from None
    if len(raw) > MAX_BYTES:
        raise _Refused("input.too_large", f"Eingabe ist größer als {MAX_BYTES} Bytes")
    if b"\x00" in raw:
        raise _Refused("input.nul_byte", "Eingabe enthält ein NUL-Byte")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _Refused("input.not_utf8", "Eingabe ist kein gültiges UTF-8") from None
    if text.startswith("﻿"):
        text = text[1:]
    return text


def _position(exc: Exception, line_offset: int) -> str:
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    if mark is None:
        return "0:0"
    return f"{mark.line + 1 + line_offset}:{mark.column + 1}"


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    match = _FM.match(text)
    if match is None:
        if _FM_OPEN.match(text):
            raise _Refused("frontmatter.unclosed", "Frontmatter beginnt mit '---', wird aber nicht geschlossen")
        return {}, text
    block = match.group(1)
    too_deep = _Refused("frontmatter.yaml_error", f"Frontmatter ist zu tief verschachtelt (mehr als {_MAX_DEPTH} Ebenen)")
    try:
        depth = 0
        for event in yaml.parse(block, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
                raise _Refused("frontmatter.alias", "YAML-Anker und -Aliase sind nicht erlaubt")
            if isinstance(event, yaml.CollectionStartEvent):
                depth += 1
                if depth > _MAX_DEPTH:
                    raise too_deep
            elif isinstance(event, yaml.CollectionEndEvent):
                depth -= 1
        data = yaml.load(block, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    except _DuplicateKey:
        raise _Refused("frontmatter.duplicate_key", "ein Schlüssel kommt im Frontmatter doppelt vor") from None
    except yaml.YAMLError as exc:
        raise _Refused("frontmatter.yaml_error", f"Frontmatter ist kein gültiges YAML (Zeile:Spalte {_position(exc, 1)})") from None
    except _Refused:
        raise
    except RecursionError:
        raise too_deep from None
    except Exception:  # noqa: BLE001 - contract v4 E1: a value that cannot be built; the exception text holds the value
        raise _Refused("frontmatter.yaml_error", "Frontmatter enthält einen Wert, der nicht zu seinem YAML-Typ passt") from None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise _Refused("frontmatter.not_mapping", "Frontmatter ist keine YAML-Zuordnung")
    for key in _MAPPED_KEYS:
        if key in data and not isinstance(data[key], str):
            raise _Refused("field.not_string", f"Feld '{key}' ist kein Text")
    return data, text[match.end():]


def _normalize_body(body: str) -> str:
    body = _LEADING_BLANK.sub("", body, count=1)
    body = body.rstrip() + "\n"
    if not body.strip():
        raise _Refused("body.empty", "SKILL.md hat keinen Inhalt außer dem Frontmatter")
    return body


def _check_placeholders(body: str) -> None:
    hits: dict[tuple[int, int], str] = {}
    for pattern in (_P_K1, _P_SERVE):
        for m in pattern.finditer(body):
            hits.setdefault(m.span(), m.group(1))
    if hits:
        first = hits[min(hits)]
        raise _Refused(
            "body.placeholder",
            f"ungelöster Platzhalter '{_mask(first)}' ({len(hits)} Treffer); Argumente werden in diesem Import nicht unterstützt",
        )


def _first_paragraph(body: str) -> str:
    for line in body.split("\n"):
        t = line.strip()
        if t and not t.startswith("#") and not t.startswith("---"):
            return t
    return ""


def _slugify(text: str) -> str:
    slug = text.lower().strip()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"[\s-]+", "-", slug)
    slug = re.sub(r"^-|-$", "", slug)
    if len(slug) > 40:
        slug = re.sub(r"-[^-]*$", "", slug[:40])
    return slug


def _map(front: dict, body: str, publisher_opt: str | None) -> tuple[dict, bool]:
    fm_name = front.get("name", "").strip() if "name" in front else ""
    if fm_name:
        name = fm_name
    else:
        m = _HEADING.search(body)
        name = m.group(1).strip() if m else ""
    if not name:
        raise _Refused("name.missing", "kein Name im Frontmatter und keine Überschrift im Text")
    if not 3 <= len(name) <= 100:
        raise _Refused("name.length", "Name muss 3 bis 100 Zeichen lang sein")
    if any(unicodedata.category(ch) == "Cc" for ch in name):
        raise _Refused("name.control_chars", "Name enthält Steuerzeichen")

    fm_desc = front.get("description", "").strip() if "description" in front else ""
    description = " ".join((fm_desc or _first_paragraph(body)).split())
    if not description:
        raise _Refused("summary.missing", "keine Beschreibung im Frontmatter und kein Absatz im Text")
    summary = description
    truncated = False
    if len(summary) < 20:
        raise _Refused("summary.too_short", "Beschreibung ist kürzer als 20 Zeichen")
    if len(summary) > 200:
        summary = summary[:200].rstrip()
        truncated = True

    package_id = _slugify(name)
    if not _PACKAGE_ID.fullmatch(package_id):
        raise _Refused("package_id.invalid", "aus dem Namen entsteht keine gültige Paket-ID")

    in_file = "publisher" in front
    file_pub = front.get("publisher") if in_file else None
    if in_file and not _PUBLISHER.fullmatch(file_pub):
        raise _Refused("publisher.invalid", "Publisher in der Datei hat kein gültiges Format")
    if publisher_opt is not None and not _PUBLISHER.fullmatch(publisher_opt):
        raise _Refused("publisher.invalid", "--publisher hat kein gültiges Format")
    if in_file and publisher_opt is not None and file_pub != publisher_opt:
        raise _Refused("publisher.conflict", "Publisher in der Datei und --publisher widersprechen sich")
    publisher = file_pub if in_file else publisher_opt
    if publisher is None:
        raise _Refused("publisher.missing", "kein Publisher: 'publisher' im Frontmatter oder --publisher angeben")
    if publisher == _PUBLISHER_PLACEHOLDER:
        raise _Refused("publisher.placeholder", "Publisher ist noch der Platzhalter der Vorlage")

    manifest = {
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
    return manifest, truncated


def _prepare_out(out: str) -> tuple[Path, bool]:
    path = Path(out)
    if os.path.lexists(path):
        if os.path.isdir(path):
            try:
                with os.scandir(path) as it:
                    empty = next(it, None) is None
            except OSError:
                # contract v8 E1: a directory that cannot be listed cannot be shown to be empty
                empty = False
            if empty:
                return path, False
        raise _Refused("out.not_empty", "Zielordner existiert und ist nicht leer (oder ist kein Ordner)")
    if not path.parent.is_dir():
        raise _Refused("out.parent_missing", "der übergeordnete Ordner von --out existiert nicht")
    try:
        path.mkdir(exist_ok=False)
    except OSError:
        raise _Refused("out.write_failed", "Zielordner konnte nicht angelegt werden") from None
    return path, True


def _write(path: Path, created_dir: bool, files: list[tuple[str, bytes]]) -> None:
    created: list[Path] = []
    try:
        for name, data in files:
            target = path / name
            fh = open(target, "xb")
            created.append(target)
            with fh:
                fh.write(data)
    except OSError:
        for target in reversed(created):
            try:
                os.remove(target)
            except OSError:
                pass
        if created_dir:
            try:
                os.rmdir(path)
            except OSError:
                pass
        raise _Refused("out.write_failed", "Schreiben fehlgeschlagen; selbst angelegte Dateien wurden entfernt") from None


def run_import(file: str, out: str, publisher: str | None) -> int:
    try:
        text = _read_input(file)
        front, body = _parse_frontmatter(text)
        body = _normalize_body(body)
        _check_placeholders(body)
        manifest, truncated = _map(front, body, publisher)
        manifest_bytes = yaml.safe_dump(
            manifest, sort_keys=False, allow_unicode=True, default_flow_style=False
        ).encode("utf-8")
        out_path, created_dir = _prepare_out(out)
        _write(out_path, created_dir, [("agentnode.yaml", manifest_bytes), ("SKILL.md", body.encode("utf-8"))])
    except _Refused as refused:
        _say(f"skill import: {refused.code}: {refused.text}", sys.stderr)
        return 1

    stdout = sys.stdout
    _say(f"Skill-Paket '{manifest['package_id']}' erzeugt in {out_path}", stdout)
    if truncated:
        _say("Hinweis: summary auf 200 Zeichen gekürzt; description enthält den vollen Text.", stdout)
    unmapped = [k for k in front if k not in _MAPPED_KEYS]
    if unmapped:
        shown = ", ".join(_mask(k) for k in unmapped[:_MAX_LISTED_KEYS])
        more = len(unmapped) - _MAX_LISTED_KEYS
        suffix = f" … und {more} weitere" if more > 0 else ""
        _say(f"Nicht übernommene Frontmatter-Schlüssel: {shown}{suffix}", stdout)
    if "allowed-tools" in front:
        _say("allowed-tools: nicht übernommen, keine Wirkung auf Berechtigungen.", stdout)
    _say(HINT, stdout)
    _say(f"Nächster Schritt: agentnode validate {out_path}", stdout)
    return 0
