import stat
from typing import TYPE_CHECKING
import unicodedata

from navskel.sftp_backend import ParamikoDirectory
from navskel.sftp import SftpEntry, SftpEntryKind

if TYPE_CHECKING:
    from navskel.sftp_backend import RemoteAttributes

_BIDI_CLASSES = {"LRE", "RLE", "PDF", "LRO", "RLO", "RLI", "LRI", "FSI", "PDI"}


def _escape_character(character: str) -> str:
    codepoint = ord(character)
    if character == "\\":
        return "\\\\"
    if unicodedata.category(character) == "Cc" \
            or unicodedata.bidirectional(character) in _BIDI_CLASSES:
        if codepoint <= 0xff:
            return f"\\x{codepoint:02x}"
        if codepoint <= 0xffff:
            return f"\\u{codepoint:04x}"
        return f"\\U{codepoint:08x}"
    return character


def safe_display_name(raw_filename: bytes) -> str:
    decoded = raw_filename.decode("utf-8", errors="backslashreplace")
    return "".join(_escape_character(character) for character in decoded)


def make_entry(attr: "RemoteAttributes", raw_filename: bytes) -> SftpEntry:
    try:
        filename = raw_filename.decode("utf-8")
        undecodable = False
    except UnicodeDecodeError:
        filename = None
        undecodable = True
    mode = attr.st_mode
    if mode is not None and stat.S_ISLNK(mode):
        kind = SftpEntryKind.SYMLINK
    elif mode is not None and stat.S_ISDIR(mode):
        kind = SftpEntryKind.DIRECTORY
    elif mode is not None and stat.S_ISREG(mode):
        kind = SftpEntryKind.FILE
    else:
        kind = SftpEntryKind.OTHER
    return SftpEntry(
        filename=filename,
        raw_filename=raw_filename,
        display_name=safe_display_name(raw_filename),
        size=attr.st_size,
        mode=mode,
        mtime=attr.st_mtime,
        kind=kind,
        is_symlink=kind is SftpEntryKind.SYMLINK,
        undecodable=undecodable,
    )


class ManagedDirectory:
    def __init__(self, sftp, path: str) -> None:
        self._directory = ParamikoDirectory(sftp, path)

    def __iter__(self):
        return self

    def __next__(self) -> SftpEntry:
        attr, raw_filename = next(self._directory)
        return make_entry(attr, raw_filename)

    def close(self, *, remote: bool = True) -> None:
        self._directory.close(remote=remote)
