from enum import Enum, auto
from typing import Protocol

from packaging.version import Version

MIN_PARAMIKO_VERSION = Version("3.5.1")


class VersionedLibrary(Protocol):
    def get_major_version(self) -> int: ...
    def get_minor_version(self) -> int: ...
    def get_micro_version(self) -> int: ...


def library_version(library: VersionedLibrary) -> str:
    return (f"{library.get_major_version()}.{library.get_minor_version()}."
            f"{library.get_micro_version()}")


class VersionCheck(Enum):
    COMPATIBLE = auto()
    TOO_OLD = auto()
    INVALID = auto()


def check_paramiko_version(version: str) -> VersionCheck:
    try:
        installed = Version(version)
    except ValueError:
        return VersionCheck.INVALID

    if installed < MIN_PARAMIKO_VERSION:
        return VersionCheck.TOO_OLD
    return VersionCheck.COMPATIBLE
