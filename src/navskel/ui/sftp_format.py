from dataclasses import dataclass
from datetime import datetime
import stat

from navskel.i18n import _, current_language, ngettext, pgettext
from navskel.sftp import (
    SftpEntry, SftpEntryKind, TransferProgress, TransferResult, TransferState,
    TransferDirection, TreeFailure, TreeProgressPhase, TreeSkip,
)


@dataclass(frozen=True, slots=True)
class FormattedSftpEntry:
    entry: SftpEntry
    name_text: str
    kind_text: str
    size_text: str
    size_tooltip: str | None
    mode_text: str
    mtime_text: str

    @property
    def raw_filename(self) -> bytes:
        return self.entry.raw_filename

    @property
    def hidden(self) -> bool:
        return self.entry.raw_filename.startswith(b".")


def _unit_labels() -> tuple[str, ...]:
    return (
        pgettext("size unit", "B"),
        pgettext("size unit", "KB"),
        pgettext("size unit", "MB"),
        pgettext("size unit", "GB"),
        pgettext("size unit", "TB"),
        pgettext("size unit", "PB"),
    )


def decimal_separator() -> str:
    return "," if current_language() == "ru" else "."


def _decimal(value: float) -> str:
    return f"{value:.1f}".replace(".", decimal_separator())


def format_size(size: int | None, *, is_directory: bool = False) -> str:
    if size is None or is_directory:
        return "—"
    value = float(size)
    units = _unit_labels()
    unit = units[0]
    for candidate in units:
        unit = candidate
        if value < 1024.0 or candidate == units[-1]:
            break
        value /= 1024.0
    if unit == units[0]:
        return f"{size} {unit}"
    return f"{_decimal(value)} {unit}"


def format_speed(bytes_per_second: float | None) -> str | None:
    if bytes_per_second is None or bytes_per_second < 0:
        return None
    value = float(bytes_per_second)
    units = _unit_labels()
    unit = units[0]
    for candidate in units:
        unit = candidate
        if value < 1024.0 or candidate == units[-1]:
            break
        value /= 1024.0
    if unit == units[0]:
        number = f"{int(value)}"
    else:
        number = _decimal(value)
    return f"{number} {unit}{pgettext('size unit', '/s')}"


def format_transfer_stats(
    transferred: int, total: int, bytes_per_second: float | None
) -> str:
    parts = []
    if total > 0:
        percent = int(round(transferred * 100 / total))
        percent = max(0, min(100, percent))
        parts.append(f"{percent}%")
    speed = format_speed(bytes_per_second)
    if speed is not None:
        parts.append(speed)
    return " · ".join(parts)


def format_tree_progress(progress: TransferProgress) -> tuple[str, float | None]:
    tree = progress.tree_progress
    cancelling = progress.state is TransferState.CANCELLING
    if tree is None or tree.phase is TreeProgressPhase.PREPARATION:
        return (_("Cancelling") if cancelling else _("Scanning folder…")), None
    parts = [_("%(done)d/%(total)d files") % {
        "done": tree.files_completed, "total": tree.files_total},
        _("%(done)d/%(total)d directories") % {
            "done": tree.directories_completed, "total": tree.directories_total},
        _("Published files: %(count)d") % {"count": tree.published_files},
        _("Created directories: %(count)d") % {"count": tree.created_directories}]
    if cancelling:
        parts.insert(0, _("Cancelling"))
    speed = format_speed(progress.bytes_per_second)
    if speed is not None:
        parts.append(speed)
    if progress.direction is TransferDirection.DOWNLOAD and progress.total_bytes:
        fraction = min(1.0, progress.bytes_transferred / progress.total_bytes)
    elif tree.files_total:
        fraction = tree.files_completed / tree.files_total
    else:
        fraction = (tree.directories_completed / tree.directories_total
                    if tree.directories_total else None)
    return " · ".join(parts), fraction


