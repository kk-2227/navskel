from collections import Counter
from dataclasses import dataclass, field
from enum import Enum, auto

from navskel.sftp import (
    SftpErrorCode,
    TreeFailure,
    TreeProgress,
    TreeProgressPhase,
    TreeSkip,
    TreeTransferSummary,
)


class TreeRpc(Enum):
    IO = auto()
    MKDIR = auto()
    OPEN_TEMP = auto()
    RENAME = auto()
    REMOVE_TEMP = auto()
    LINK_LOCAL = auto()


class TreeStopped(Exception):
    pass


@dataclass(slots=True)
class TreeLedger:
    discovered: int = 0
    created_directories: int = 0
    published_files: int = 0
    skipped: Counter[TreeSkip] = field(default_factory=Counter)
    failures: Counter[TreeFailure] = field(default_factory=Counter)
    first_error: SftpErrorCode | None = None
    stop_reason: TreeFailure | None = None
    unknown_mkdir: int = 0
    unknown_publication: int = 0
    remaining_temps: int = 0
    possible_temps: int = 0
    scan_complete: bool = False
    scan_incomplete: bool = False
    files_total: int | None = None
    directories_total: int | None = None
    files_completed: int = 0
    directories_completed: int = 0
    bytes_total: int = 0
    bytes_copied: int = 0
    rpc: TreeRpc | None = None
    node_active: bool = False
    owns_temp: bool = False

    def scan_skip(self, reason: TreeSkip, incomplete: bool) -> None:
        self.skipped[reason] += 1
        self.scan_incomplete |= incomplete
        if self.first_error is None:
            self.first_error = SftpErrorCode.TRANSFER_FAILED

    def fail(self, reason: TreeFailure, code: SftpErrorCode) -> None:
        self.failures[reason] += 1
        if self.first_error is None:
            self.first_error = code

    def complete_node(self, directory: bool) -> None:
        self.prune(directory)
        self.node_active = False

    def prune(self, directory: bool) -> None:
        if directory:
            self.directories_completed += 1
        else:
            self.files_completed += 1

    def reply(self, rpc: TreeRpc, *, success: bool, unknown: bool = False) -> None:
        self.rpc = None
        if unknown:
            if rpc is TreeRpc.MKDIR:
                self.unknown_mkdir += 1
                self.node_active = False
            elif rpc is TreeRpc.RENAME:
                self.unknown_publication += 1
                self.possible_temps += 1
                self.owns_temp = False
                self.node_active = False
            elif rpc is TreeRpc.LINK_LOCAL:
                self.unknown_publication += 1
                self.node_active = False
            elif rpc is TreeRpc.OPEN_TEMP:
                self.possible_temps += 1
            elif rpc is TreeRpc.REMOVE_TEMP:
                self.possible_temps += 1
                self.owns_temp = False
        elif success:
            if rpc is TreeRpc.MKDIR:
                self.created_directories += 1
                self.complete_node(True)
            elif rpc in (TreeRpc.RENAME, TreeRpc.LINK_LOCAL):
                self.published_files += 1
                self.owns_temp = False
                self.complete_node(False)
            elif rpc is TreeRpc.OPEN_TEMP:
                self.owns_temp = True
            elif rpc is TreeRpc.REMOVE_TEMP:
                self.owns_temp = False

    def progress(self) -> TreeProgress:
        return TreeProgress(
            TreeProgressPhase.PREPARATION if self.files_total is None
            else TreeProgressPhase.EXECUTION,
            self.files_completed, self.files_total,
            self.directories_completed, self.directories_total,
            self.published_files, self.created_directories)

    def summary(self, *, timed_out: bool = False) -> TreeTransferSummary:
        unknown_mkdir = self.unknown_mkdir + (self.rpc is TreeRpc.MKDIR)
        unknown_publication = self.unknown_publication + (
            self.rpc in (TreeRpc.RENAME, TreeRpc.LINK_LOCAL))
        temp_unknown = self.rpc in (TreeRpc.OPEN_TEMP, TreeRpc.RENAME, TreeRpc.REMOVE_TEMP)
        remaining_temps = self.remaining_temps + (self.owns_temp and not temp_unknown)
        interrupted = int(
            self.node_active
            and self.rpc not in (TreeRpc.MKDIR, TreeRpc.RENAME, TreeRpc.LINK_LOCAL))
        known = (self.created_directories + self.published_files
                 + sum(self.skipped.values()) + sum(self.failures.values())
                 + interrupted + unknown_mkdir + unknown_publication)
        return TreeTransferSummary(
            discovered=self.discovered, created_directories=self.created_directories,
            published_files=self.published_files,
            skipped=tuple((key, self.skipped[key]) for key in TreeSkip if self.skipped[key]),
            failures=tuple((key, self.failures[key]) for key in TreeFailure if self.failures[key]),
            not_started=self.discovered - known, interrupted=interrupted,
            remaining_temps=remaining_temps, possible_temps=self.possible_temps + temp_unknown,
            unknown_publication=unknown_publication, unknown_mkdir=unknown_mkdir,
            scan_complete=self.scan_complete, stop_unconfirmed=timed_out,
            stop_reason=self.stop_reason)
