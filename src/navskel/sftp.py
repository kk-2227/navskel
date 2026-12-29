from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from navskel.i18n import _


class SftpState(Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    CLOSING = "closing"
    CLOSED = "closed"
    FAILED = "failed"


class SftpConnectStage(str, Enum):
    DNS = "dns"
    TCP = "tcp"
    CHANNEL = "channel"
    HANDSHAKE = "handshake"
    HOST_KEY = "host_key"
    AUTH = "auth"
    SFTP_INIT = "sftp_init"


class SftpErrorCode(Enum):
    HOST_KEY_UNKNOWN = "host_key_unknown"
    HOST_KEY_CHANGED = "host_key_changed"
    HOST_KEY_BLOCKED = "host_key_blocked"
    HOST_KEY_UNSUPPORTED = "host_key_unsupported"
    KNOWN_HOSTS_WRITE_FAILED = "known_hosts_write_failed"
    AUTH_FAILED = "auth_failed"
    KEY_FILE_ERROR = "key_file_error"
    AGENT_ERROR = "agent_error"
    TIMEOUT = "timeout"
    NETWORK = "network"
    PROTOCOL = "protocol"
    CANCELLED = "cancelled"
    CANCEL_TIMEOUT = "cancel_timeout"
    RECONNECT_REQUIRED = "reconnect_required"
    INTERNAL = "internal"
    UNSUPPORTED_AUTH = "unsupported_auth"
    PATH_NOT_FOUND = "path_not_found"
    PERMISSION_DENIED = "permission_denied"
    NOT_A_DIRECTORY = "not_a_directory"
    INVALID_PATH = "invalid_path"
    LISTING_FAILED = "listing_failed"
    INVALID_NAME = "invalid_name"
    NAME_EXISTS = "name_exists"
    UNSUPPORTED_TYPE = "unsupported_type"
    DIRECTORY_NOT_EMPTY = "directory_not_empty"
    OPERATION_PARTIAL = "operation_partial"
    OPERATION_FAILED = "operation_failed"
    OPERATION_BUSY = "operation_busy"
    TRANSFER_FAILED = "transfer_failed"
    LOCAL_NO_SPACE = "local_no_space"
    REMOTE_NO_SPACE = "remote_no_space"
    REMOTE_TRANSFER_FAILED = "remote_transfer_failed"
    UPLOAD_REGISTRY_FAILED = "upload_registry_failed"
    VERIFIED_UPLOAD_UNAVAILABLE = "verified_upload_unavailable"
    SOURCE_CHANGED = "source_changed"
    REMOTE_PUBLICATION_UNKNOWN = "remote_publication_unknown"
    TRANSFER_SIZE_MISMATCH = "transfer_size_mismatch"


@dataclass(frozen=True)
class SftpError(Exception):
    code: SftpErrorCode
    message: str
    stage: SftpConnectStage | None = None
    stage_index: int | None = None
    hop_index: int | None = None
    channel_reason: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.code, SftpErrorCode):
            raise TypeError("code: SftpErrorCode expected")
        Exception.__init__(self, self.message)


@dataclass(frozen=True)
class SftpResult:
    session_id: str
    generation_id: int
    state: SftpState
    error: SftpError | None = None


class SftpEntryKind(Enum):
    FILE = "file"
    DIRECTORY = "directory"
    SYMLINK = "symlink"
    OTHER = "other"


@dataclass(frozen=True)
class SftpEntry:
    filename: str | None
    raw_filename: bytes
    display_name: str
    size: int | None
    mode: int | None
    mtime: int | None
    kind: SftpEntryKind
    is_symlink: bool
    undecodable: bool = False


@dataclass(frozen=True)
class SftpListingRequest:
    session_id: str
    generation_id: int
    navigation_generation: int
    request_id: str
    requested_path: str


@dataclass(frozen=True)
class SftpListingResult:
    session_id: str
    generation_id: int
    navigation_generation: int
    request_id: str
    requested_path: str
    canonical_path: str | None
    entries: tuple[SftpEntry, ...] = ()
    batch_index: int = 0
    done: bool = False
    truncated: bool = False
    error: SftpError | None = None