def format_tree_result(result: TransferResult) -> str:
    summary = result.tree_summary
    download = result.direction is TransferDirection.DOWNLOAD
    if result.state is TransferState.SUCCEEDED:
        status = _("Download completed with skipped entries") if download and summary.skipped \
            else _("Done")
    elif result.state is TransferState.CANCELLED:
        status = _("Cancelled")
    elif result.state is TransferState.CANCEL_FAILED:
        status = _("Cancellation failed / timed out")
    elif summary.published_files or summary.created_directories:
        status = _("Partial download") if download else _("Partial upload")
    else:
        status = _("Folder download failed") if download else _("Folder upload failed")
    parts = [status]
    if result.error is not None:
        parts.append(result.error.message)
    parts.extend((
        _("Published files: %(count)d") % {"count": summary.published_files},
        _("Created directories: %(count)d") % {"count": summary.created_directories},
    ))
    skips = {
        TreeSkip.SYMLINK: _("Symbolic link"),
        TreeSkip.UNSUPPORTED_TYPE: _("Unsupported file type"),
        TreeSkip.INVALID_NAME: _("Invalid name"),
        TreeSkip.NON_UTF8_DIRECTORY: _("Directory name is not UTF-8"),
        TreeSkip.NAME_COLLISION: _("Name collision"),
        TreeSkip.MOUNT_BOUNDARY: _("Another mount"),
    }
    failures = {
        TreeFailure.DEPTH_LIMIT: _("Directory depth limit"),
        TreeFailure.ENTRY_LIMIT: _("Tree entry limit"),
        TreeFailure.PATH_BUDGET: _("Tree path size limit"),
        TreeFailure.KEY_BUDGET: _("Name comparison size limit"),
        TreeFailure.PLATFORM: (_("The local filesystem does not support safe temporary files")
                               if download else _("Unsupported local platform")),
        TreeFailure.MOUNT_CHECK: _("Mount check failed"),
        TreeFailure.ROOT_CHANGED: _("Source folder changed"),
        TreeFailure.BRANCH_CHANGED: _("Source subfolder changed"),
        TreeFailure.FILE_CHANGED: _("Source file changed"),
        TreeFailure.SOURCE_TYPE: _("Unsupported file type"),
        TreeFailure.PATH_NOT_FOUND: _("Path not found"),
        TreeFailure.PERMISSION_DENIED: _("Permission denied"),
        TreeFailure.LOCAL_NAME_TOO_LONG: _("Local name too long"),
        TreeFailure.REMOTE_NAME_TOO_LONG: _("Remote name too long"),
        TreeFailure.LOCAL_IO: _("Local file error"),
        TreeFailure.NAME_EXISTS: _("Name already exists"),
        TreeFailure.SIZE_MISMATCH: _("File size mismatch"),
        TreeFailure.MKDIR: _("Could not create directory"),
        TreeFailure.FILE_TRANSFER: _("File transfer failed"),
        TreeFailure.CONNECTION: _("Connection error"),
        TreeFailure.INTERNAL: _("Internal error"),
        TreeFailure.DESTINATION_CHANGED: _("Local destination changed"),
        TreeFailure.NO_SPACE: _("Not enough space at the local destination"),
        TreeFailure.DIRECTORY_LIST: _("Could not read the remote folder"),
    }
    if summary.skipped:
        parts.append(_("Skipped entries: %(count)d") %
                     {"count": sum(count for _, count in summary.skipped)})
        parts.extend(f"{skips[reason]} ({count})" for reason, count in summary.skipped)
    if summary.failures:
        parts.append(_("Failed entries: %(count)d") %
                     {"count": sum(count for _, count in summary.failures)})
        parts.extend(f"{failures[reason]} ({count})" for reason, count in summary.failures)
    if summary.stop_reason is not None:
        parts.append(failures[summary.stop_reason])
    for label, count in (
            (_("Not started: %(count)d"), summary.not_started),
            (_("Interrupted: %(count)d"), summary.interrupted),
            (_("Remaining temporary files: %(count)d"), summary.remaining_temps),
            (_("Possible remaining temporary files: %(count)d"), summary.possible_temps),
            (_("Unknown file publication outcomes: %(count)d"), summary.unknown_publication),
            (_("Unknown directory creation outcomes: %(count)d"), summary.unknown_mkdir)):
        if count:
            parts.append(label % {"count": count})
    if not summary.scan_complete:
        parts.append(_("Folder scan incomplete"))
    if summary.stop_unconfirmed:
        parts.append(_("Transfer stop unconfirmed"))
    return " · ".join(parts)


def format_size_tooltip(size: int | None, *, is_directory: bool = False) -> str | None:
    if size is None or is_directory:
        return None
    return ngettext("{count} byte", "{count} bytes", size).format(count=size)


def format_mtime(mtime: int | None) -> str:
    if mtime is None:
        return "—"
    return datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")


def format_mode(mode: int | None) -> str:
    if mode is None:
        return "—"
    return stat.filemode(mode)


def format_kind(kind: SftpEntryKind) -> str:
    labels = {
        SftpEntryKind.FILE: _("File"),
        SftpEntryKind.DIRECTORY: _("Directory"),
        SftpEntryKind.SYMLINK: _("Symlink"),
        SftpEntryKind.OTHER: _("Other"),
    }
    return labels[kind]


def format_sftp_entry(entry: SftpEntry) -> FormattedSftpEntry:
    is_directory = entry.kind is SftpEntryKind.DIRECTORY
    return FormattedSftpEntry(
        entry=entry,
        name_text=entry.display_name,
        kind_text=format_kind(entry.kind),
        size_text=format_size(entry.size, is_directory=is_directory),
        size_tooltip=format_size_tooltip(entry.size, is_directory=is_directory),
        mode_text=format_mode(entry.mode),
        mtime_text=format_mtime(entry.mtime),
    )
