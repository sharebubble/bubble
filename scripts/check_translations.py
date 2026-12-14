#!/usr/bin/env python3
"""Validate backend and frontend translations.

Checks performed:

* Backend ``django.po`` has no obsolete, fuzzy or untranslated entries, that
  placeholders match between source and translation, and that the catalogue
  covers exactly the strings marked for translation in the source/templates.
* Frontend ``LanguageContext.tsx`` has identical English and German keys, no
  empty values, matching ``{placeholder}`` / ``{{placeholder}}`` names, and
  every translation key referenced in the source exists in both languages.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
PO_FILE = BACKEND / "locale/de/LC_MESSAGES/django.po"
LANGUAGE_FILE = FRONTEND / "src/contexts/LanguageContext.tsx"

# Words that are identical in English and German (proper nouns, loanwords and
# technical terms). Any other untranslated copy is rejected as a lazy translation.
IDENTICAL_FRONTEND_KEYS = {
    "search.price.min",
    "search.price.max",
    "index.sortName",
    "item.name",
    "editItem.status",
    "time.perHour",
    "time.perDay",
    "time.perWeek",
    "bookings.status",
    "itemBookings.status",
    "myItems.status",
    "profile.name",
    "profile.bio",
    "profile.channelRocketchat",
    "profile.channelSignal",
    "profile.channelMatrix",
    "editItem.isbn",
    "editItem.genres",
    "collections.name",
    "collections.slug",
    "collections.detailsTab",
}

IDENTICAL_BACKEND_STRINGS = {
    "Status",
    "Domain",
    "Software",
    "Name",
    "Bubble",
    "RocketChat",
    "Signal",
    "Matrix",
    "E-Mail",
    "Adresse",
    "Telefon",
    "Deutsch",
}

errors: list[str] = []


def error(message: str) -> None:
    errors.append(message)


def extract_js_object(source: str, marker: str) -> str:  # noqa: PLR0912
    """Return the balanced ``{...}`` object literal following *marker*."""
    start = source.index(marker) + len(marker)
    start = source.index("{", start)
    depth = 0
    in_string: str | None = None
    escaped = False
    comment: str | None = None
    i = start
    while i < len(source):
        char = source[i]
        nxt = source[i + 1] if i + 1 < len(source) else ""
        if comment == "line":
            if char == "\n":
                comment = None
        elif comment == "block":
            if char == "*" and nxt == "/":
                comment = None
                i += 1
        elif in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == in_string:
                in_string = None
        elif char == "/" and nxt == "/":
            comment = "line"
            i += 1
        elif char == "/" and nxt == "*":
            comment = "block"
            i += 1
        elif char in ("'", '"'):
            in_string = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start : i + 1]
        i += 1
    message = f"Unclosed object literal after {marker!r}"
    raise ValueError(message)


def load_frontend_translations() -> dict[str, dict[str, str]]:
    source = LANGUAGE_FILE.read_text()
    object_source = extract_js_object(source, "const translations = ")
    node = shutil.which("node")
    if not node:
        message = "node is required to validate frontend translations"
        raise RuntimeError(message)
    script = (
        "const fs = require('fs');"
        "const src = fs.readFileSync(0, 'utf8');"
        "const translations = eval('(' + src + ')');"
        "process.stdout.write(JSON.stringify(translations));"
    )
    result = subprocess.run(  # noqa: S603
        [node, "-e", script],
        input=object_source,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}|\{\s*([A-Za-z0-9_]+)\s*\}")


def frontend_placeholders(value: str) -> list[str]:
    return sorted(a or b for a, b in PLACEHOLDER_RE.findall(value))


def check_frontend() -> None:  # noqa: PLR0912
    translations = load_frontend_translations()
    en = translations["en"]
    de = translations["de"]
    en_keys = set(en)
    de_keys = set(de)

    for key in sorted(en_keys - de_keys):
        error(f"frontend: missing German translation for {key!r}")
    for key in sorted(de_keys - en_keys):
        error(f"frontend: German translation has unknown key {key!r}")

    for key in sorted(en_keys & de_keys):
        for language, dictionary in (("en", en), ("de", de)):
            value = dictionary[key]
            if not isinstance(value, str) or not value.strip():
                error(f"frontend: empty {language} translation for {key!r}")
        if en[key] == de[key] and key not in IDENTICAL_FRONTEND_KEYS:
            error(f"frontend: untranslated (identical to English) value for {key!r}")
        en_placeholders = frontend_placeholders(en[key])
        de_placeholders = frontend_placeholders(de[key])
        if en_placeholders != de_placeholders:
            error(
                f"frontend: placeholder mismatch for {key!r}: "
                f"en={en_placeholders}, de={de_placeholders}"
            )

    namespaces = {key.split(".", 1)[0] for key in en_keys if "." in key}
    dotted_literal = re.compile(r"""(['"])([a-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)\1""")
    static_t_call = re.compile(
        # The two alternatives are disjoint (an escape pair, or one character
        # that is neither a backslash nor the closing quote), so the match
        # can't backtrack exponentially on long runs of backslashes.
        r"""(?<![\w$.])t\(\s*(['"])((?:\\.|(?!\1)[^\\\n])*)\1""",
    )
    template_t_call = re.compile(r"""(?<![\w$.])t\(\s*`([^`$]*)\$\{""")

    for path in sorted((FRONTEND / "src").rglob("*")):
        if path.suffix not in {".ts", ".tsx"} or "services/django" in path.parts:
            continue
        if path == LANGUAGE_FILE:
            continue
        text = path.read_text()
        relative = path.relative_to(ROOT)
        for match in static_t_call.finditer(text):
            key = match.group(2)
            if key not in en_keys or key not in de_keys:
                line = text.count("\n", 0, match.start()) + 1
                error(f"frontend: {relative}:{line}: unknown translation key {key!r}")
        for match in template_t_call.finditer(text):
            prefix = match.group(1)
            if prefix and not any(key.startswith(prefix) for key in en_keys):
                line = text.count("\n", 0, match.start()) + 1
                error(
                    f"frontend: {relative}:{line}: template translation prefix "
                    f"{prefix!r} matches no key"
                )
        for line_number, line in enumerate(text.splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            for match in dotted_literal.finditer(line):
                key = match.group(2)
                if key.split(".", 1)[0] in namespaces and key not in en_keys:
                    error(
                        f"frontend: {relative}:{line_number}: unknown translation "
                        f"key {key!r}"
                    )


def parse_po_string(lines: list[str], start: int) -> tuple[str, int]:
    """Parse a PO string field beginning at *start*; return (value, next index)."""
    first = lines[start].strip()
    quoted = first[first.index('"') :]
    parts = [json.loads(quoted)]
    index = start + 1
    while index < len(lines) and lines[index].lstrip().startswith('"'):
        parts.append(json.loads(lines[index].strip()))
        index += 1
    return "".join(parts), index


def parse_po() -> set[str]:  # noqa: PLR0912
    text = PO_FILE.read_text()
    blocks = re.split(r"\n\s*\n", text)
    msgids: set[str] = set()

    for block in blocks:
        lines = block.splitlines()
        if not lines:
            continue
        if any(line.startswith("#~") for line in lines):
            error(
                f"backend: obsolete translation entries found in "
                f"{PO_FILE.relative_to(ROOT)}"
            )
            continue
        if not any(line.startswith("msgid ") for line in lines):
            continue

        is_fuzzy = any(line.startswith("#,") and "fuzzy" in line for line in lines)
        if is_fuzzy:
            msgid_line = next(line for line in lines if line.startswith("msgid "))
            msgid, _ = parse_po_string([msgid_line], 0)
            error(f"backend: fuzzy translation for {msgid!r}")

        entry_values: dict[str, str] = {}
        i = 0
        while i < len(lines):
            stripped = lines[i].strip()
            for field in ("msgid_plural", "msgid", "msgstr[0]", "msgstr[1]"):
                if stripped.startswith(field + " "):
                    value, i = parse_po_string(lines, i)
                    entry_values[field] = value
                    break
            else:
                if stripped.startswith("msgstr "):
                    value, i = parse_po_string(lines, i)
                    entry_values["msgstr"] = value
                else:
                    i += 1

        msgid = entry_values.get("msgid", "")
        if not msgid:
            continue  # PO header
        msgids.add(msgid)

        if "msgid_plural" in entry_values:
            for plural_field in ("msgstr[0]", "msgstr[1]"):
                if not entry_values.get(plural_field, "").strip():
                    error(
                        f"backend: untranslated plural for {msgid!r} ({plural_field})"
                    )
            source_placeholders = po_placeholders(entry_values["msgid_plural"])
            for plural_field in ("msgstr[0]", "msgstr[1]"):
                if entry_values.get(plural_field):
                    check_po_placeholders(
                        msgid, source_placeholders, entry_values[plural_field]
                    )
        else:
            msgstr = entry_values.get("msgstr", "")
            if not msgstr.strip():
                error(f"backend: untranslated string {msgid!r}")
            else:
                if msgstr == msgid and msgid not in IDENTICAL_BACKEND_STRINGS:
                    error(
                        f"backend: untranslated (identical to English) string {msgid!r}"
                    )
                check_po_placeholders(msgid, po_placeholders(msgid), msgstr)

    return msgids


def po_placeholders(value: str) -> list[str]:
    named = re.findall(r"%\(([^)]+)\)[sdifr]", value)
    braced = re.findall(r"(?<!%){([A-Za-z0-9_]+)}", value)
    bare = re.findall(r"%(?!\()[-+0-9.]*[sdifr]", value)
    return sorted([f"%({name})" for name in named] + braced + ["%"] * len(bare))


def check_po_placeholders(msgid: str, source: list[str], translation: str) -> None:
    translated = po_placeholders(translation)
    if source != translated:
        error(
            f"backend: placeholder mismatch for {msgid!r}: "
            f"source={source}, translation={translated}"
        )


def extract_backend_msgids() -> set[str]:  # noqa: PLR0912
    found: set[str] = set()
    translation_names = {
        "_",
        "gettext",
        "gettext_lazy",
        "gettext_noop",
        "ngettext",
        "pgettext",
    }
    for root_name in ("bubble", "config"):
        for path in (BACKEND / root_name).rglob("*.py"):
            if "migrations" in path.parts:
                continue
            try:
                tree = ast.parse(path.read_text())
            except SyntaxError as exc:
                error(f"backend: could not parse {path.relative_to(ROOT)}: {exc}")
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Name):
                    name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    name = node.func.attr
                else:
                    continue
                if name not in translation_names:
                    continue
                arg_index = 1 if name == "pgettext" else 0
                if len(node.args) <= arg_index:
                    continue
                arg = node.args[arg_index]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    found.add(arg.value)

    for path in (BACKEND / "bubble").rglob("*.html"):
        text = path.read_text()
        for match in re.finditer(r"""\{%\s*trans(?:late)?\s+(["'])(.*?)\1""", text):
            found.add(match.group(2))
        for match in re.finditer(
            r"""\{%\s*blocktrans(?:late)?(?:\s+[^%]*)?%\}(.*?)\{%\s*endblocktrans(?:late)?\s*%\}""",
            text,
            re.S,
        ):
            value = re.sub(r"\{\{\s*([^}\s]+)\s*\}\}", r"%(\1)s", match.group(1))
            found.add(value)
    return found


def check_backend() -> None:
    if not PO_FILE.exists():
        error(f"backend: missing {PO_FILE.relative_to(ROOT)}")
        return
    po_msgids = parse_po()
    source_msgids = extract_backend_msgids()
    for msgid in sorted(source_msgids - po_msgids):
        error(f"backend: missing translation entry for {msgid!r}")
    for msgid in sorted(po_msgids - source_msgids):
        error(f"backend: translation entry not found in source {msgid!r}")


def main() -> int:
    try:
        check_frontend()
    except Exception as exc:  # noqa: BLE001 - report any parsing dependency issue
        error(f"frontend: check failed: {exc}")
    try:
        check_backend()
    except Exception as exc:  # noqa: BLE001
        error(f"backend: check failed: {exc}")

    if errors:
        sys.stderr.write(f"Translation check failed with {len(errors)} issue(s):\n")
        for message in errors:
            sys.stderr.write(f"  - {message}\n")
        return 1
    sys.stdout.write("Translation check passed.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