class SftpOperationKind(Enum):
    MKDIR = "mkdir"
    RENAME = "rename"
    DELETE = "delete"


class SftpOperationStatus(Enum):
    SUCCESS = "success"
    PARTIAL = "partial"
    ERROR = "error"


@dataclass(frozen=True)
class SftpOperationRequest:
    session_id: str
    generation_id: int
    operation_id: str
    owner_id: str
    navigation_generation: int
    parent_path: str
    kind: SftpOperationKind
    names: tuple[bytes, ...]
    new_name: bytes | None = None


@dataclass(frozen=True)
class SftpOperationResult:
    session_id: str
    generation_id: int
    operation_id: str
    owner_id: str
    navigation_generation: int
    parent_path: str
    kind: SftpOperationKind
    status: SftpOperationStatus
    success_count: int = 0
    error_count: int = 0
    changed_count: int = 0
    remaining_names: tuple[bytes, ...] = ()
    selected_raw: bytes | None = None
    error: SftpError | None = None


class TransferDirection(Enum):
    UPLOAD = "upload"
    DOWNLOAD = "download"


class TransferPartialState(Enum):
    NONE = "none"
    REMOVED = "removed"
    LEFT = "left"
    POSSIBLE = "possible"


class TransferState(Enum):
    PREPARING = "preparing"
    RUNNING = "running"
    CANCELLING = "cancelling"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    CANCEL_FAILED = "cancel_failed"


class TransferKind(Enum):
    FILE = "file"
    RECURSIVE_UPLOAD = "recursive_upload"
    RECURSIVE_DOWNLOAD = "recursive_download"


class TreeProgressPhase(Enum):
    PREPARATION = "preparation"
    EXECUTION = "execution"


@dataclass(frozen=True, slots=True)
class TreeProgress:
    phase: TreeProgressPhase
    files_completed: int
    files_total: int | None
    directories_completed: int
    directories_total: int | None
    published_files: int
    created_directories: int


class TreeSkip(Enum):
    SYMLINK = "symlink"
    UNSUPPORTED_TYPE = "unsupported_type"
    INVALID_NAME = "invalid_name"
    NON_UTF8_DIRECTORY = "non_utf8_directory"
    NAME_COLLISION = "name_collision"
    MOUNT_BOUNDARY = "mount_boundary"


class TreeFailure(Enum):
    DEPTH_LIMIT = "depth_limit"
    ENTRY_LIMIT = "entry_limit"
    PATH_BUDGET = "path_budget"
    KEY_BUDGET = "key_budget"
    PLATFORM = "platform"
    MOUNT_CHECK = "mount_check"
    ROOT_CHANGED = "root_changed"
    BRANCH_CHANGED = "branch_changed"
    FILE_CHANGED = "file_changed"
    SOURCE_TYPE = "source_type"
    PATH_NOT_FOUND = "path_not_found"
    PERMISSION_DENIED = "permission_denied"
    LOCAL_NAME_TOO_LONG = "local_name_too_long"
    REMOTE_NAME_TOO_LONG = "remote_name_too_long"
    LOCAL_IO = "local_io"
    NAME_EXISTS = "name_exists"
    SIZE_MISMATCH = "size_mismatch"
    MKDIR = "mkdir"
    FILE_TRANSFER = "file_transfer"
    CONNECTION = "connection"
    INTERNAL = "internal"
    DESTINATION_CHANGED = "destination_changed"
    NO_SPACE = "no_space"
    DIRECTORY_LIST = "directory_list"


@dataclass(frozen=True, slots=True)
class TreeTransferSummary:
    discovered: int = 0
    created_directories: int = 0
    published_files: int = 0
    skipped: tuple[tuple[TreeSkip, int], ...] = ()
    failures: tuple[tuple[TreeFailure, int], ...] = ()
    not_started: int = 0
    interrupted: int = 0
    remaining_temps: int = 0
    possible_temps: int = 0
    unknown_publication: int = 0
    unknown_mkdir: int = 0
    scan_complete: bool = False
    stop_unconfirmed: bool = False
    stop_reason: TreeFailure | None = None


