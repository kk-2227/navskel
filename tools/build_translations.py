#!/usr/bin/env python3
import argparse
import ast
import struct
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PO_PATH = ROOT / "locale" / "ru" / "LC_MESSAGES" / "ru.po"
MO_PATH = ROOT / "locale" / "ru" / "LC_MESSAGES" / "navskel.mo"


@dataclass(frozen=True)
class Entry:
    msgid: str
    msgstr: tuple[str, ...]
    msgid_plural: str | None = None
    msgctxt: str | None = None


def _string(token: str) -> str:
    value = ast.literal_eval(token)
    if not isinstance(value, str):
        raise ValueError("PO string expected")
    return value


def load_po(path: Path = PO_PATH) -> list[Entry]:
    entries = []
    current = {}
    target = None

    def finish():
        nonlocal current, target
        if not current:
            return
        if "msgid" not in current or "msgstr" not in current:
            raise ValueError("Incomplete PO entry")
        plural = current.get("msgid_plural")
        translations = current["msgstr"]
        if plural is None and len(translations) != 1:
            raise ValueError("Singular entry must have one translation")
        if plural is not None and len(translations) != 3:
            raise ValueError("Russian plural entry must have three forms")
        entries.append(Entry(
            msgid=current["msgid"],
            msgstr=tuple(translations),
            msgid_plural=plural,
            msgctxt=current.get("msgctxt"),
        ))
        current = {}
        target = None

    for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        try:
            if not line:
                finish()
                continue
            if line.startswith("#"):
                if line.startswith("#~"):
                    raise ValueError("Obsolete entries are not allowed")
                continue
            if line.startswith("msgctxt "):
                finish()
                current["msgctxt"] = _string(line[8:].strip())
                target = "msgctxt"
            elif line.startswith("msgid "):
                if "msgid" in current:
                    finish()
                current["msgid"] = _string(line[6:].strip())
                target = "msgid"
            elif line.startswith("msgid_plural "):
                current["msgid_plural"] = _string(line[13:].strip())
                target = "msgid_plural"
            elif line.startswith("msgstr["):
                end = line.index("]")
                index = int(line[7:end])
                translations = current.setdefault("msgstr", [])
                while len(translations) <= index:
                    translations.append("")
                translations[index] = _string(line[end + 1:].strip())
                target = ("msgstr", index)
            elif line.startswith("msgstr "):
                current["msgstr"] = [_string(line[7:].strip())]
                target = ("msgstr", 0)
            elif line.startswith('"'):
                value = _string(line)
                if isinstance(target, tuple):
                    current[target[0]][target[1]] += value
                elif target is not None:
                    current[target] += value
                else:
                    raise ValueError("Continuation without a field")
            else:
                raise ValueError("Unsupported PO syntax")
        except (SyntaxError, ValueError) as exc:
            raise ValueError(f"{path}:{line_number}: {exc}") from exc
    finish()

    keys = [(entry.msgctxt, entry.msgid) for entry in entries]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate PO entry")
    return entries


def compile_catalog(entries: list[Entry]) -> bytes:
    items = []
    for entry in entries:
        key = entry.msgid
        if entry.msgctxt is not None:
            key = entry.msgctxt + "\x04" + key
        if entry.msgid_plural is not None:
            key += "\x00" + entry.msgid_plural
        value = "\x00".join(entry.msgstr)
        items.append((key.encode("utf-8"), value.encode("utf-8")))
    items.sort(key=lambda item: item[0])

    count = len(items)
    key_offset = 28 + 16 * count
    value_offset = key_offset + sum(len(key) + 1 for key, _value in items)
    key_table = []
    value_table = []
    keys = []
    values = []
    for key, value in items:
        key_table.extend((len(key), key_offset))
        keys.append(key + b"\x00")
        key_offset += len(key) + 1
        value_table.extend((len(value), value_offset))
        values.append(value + b"\x00")
        value_offset += len(value) + 1
    return b"".join((
        struct.pack("<7I", 0x950412DE, 0, count, 28, 28 + 8 * count, 0, 0),
        struct.pack(f"<{len(key_table)}I", *key_table) if key_table else b"",
        struct.pack(f"<{len(value_table)}I", *value_table) if value_table else b"",
        *keys,
        *values,
    ))


def build(po_path: Path = PO_PATH, mo_path: Path = MO_PATH, *, check: bool = False) -> bool:
    compiled = compile_catalog(load_po(po_path))
    if check:
        return mo_path.is_file() and mo_path.read_bytes() == compiled
    mo_path.parent.mkdir(parents=True, exist_ok=True)
    mo_path.write_bytes(compiled)
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if build(check=args.check):
        return 0
    print("Translation catalog is out of date")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