@dataclass(frozen=True)
class TransferRequest:
    session_id: str
    generation_id: int
    transfer_id: str
    owner_id: str
    navigation_generation: int
    parent_path: str
    direction: TransferDirection
    raw_name: bytes
    local_path: str
    kind: TransferKind = TransferKind.FILE


@dataclass(frozen=True)
class TransferProgress:
    session_id: str
    generation_id: int
    transfer_id: str
    owner_id: str
    navigation_generation: int
    direction: TransferDirection
    state: TransferState
    bytes_transferred: int
    total_bytes: int
    bytes_per_second: float | None = None
    tree_progress: TreeProgress | None = None


@dataclass(frozen=True)
class TransferResult:
    session_id: str
    generation_id: int
    transfer_id: str
    owner_id: str
    navigation_generation: int
    direction: TransferDirection
    state: TransferState
    bytes_transferred: int = 0
    total_bytes: int = 0
    error: SftpError | None = None
    partial_state: TransferPartialState = TransferPartialState.NONE
    tree_summary: TreeTransferSummary | None = None


class SftpHostKeyKind(Enum):
    UNKNOWN = "unknown"
    CHANGED = "changed"
    BLOCKED = "blocked"
    UNSUPPORTED = "unsupported"


class SftpHostKeyAction(Enum):
    ONCE = "once"
    SAVE = "save"
    CANCEL = "cancel"


@dataclass(frozen=True)
class SftpHostKeyRequest:
    session_id: str
    generation_id: int
    request_id: str
    kind: SftpHostKeyKind
    host: str
    port: int
    algorithm: str
    fingerprint: str
    saved_fingerprints: tuple[str, ...] = ()
    hop_index: int | None = None
    stage_index: int | None = None


@dataclass(frozen=True)
class SftpHostKeyDecision:
    session_id: str
    generation_id: int
    request_id: str
    fingerprint: str
    action: SftpHostKeyAction


class SftpAuthKind(Enum):
    PASSWORD = "password"
    PASSPHRASE = "passphrase"


class SftpAuthAction(Enum):
    SUBMIT = "submit"
    CANCEL = "cancel"


@dataclass(frozen=True)
class SftpAuthRequest:
    session_id: str
    generation_id: int
    request_id: str
    kind: SftpAuthKind
    host: str
    port: int
    username: str
    attempt: int
    max_attempts: int
    retry: bool = False
    hop_index: int | None = None
    stage_index: int | None = None


@dataclass(frozen=True)
class SftpAuthDecision:
    session_id: str
    generation_id: int
    request_id: str
    action: SftpAuthAction
    secret: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class SftpTimeouts:
    tcp: float = 10.0
    handshake: float = 15.0
    auth: float = 20.0
    sftp_io: float = 30.0
    stop: float = 5.0

    def __post_init__(self) -> None:
        for name in ("tcp", "handshake", "auth", "sftp_io", "stop"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or value <= 0:
                raise ValueError(f"{name}: positive number expected")


class SecretProvider(Protocol):
    def take(self) -> str:
        ...


_MESSAGES = {
    SftpErrorCode.HOST_KEY_UNKNOWN: _("SFTP host key is not trusted"),
    SftpErrorCode.HOST_KEY_CHANGED: _("SFTP host key has changed"),
    SftpErrorCode.HOST_KEY_BLOCKED: _(
        "A known_hosts marker entry blocks this host. Connection is blocked."),
    SftpErrorCode.HOST_KEY_UNSUPPORTED: _(
        "known_hosts has an entry with an unsupported key type for this host. "
        "Connection is blocked."),
    SftpErrorCode.KNOWN_HOSTS_WRITE_FAILED: _(
        "Could not save SFTP host key"),
    SftpErrorCode.AUTH_FAILED: _("SFTP authentication failed"),
    SftpErrorCode.KEY_FILE_ERROR: _(
        "Could not use the selected SFTP private key"),
    SftpErrorCode.AGENT_ERROR: _("Could not use keys from the SSH agent"),
    SftpErrorCode.TIMEOUT: _("SFTP operation timed out"),
    SftpErrorCode.NETWORK: _("SFTP network connection failed"),
    SftpErrorCode.PROTOCOL: _("SFTP protocol error"),
    SftpErrorCode.CANCELLED: _("SFTP connection cancelled"),
    SftpErrorCode.CANCEL_TIMEOUT: _(
        "SFTP transfer cancellation failed or timed out; reconnect explicitly"),
    SftpErrorCode.RECONNECT_REQUIRED: _(
        "SFTP channel was closed to stop the transfer; reconnect explicitly"),
    SftpErrorCode.INTERNAL: _("SFTP internal error"),
    SftpErrorCode.UNSUPPORTED_AUTH: _(
        "SFTP authentication method is not supported"),
    SftpErrorCode.PATH_NOT_FOUND: _("SFTP path not found"),
    SftpErrorCode.PERMISSION_DENIED: _("SFTP permission denied"),
    SftpErrorCode.NOT_A_DIRECTORY: _("SFTP path is not a directory"),
    SftpErrorCode.INVALID_PATH: _("Invalid SFTP path"),
    SftpErrorCode.LISTING_FAILED: _("Could not list the SFTP directory"),
    SftpErrorCode.INVALID_NAME: _("Invalid SFTP file name"),
    SftpErrorCode.NAME_EXISTS: _("An SFTP item with this name already exists"),
    SftpErrorCode.UNSUPPORTED_TYPE: _("This SFTP item type is not supported"),
    SftpErrorCode.DIRECTORY_NOT_EMPTY: _("The SFTP directory is not empty"),
    SftpErrorCode.OPERATION_PARTIAL: _(
        "Some selected SFTP items could not be changed"),
    SftpErrorCode.OPERATION_FAILED: _("SFTP file operation failed"),
    SftpErrorCode.OPERATION_BUSY: _(
        "Another SFTP file operation is already running"),
    SftpErrorCode.TRANSFER_FAILED: _("SFTP file transfer failed"),
    SftpErrorCode.LOCAL_NO_SPACE: _("Not enough space on local storage"),
    SftpErrorCode.REMOTE_NO_SPACE: _("Not enough space on remote storage"),
    SftpErrorCode.REMOTE_TRANSFER_FAILED: _("The SFTP server could not complete the file operation"),
    SftpErrorCode.UPLOAD_REGISTRY_FAILED: _("Could not save temporary upload ownership"),
    SftpErrorCode.VERIFIED_UPLOAD_UNAVAILABLE: _(
        "This Paramiko build is not yet reviewed for verified uploads. "
        "Uploads are refused before any data is written; browsing, downloading "
        "and the terminal are not affected. A compatible application update is required."),
    SftpErrorCode.SOURCE_CHANGED: _("The transfer source changed"),
    SftpErrorCode.REMOTE_PUBLICATION_UNKNOWN: _(
        "Remote publication could not be confirmed. Check the destination before transferring again."),
    SftpErrorCode.TRANSFER_SIZE_MISMATCH: _(
        "SFTP file transfer size check failed"),
}


def make_sftp_error(code: SftpErrorCode) -> SftpError:
    return SftpError(code, _MESSAGES[code])


def make_host_key_error(kind: SftpHostKeyKind) -> SftpError:
    codes = {
        SftpHostKeyKind.UNKNOWN: SftpErrorCode.HOST_KEY_UNKNOWN,
        SftpHostKeyKind.CHANGED: SftpErrorCode.HOST_KEY_CHANGED,
        SftpHostKeyKind.BLOCKED: SftpErrorCode.HOST_KEY_BLOCKED,
        SftpHostKeyKind.UNSUPPORTED: SftpErrorCode.HOST_KEY_UNSUPPORTED,
    }
    return make_sftp_error(codes[kind])
