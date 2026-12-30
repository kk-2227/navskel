import base64
import errno
import hashlib
import logging
import os
import selectors
import socket
import stat
import threading
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Callable
from uuid import uuid4

import paramiko

from navskel.i18n import _
from navskel.logging_setup import timed_lock, wait_for_event
from navskel.models import AuthMethod, ConnectionPlan, SessionSnapshot
from navskel.sftp import (
    SftpAuthAction,
    SftpAuthDecision,
    SftpAuthKind,
    SftpAuthRequest,
    SftpConnectStage,
    SftpError,
    SftpErrorCode,
    SftpHostKeyAction,
    SftpHostKeyDecision,
    SftpHostKeyKind,
    SftpHostKeyRequest,
    SftpListingRequest,
    SftpListingResult,
    SftpOperationKind as SftpOperationKind,
    SftpOperationRequest,
    SftpOperationResult,
    SftpResult,
    SftpState,
    SftpTimeouts,
    TransferDirection,
    TransferKind,
    TransferPartialState,
    TransferProgress,
    TransferRequest,
    TransferResult,
    TransferState,
    make_host_key_error,
    make_sftp_error,
)
from navskel.paramiko_compat import (
    DirectoryNameDecodeError as DirectoryNameDecodeError,
)
from navskel.sftp_host_keys import (
    KnownHostsSources,
    load_known_hosts,
    make_host_key_request,
    prefer_saved_host_key_types,
)
from navskel.sftp_known_hosts_writer import append_known_host
from navskel.sftp_listing import (
    ManagedDirectory as ManagedDirectory,
)
from navskel.sftp_operations import (
    SftpOperationCounter as SftpOperationCounter,
    operation_error_result as operation_error_result,
    remote_child_path,
    validate_operation_request as validate_operation_request,
)
from navskel.sftp_transfers import (
    TEMP_CREATE_ATTEMPTS,
    TRANSFER_PUBLISH_INTERVAL,
    TransferProgressFactory,
    copy_blocks,
    copy_download_blocks,
    local_transfer_error,
    open_download_target,
    open_upload_source,
    temporary_transfer_name,
    transfer_error_result,
    validate_transfer_request,
)
from navskel.sftp_paths import (
    parent_path as parent_path,
    resolve_user_path as resolve_user_path,
    start_path,
    validate_canonical_path as validate_canonical_path,
    validate_user_path as validate_user_path,
)
from navskel.sftp_queue import (
    TERMINAL_STATES,
    TRANSFER_QUEUE_CAPACITY,
    QueueItem,
    QueueItemState,
    TransferQueue,
)
from navskel.sftp_orphans import (
    MAX_CANDIDATES, OrphanCandidate, OrphanListing, OrphanRemoval, RegistryError,
    RemoteScope, UploadRegistry,
)
from navskel.sftp_service_crud import _SftpCrud
from navskel.sftp_service_listing import _SftpListing
from navskel.sftp_service_transfers import _SftpTransfers, transfer_connection_error
from navskel.sftp_tree_state import TreeLedger, TreeRpc, TreeStopped
from navskel.sftp_tree_download import TreeDownload

_LOG = logging.getLogger(__name__)
_HOST_KEY_POLL_SECONDS = 0.1
_MAX_AUTH_ATTEMPTS = 3
KEEPALIVE_INTERVAL_S = 15
TRANSFER_CANCEL_GRACE = 3.0
_UPLOAD_CHECKPOINT_GRACE = 0.5
DEFAULT_ROUTE_DEADLINE_S = 90.0
_ROUTE_CHANNEL_ORIGIN = ("127.0.0.1", 0)
_TRANSFER_COPYING_STATES = frozenset({
    QueueItemState.PREPARING, QueueItemState.RUNNING})


def _route_stage_label(stage: SftpConnectStage) -> str:
    labels = {
        SftpConnectStage.DNS: _("DNS resolution"),
        SftpConnectStage.TCP: _("TCP connection"),
        SftpConnectStage.CHANNEL: _("Direct-tcpip channel"),
        SftpConnectStage.HANDSHAKE: _("SSH handshake"),
        SftpConnectStage.HOST_KEY: _("Host key verification"),
        SftpConnectStage.AUTH: _("Authentication"),
        SftpConnectStage.SFTP_INIT: _("SFTP initialization"),
    }
    return labels[stage]


@dataclass(eq=False)
class _TransferRun:
    item: QueueItem
    done_event: threading.Event = field(default_factory=threading.Event)
    finishing: bool = False
    publishing: bool = False
    remote_partial: TransferPartialState = TransferPartialState.NONE
    forced_close: bool = False
    local_temp_name: bytes | None = None
    local_cleanup_fd: int | None = None
    tree: TreeLedger | None = None
    tree_stop_deadline: float | None = None
    upload_temp: object | None = None


@dataclass(frozen=True)
class OrphanContext:
    session_id: str
    generation: int
    navigation: int
    directory: str


@dataclass(frozen=True)
class _OrphanJob:
    context: OrphanContext
    candidates: tuple[OrphanCandidate, ...] | None
    callback: Callable[[OrphanListing | OrphanRemoval | None, SftpError | None], None]


class _HandshakeEvent(threading.Event):
    """Record the first notification, even if transport shutdown signals again."""

    def __init__(self) -> None:
        super().__init__()
        self._signal_lock = threading.Lock()
        self.completed_at: float | None = None

    def set(self) -> None:
        with self._signal_lock:
            if self.completed_at is None:
                self.completed_at = time.monotonic()
                super().set()


class _AttemptNetPhase(Enum):
    OPENING = "opening"
    COMMITTED = "committed"
    ABORTED = "aborted"


class _HopSlot:
    __slots__ = ("sock", "transport")

    def __init__(self) -> None:
        self.sock = None
        self.transport = None


class _AttemptNet:
    """The attempt owns network resources; its lock is a leaf and must not cover blocking I/O."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self._phase = _AttemptNetPhase.OPENING
        self._abort_reason: str | None = None
        self._raw_socket: socket.socket | None = None
        self._transport: paramiko.Transport | None = None
        self._transport_thread: paramiko.Transport | None = None
        self._channel = None
        self._sftp = None
        self._hops: list[_HopSlot] = []
        self._hop_transports: list = []
        self._target_link = None

    @property
    def phase(self) -> _AttemptNetPhase:
        with self.lock:
            return self._phase

    @property
    def abort_reason(self) -> str | None:
        with self.lock:
            return self._abort_reason

    @property
    def raw_socket(self) -> socket.socket | None:
        with self.lock:
            return self._raw_socket

    @property
    def transport(self) -> paramiko.Transport | None:
        with self.lock:
            return self._transport

    @property
    def transport_thread(self) -> paramiko.Transport | None:
        with self.lock:
            return self._transport_thread

    @property
    def sftp(self):
        with self.lock:
            return self._sftp

    @property
    def has_resources(self) -> bool:
        with self.lock:
            if self._target_link is not None or any(
                    slot.sock is not None or slot.transport is not None
                    for slot in self._hops):
                return True
            return any(item is not None for item in (
                self._raw_socket, self._transport, self._sftp))

    def hop_transport(self, index: int) -> paramiko.Transport | None:
        with self.lock:
            if 0 <= index < len(self._hops):
                return self._hops[index].transport
            return None

    def hop_socket(self, index: int):
        with self.lock:
            if 0 <= index < len(self._hops):
                return self._hops[index].sock
            return None

    def all_transports(self) -> tuple:
        with self.lock:
            items = list(self._hop_transports)
            if self._transport_thread is not None:
                items.append(self._transport_thread)
        seen: set[int] = set()
        result = []
        for item in items:
            if id(item) not in seen:
                seen.add(id(item))
                result.append(item)
        return tuple(result)

    def any_transport_alive(self) -> bool:
        return any(item.is_alive() for item in self.all_transports())

    def adopt_hop_socket(self, index: int, sock) -> bool:
        with self.lock:
            accepted = False
            if self._phase is not _AttemptNetPhase.ABORTED and index >= 0:
                while len(self._hops) <= index:
                    self._hops.append(_HopSlot())
                slot = self._hops[index]
                if slot.sock is None or slot.sock is sock:
                    slot.sock = sock
                    accepted = True
        if not accepted:
            self.close_rejected(channel=None if isinstance(sock, socket.socket) else sock,
                                raw_socket=sock if isinstance(sock, socket.socket) else None)
        return accepted

    def adopt_hop_transport(self, index: int, transport: paramiko.Transport) -> bool:
        with self.lock:
            accepted = False
            if self._phase is not _AttemptNetPhase.ABORTED \
                    and 0 <= index < len(self._hops):
                slot = self._hops[index]
                if slot.transport is None or slot.transport is transport:
                    slot.transport = transport
                    if all(item is not transport for item in self._hop_transports):
                        self._hop_transports.append(transport)
                    accepted = True
        if not accepted:
            self.close_rejected(transport=transport)
        return accepted

    def adopt_target_link(self, link_channel) -> bool:
        with self.lock:
            accepted = self._accept_slot("_target_link", link_channel)
        if not accepted:
            self.close_rejected(channel=link_channel)
        return accepted

    def _accept_slot(self, name: str, value) -> bool:
        if self._phase is _AttemptNetPhase.ABORTED:
            return False
        current = getattr(self, name)
        if current is None:
            setattr(self, name, value)
            return True
        return current is value

    def adopt_socket(self, raw_socket: socket.socket) -> bool:
        with self.lock:
            accepted = self._accept_slot("_raw_socket", raw_socket)
        if not accepted:
            self.close_rejected(raw_socket=raw_socket)
        return accepted

    def adopt_transport(self, transport: paramiko.Transport) -> bool:
        with self.lock:
            accepted = self._accept_slot("_transport", transport)
            if accepted:
                self._transport_thread = transport
        if not accepted:
            self.close_rejected(transport=transport)
        return accepted

    def adopt_channel(self, channel) -> bool:
        with self.lock:
            accepted = self._accept_slot("_channel", channel)
        if not accepted:
            self.close_rejected(channel=channel)
        return accepted

    def adopt_sftp(self, sftp) -> bool:
        with self.lock:
            accepted = self._accept_slot("_sftp", sftp)
            if accepted and self._channel is None:
                get_channel = getattr(sftp, "get_channel", None)
                if callable(get_channel):
                    self._channel = get_channel()
        if not accepted:
            self.close_rejected(sftp=sftp)
        return accepted

    def clear_sftp(self) -> None:
        with self.lock:
            self._sftp = None

    @staticmethod
    def _link_open_locked(sock) -> bool:
        if isinstance(sock, socket.socket):
            return sock.fileno() >= 0
        return not getattr(sock, "closed", False)

    def _resources_live_locked(self) -> bool:
        # Caller holds the owner lock; only nonblocking attribute checks are safe here.
        if self._sftp is None:
            return False
        if self._transport is not None and not self._transport.is_active():
            return False
        if self._raw_socket is not None and self._raw_socket.fileno() < 0:
            return False
        if self._channel is not None and getattr(self._channel, "closed", False):
            return False
        if self._target_link is not None and not self._link_open_locked(self._target_link):
            return False
        for slot in self._hops:
            if slot.transport is not None and not slot.transport.is_active():
                return False
            if slot.sock is not None and not self._link_open_locked(slot.sock):
                return False
        return True

    def commit(self) -> bool:
        with self.lock:
            if self._phase is not _AttemptNetPhase.OPENING:
                return False
            if not self._resources_live_locked():
                self._phase = _AttemptNetPhase.ABORTED
                if self._abort_reason is None:
                    self._abort_reason = "incomplete"
                return False
            self._phase = _AttemptNetPhase.COMMITTED
            return True

    def is_committed_live(self) -> bool:
        with self.lock:
            return self._phase is _AttemptNetPhase.COMMITTED \
                and self._resources_live_locked()

    def released(self) -> bool:
        with self.lock:
            if self._target_link is not None or any(
                    slot.sock is not None or slot.transport is not None
                    for slot in self._hops):
                return False
            return all(item is None for item in (
                self._raw_socket, self._transport, self._sftp, self._channel))

    def transport_stopped(self) -> bool:
        return not self.any_transport_alive()

    def end_conditions(self) -> tuple[bool, bool]:
        return self.released(), self.transport_stopped()

    def abort(self, reason: str) -> bool:
        """Detach under the lock, then close outside it from the target back to the first hop."""
        with self.lock:
            transitioned = self._phase is not _AttemptNetPhase.ABORTED
            self._phase = _AttemptNetPhase.ABORTED
            if self._abort_reason is None:
                self._abort_reason = reason
            detached = (
                self._transport, self._sftp, self._channel, self._raw_socket)
            self._transport = self._sftp = self._channel = self._raw_socket = None
            target_link = self._target_link
            self._target_link = None
            hop_links = [(slot.transport, slot.sock) for slot in self._hops]
            for slot in self._hops:
                slot.transport = None
                slot.sock = None
        # _transport_thread and _hop_transports are kept for real thread-exit joins.
        self.close_rejected(*detached)
        if target_link is not None:
            self.close_rejected(channel=target_link)
        for hop_transport, hop_sock in reversed(hop_links):
            if isinstance(hop_sock, socket.socket):
                self.close_rejected(transport=hop_transport, raw_socket=hop_sock)
            else:
                self.close_rejected(transport=hop_transport, channel=hop_sock)
        return transitioned

    def close(self) -> bool:
        return self.abort("close")

    @staticmethod
    def _channel_of(sftp):
        if sftp is None:
            return None
        get_channel = getattr(sftp, "get_channel", None)
        return get_channel() if callable(get_channel) else None

    def close_rejected(self, transport=None, sftp=None, channel=None,
                       raw_socket=None) -> None:
        if raw_socket is not None:
            try:
                raw_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                _LOG.debug("SFTP socket already interrupted")
        for resource in (transport, sftp):
            if resource is None:
                continue
            try:
                resource.close()
            except Exception:
                _LOG.error("SFTP resource close failed", exc_info=False)
        if channel is not None and (
                sftp is None or self._channel_of(sftp) is not channel):
            try:
                channel.close()
            except Exception:
                _LOG.error("SFTP channel close failed", exc_info=False)
        if raw_socket is not None:
            try:
                raw_socket.close()
            except Exception:
                _LOG.error("SFTP resource close failed", exc_info=False)


@dataclass(eq=False)
class _Attempt:
    generation_id: int
    secret_provider: object = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    timed_out: threading.Event = field(default_factory=threading.Event)
    worker: threading.Thread | None = None
    verified_host_key: bytes | None = None
    host_key_request: SftpHostKeyRequest | None = None
    host_key_decision: SftpHostKeyAction | None = None
    host_key_event: threading.Event = field(default_factory=threading.Event)
    auth_request: SftpAuthRequest | None = None
    auth_decision: SftpAuthDecision | None = None
    auth_event: threading.Event = field(default_factory=threading.Event)
    operation_event: threading.Event = field(default_factory=threading.Event)
    latest_listing: SftpListingRequest | None = None
    pending_listing: SftpListingRequest | None = None
    pending_operation: SftpOperationRequest | None = None
    active_operation: SftpOperationRequest | None = None
    orphan_job: _OrphanJob | None = None
    operation_outbox: SftpOperationResult | None = None
    transfer_queue: TransferQueue = field(kw_only=True)
    transfer_run: _TransferRun | None = None
    transfer_delivery_scheduled: bool = False
    transfer_progress_outbox: TransferProgress | None = None
    transfer_factory: TransferProgressFactory | None = None
    last_transfer_progress: TransferProgress | None = None
    transfer_timer: threading.Timer | None = None
    transfer_scheduled: bool = False
    last_transfer_publish: float = 0.0
    listing_outbox: SftpListingResult | None = None
    listing_timer: threading.Timer | None = None
    listing_scheduled: bool = False
    listing_done_delivered: bool = False
    last_listing_publish: float = 0.0
    final_sent: bool = False
    had_tree_transfer: bool = False
    tree_resource_lock: threading.Lock = field(default_factory=threading.Lock)
    resource_lock: threading.Lock = field(init=False)
    tree_close_worker: threading.Thread | None = None
    discard_transfer_results: bool = False
    route_deadline: float | None = None
    prompt_pause_active: bool = False
    connect_started: float = field(default_factory=time.monotonic)
    connect_step: str = "previous_cleanup"
    route_stage: SftpConnectStage | None = None
    route_stage_index: int | None = None
    owner: _AttemptNet = field(init=False)

    def __post_init__(self) -> None:
        self.owner = _AttemptNet()
        self.resource_lock = self.owner.lock

    @property
    def raw_socket(self) -> socket.socket | None:
        return self.owner.raw_socket

    @property
    def transport(self) -> paramiko.Transport | None:
        return self.owner.transport

    @property
    def transport_thread(self) -> paramiko.Transport | None:
        return self.owner.transport_thread

    @property
    def sftp(self):
        return self.owner.sftp

    @sftp.setter
    def sftp(self, value) -> None:
        """Assigning None detaches without closing; a rejected client is closed by the owner."""
        if value is None:
            self.owner.clear_sftp()
        else:
            self.owner.adopt_sftp(value)


def _key_requires_passphrase(path) -> bool:
    data = None
    lines = None
    encoded = None
    decoded = None
    message = None
    try:
        data = Path(path).expanduser().read_bytes()
        if b"-----BEGIN ENCRYPTED PRIVATE KEY-----" in data \
                or b"Proc-Type: 4,ENCRYPTED" in data:
            return True
        marker = b"-----BEGIN OPENSSH PRIVATE KEY-----"
        if marker not in data:
            return False
        lines = data.splitlines()
        start = lines.index(marker)
        end = lines.index(b"-----END OPENSSH PRIVATE KEY-----", start + 1)
        encoded = b"".join(lines[start + 1:end])
        decoded = base64.b64decode(encoded, validate=True)
        magic = b"openssh-key-v1\0"
        if not decoded.startswith(magic):
            raise ValueError("Invalid OpenSSH private key header")
        message = paramiko.Message(decoded[len(magic):])
        cipher_name = message.get_text()
        return cipher_name != "none"
    finally:
        data = None
        lines = None
        encoded = None
        decoded = None
        message = None


class SftpService(_SftpListing, _SftpCrud, _SftpTransfers):
    def __init__(self, snapshot: SessionSnapshot, on_result, dispatch,
                 on_host_key_request=None, on_auth_request=None, *,
                 timeouts: SftpTimeouts | None = None, known_hosts_path=None,
                 system_known_hosts_paths=None, user_known_hosts_paths=None,
                 on_listing_result=None, on_operation_result=None,
                 on_transfer_progress=None, on_transfer_result=None,
                 owner_id: str | None = None, registry_path=None,
                 route_plan: ConnectionPlan | None = None,
                 route_deadline_s: float | None = None):
        if route_plan is None:
            route_plan = ConnectionPlan(target=snapshot)
        elif not isinstance(route_plan, ConnectionPlan) \
                or route_plan.target != snapshot:
            raise ValueError("route_plan должен быть ConnectionPlan со snapshot == target")
        if route_deadline_s is None:
            route_deadline_s = DEFAULT_ROUTE_DEADLINE_S
        elif isinstance(route_deadline_s, bool) \
                or not isinstance(route_deadline_s, (int, float)) \
                or route_deadline_s <= 0:
            raise ValueError("route_deadline_s: positive number expected")
        self.route_plan = route_plan
        self._route_deadline_s = float(route_deadline_s)
        self.snapshot = snapshot
        self.profile_kind = "unknown"
        self.session_id = uuid4().hex
        self._owner_id = owner_id
        self._upload_registry = (UploadRegistry(Path(registry_path))
                                 if registry_path is not None else None)
        self._on_result = on_result
        self._dispatch = dispatch
        self._on_host_key_request = on_host_key_request
        self._on_auth_request = on_auth_request
        self._on_listing_result = on_listing_result
        self._on_operation_result = on_operation_result
        self._on_transfer_progress = on_transfer_progress
        self._on_transfer_result = on_transfer_result
        self._timeouts = timeouts or SftpTimeouts()
        self._known_hosts_path = known_hosts_path
        self._system_known_hosts_paths = system_known_hosts_paths
        self._user_known_hosts_paths = user_known_hosts_paths
        self._lock = threading.Lock()
        self._state = SftpState.DISCONNECTED
        self._generation_id = 0
        self._navigation_generation = 0
        self._current_path: str | None = None
        self._current_path_generation: int | None = None
        self._attempts: set[_Attempt] = set()
        self._helpers: set[threading.Thread] = set()
        self._close_requested = False

    @property
    def state(self) -> SftpState:
        with timed_lock(self._lock, "SftpService._lock"):
            return self._state

    @property
    def generation_id(self) -> int:
        with timed_lock(self._lock, "SftpService._lock"):
            return self._generation_id

    @property
    def navigation_generation(self) -> int:
        with timed_lock(self._lock, "SftpService._lock"):
            return self._navigation_generation

    @property
    def current_path(self) -> str | None:
        with timed_lock(self._lock, "SftpService._lock"):
            return self._current_path

    @staticmethod
    def _transfers_pending_locked(attempt: _Attempt) -> bool:
        queue = attempt.transfer_queue
        return queue.open_count > 0 or queue.result_count > 0

    @property
    def orphan_cleanup_available(self) -> bool:
        return self._upload_registry is not None

    @property
    def has_pending_transfers(self) -> bool:
        with timed_lock(self._lock, "SftpService._lock"):
            attempt = self._current_attempt_locked()
            return attempt is not None and attempt.transfer_queue.open_count > 0

    def submit_orphan_cleanup(self, context: OrphanContext, callback, *, candidates=None) -> bool:
        if self._upload_registry is None or (candidates is not None and not (
                0 < len(candidates) <= MAX_CANDIDATES
                and len(set(candidates)) == len(candidates))):
            return False
        with timed_lock(self._lock, "SftpService._lock"):
            attempt = self._current_attempt_locked()
            if attempt is None or not self._orphan_context_locked(attempt, context) \
                    or attempt.orphan_job is not None or attempt.pending_operation is not None \
                    or attempt.active_operation is not None or self._transfers_pending_locked(attempt):
                return False
            attempt.orphan_job = _OrphanJob(context, candidates, callback)
            attempt.operation_event.set()
        return True

    def _orphan_context_locked(self, attempt: _Attempt, context: OrphanContext) -> bool:
        return not self._close_requested and not attempt.cancel_event.is_set() \
            and self._state is SftpState.CONNECTED and attempt.verified_host_key is not None \
            and (context.session_id, context.generation, context.navigation, context.directory) == (
                self.session_id, self._generation_id, self._navigation_generation, self._current_path) \
            and self._current_path_generation == context.navigation

    def _run_orphan_job(self, attempt: _Attempt, job: _OrphanJob) -> None:
        sftp, transport = attempt.sftp, attempt.transport
        context = job.context
        result = error = fatal = None

        def current():
            with timed_lock(self._lock, "SftpService._lock"):
                if attempt.orphan_job is not job or not self._orphan_context_locked(attempt, context):
                    raise make_sftp_error(SftpErrorCode.CANCELLED)

        def connection_error(exc):
            return transfer_connection_error(exc, sftp, transport)

        try:
            current()
            scope = self._remote_scope(attempt, context.directory.encode("utf-8"))
            if job.candidates is None:
                result = self._upload_registry.discover(sftp, scope, current)
            else:
                result, failure = self._upload_registry.remove(
                    sftp, scope, job.candidates, current, connection_error)
                if failure is not None:
                    raise failure
        except Exception as exc:
            code = connection_error(exc)
            if code is not None:
                fatal = error = make_sftp_error(code)
            elif isinstance(exc, SftpError):
                error = exc
            elif isinstance(exc, RegistryError):
                error = make_sftp_error(SftpErrorCode.UPLOAD_REGISTRY_FAILED)
            else:
                error = self._operation_path_error(exc)
        finally:
            with timed_lock(self._lock, "SftpService._lock"):
                if attempt.orphan_job is job:
                    attempt.orphan_job = None
        if fatal is not None:
            self._fail_connected(attempt, fatal, preserve_listing=True)

        def deliver():
            with timed_lock(self._lock, "SftpService._lock"):
                if self._close_requested or context.generation != self._generation_id \
                        or context.navigation != self._navigation_generation:
                    return
            try:
                job.callback(result, error)
            except Exception as exc:
                _LOG.error("SFTP orphan cleanup callback failed: %s", type(exc).__name__)

        try:
            self._dispatch(deliver)
        except Exception:
            _LOG.error("SFTP orphan cleanup dispatch failed")

    def submit_transfer(self, request: TransferRequest) -> TransferResult | None:
        result = self._submit_transfer(request)
        if result and result.error:
            _LOG.warning("Transfer refused reason=%s", result.error.code.value)
        return result

    def _submit_transfer(self, request: TransferRequest) -> TransferResult | None:
        if not isinstance(request, TransferRequest):
            raise make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
        try:
            validate_transfer_request(request)
        except SftpError as error:
            return transfer_error_result(request, error)
        with timed_lock(self._lock, "SftpService._lock"):
            attempt = self._current_attempt_locked()
            error = None
            if request.session_id != self.session_id \
                    or request.generation_id != self._generation_id \
                    or self._state is not SftpState.CONNECTED \
                    or attempt is None or self._close_requested or attempt.cancel_event.is_set():
                error = make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
            elif request.kind is not TransferKind.FILE \
                    and not self._transfer_destination_matches_locked(attempt, request):
                error = make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
            elif self._transfer_result_backpressure_locked():
                error = make_sftp_error(SftpErrorCode.OPERATION_BUSY)
            elif attempt.pending_operation is not None \
                    or attempt.active_operation is not None \
                    or attempt.orphan_job is not None \
                    or attempt.operation_outbox is not None:
                error = make_sftp_error(SftpErrorCode.OPERATION_BUSY)
            if error is not None:
                return transfer_error_result(request, error)
            rejected = attempt.transfer_queue.enqueue(request)
            if rejected is not None:
                return rejected
            attempt.operation_event.set()
        return None

    def transfer_admissible_capacity(self, *, kind: TransferKind = TransferKind.FILE) -> int:
        with timed_lock(self._lock, "SftpService._lock"):
            attempt = self._current_attempt_locked()
            if attempt is None or self._state is not SftpState.CONNECTED \
                    or self._close_requested:
                return 0
            if self._transfer_result_backpressure_locked():
                return 0
            return attempt.transfer_queue.admissible_capacity

    def _transfer_result_backpressure_locked(self) -> bool:
        # A reconnect must not reset backpressure for authoritative results.
        undelivered = 0
        for attempt in self._attempts:
            undelivered += attempt.transfer_queue.result_count
            if undelivered >= TRANSFER_QUEUE_CAPACITY:
                return True
        return False

    def _transfer_destination_matches_locked(self, attempt: _Attempt,
                                             request: TransferRequest) -> bool:
        if request.kind is TransferKind.FILE and self._owner_id is None:
            return True
        return request.owner_id == self._owner_id \
            and request.navigation_generation == self._navigation_generation \
            and request.navigation_generation == self._current_path_generation \
            and request.parent_path == self._current_path \
            and not attempt.cancel_event.is_set()

    def submit_transfers(self, requests: tuple[TransferRequest, ...]
                         ) -> tuple[SftpErrorCode | None, int | None]:
        if not requests:
            return SftpErrorCode.TRANSFER_FAILED, None
        try:
            for request in requests:
                validate_transfer_request(request)
        except SftpError as error:
            return error.code, None
        with timed_lock(self._lock, "SftpService._lock"):
            attempt = self._current_attempt_locked()
            if attempt is None or self._state is not SftpState.CONNECTED \
                    or self._close_requested or attempt.cancel_event.is_set() or any(
                        request.session_id != self.session_id
                        or request.generation_id != self._generation_id
                        or request.navigation_generation != self._navigation_generation
                        or not self._transfer_destination_matches_locked(attempt, request)
                        for request in requests):
                return SftpErrorCode.TRANSFER_FAILED, None
            if attempt.pending_operation is not None \
                    or attempt.active_operation is not None \
                    or attempt.orphan_job is not None \
                    or attempt.operation_outbox is not None:
                return SftpErrorCode.OPERATION_BUSY, None
            if self._transfer_result_backpressure_locked():
                return SftpErrorCode.OPERATION_BUSY, 0
            error, free = attempt.transfer_queue.enqueue_many(requests)
            if error is None:
                attempt.operation_event.set()
            return error, free

    def cancel_transfer(self, transfer_id: str) -> bool:
        if not isinstance(transfer_id, str) or not transfer_id:
            return False
        progress = None
        queued_cancelled = False
        with timed_lock(self._lock, "SftpService._lock"):
            attempt = self._current_attempt_locked()
            if attempt is None or self._state is not SftpState.CONNECTED \
                    or self._close_requested:
                return False
            run = attempt.transfer_run
            if run is not None and run.item.item_id == transfer_id \
                    and run.finishing:
                return False
            if not attempt.transfer_queue.cancel(transfer_id):
                return False
            if run is None or run.item.item_id != transfer_id:
                queued_cancelled = True
            else:
                if run.tree is not None:
                    self._set_tree_stop_deadline_locked(
                        run, time.monotonic() + self._timeouts.stop)
                current = attempt.last_transfer_progress
                if current is not None:
                    progress = replace(
                        current, state=TransferState.CANCELLING,
                        bytes_per_second=None)
        if progress is not None:
            self._queue_transfer_progress(
                attempt, run, progress, immediate=run.tree is None)
        if queued_cancelled:
            self._schedule_transfer_results(attempt)
            return True
        self._start_helper(
            self._cancel_transfer_in_background, (attempt, run),
            f"sftp-transfer-cancel-{self.session_id[:8]}-"
            f"g{attempt.generation_id}")
        return True

    def is_transfer_finishing(self, transfer_id: str) -> bool:
        if not isinstance(transfer_id, str) or not transfer_id:
            return False
        with timed_lock(self._lock, "SftpService._lock"):
            attempt = self._current_attempt_locked()
            run = attempt.transfer_run if attempt is not None else None
            return run is not None and run.item.item_id == transfer_id \
                and run.finishing

    @property
    def has_active_worker(self) -> bool:
        with timed_lock(self._lock, "SftpService._lock"):
            return self._has_active_locked()

    def _has_active_locked(self) -> bool:
        active = False
        for helper in list(self._helpers):
            if helper.is_alive():
                active = True
            else:
                self._helpers.discard(helper)
        for attempt in list(self._attempts):
            alive = attempt.worker is not None and attempt.worker.is_alive()
            resources = attempt.owner.has_resources
            closing = attempt.tree_close_worker is not None \
                and attempt.tree_close_worker.is_alive()
            transport_alive = attempt.owner.any_transport_alive()
            if alive or resources or closing or attempt.tree_resource_lock.locked() \
                    or transport_alive:
                active = True
            elif not attempt.transfer_queue.result_count:
                self._attempts.discard(attempt)
        return active

    def connect(self, secret_provider=None) -> int:
        _LOG.debug("SFTP connect requested route=%s hops=%d",
                   "direct" if self.route_plan.is_direct else "routed", len(self.route_plan.hops))
        result = None
        with timed_lock(self._lock, "SftpService._lock"):
            if self._close_requested or self._state in (
                    SftpState.CONNECTING, SftpState.CONNECTED,
                    SftpState.CLOSING, SftpState.CLOSED):
                return self._generation_id
            previous = list(self._attempts)
            generation, result = self._start_locked(secret_provider, previous)
        if result is not None:
            self._publish(result)
        return generation

    def reconnect(self, secret_provider=None) -> int:
        _LOG.debug("SFTP reconnect requested route=%s hops=%d",
                   "direct" if self.route_plan.is_direct else "routed", len(self.route_plan.hops))
        result = None
        with timed_lock(self._lock, "SftpService._lock"):
            if self._close_requested or self._state in (SftpState.CLOSING, SftpState.CLOSED):
                return self._generation_id
            previous = list(self._attempts)
            deadline = time.monotonic() + self._timeouts.stop
            for attempt in previous:
                attempt.cancel_event.set()
                run = attempt.transfer_run
                if run is not None and run.tree is not None:
                    self._set_tree_stop_deadline_locked(run, deadline)
                attempt.pending_listing = None
                attempt.latest_listing = None
                attempt.pending_operation = None
                attempt.active_operation = None
                attempt.orphan_job = None
                attempt.operation_outbox = None
                self._abandon_transfers_locked(attempt)
                attempt.listing_outbox = None
                attempt.operation_event.set()
                self._unlock_host_key_locked(attempt)
                self._unlock_auth_locked(attempt)
            generation, result = self._start_locked(secret_provider, previous)
        if result is not None:
            self._publish(result)
        for attempt in previous:
            self._schedule_transfer_results(attempt)
        return generation

    def _start_locked(self, secret_provider, previous=()) -> tuple[int, SftpResult | None]:
        self._generation_id += 1
        self._navigation_generation += 1
        self._current_path = None
        self._current_path_generation = None
        generation = self._generation_id
        self._close_requested = False
        attempt = _Attempt(
            generation, secret_provider,
            transfer_queue=TransferQueue(self.session_id))
        self._attempts.add(attempt)
        self._state = SftpState.CONNECTING
        worker = threading.Thread(
            target=self._run_attempt,
            args=(attempt, list(previous)),
            name=f"sftp-connect-{self.session_id[:8]}-g{generation}",
            daemon=True,
        )
        attempt.worker = worker
        worker.start()
        return generation, None

    def cancel(self) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            if self._state is not SftpState.CONNECTING:
                return
            attempt = self._current_attempt_locked()
            if attempt is None:
                return
            attempt.cancel_event.set()
            self._unlock_host_key_locked(attempt)
            self._unlock_auth_locked(attempt)
            self._state = SftpState.CLOSING
        self._start_helper(
            self._cancel_in_background, (attempt,),
            f"sftp-cancel-{self.session_id[:8]}-g{attempt.generation_id}")

    def close(self) -> None:
        _LOG.debug("SFTP close requested generation=%d", self._generation_id)
        result = None
        with timed_lock(self._lock, "SftpService._lock"):
            if self._state is SftpState.CLOSED \
                    or (self._state is SftpState.CLOSING
                        and self._close_requested):
                return
            checkpoint_attempt = None
            checkpoint_run = None
            if self._state is SftpState.CONNECTED:
                current = self._current_attempt_locked()
                run = current.transfer_run if current is not None else None
                if run is not None and run.upload_temp is not None:
                    checkpoint_attempt, checkpoint_run = current, run
            self._close_requested = True
            self._state = SftpState.CLOSING
            self._navigation_generation += 1
            generation = self._generation_id
            attempts = list(self._attempts)
            for attempt in attempts:
                attempt.cancel_event.set()
                attempt.discard_transfer_results = True
                run = attempt.transfer_run
                if run is not None:
                    run.tree_stop_deadline = None
                    if not run.publishing and (run.tree is None or run.tree.rpc is not TreeRpc.RENAME):
                        attempt.transfer_queue.cancel(run.item.item_id)
                attempt.pending_listing = None
                attempt.latest_listing = None
                attempt.pending_operation = None
                attempt.active_operation = None
                attempt.orphan_job = None
                attempt.operation_outbox = None
                self._abandon_transfers_locked(attempt)
                attempt.listing_outbox = None
                attempt.operation_event.set()
                self._unlock_host_key_locked(attempt)
                self._unlock_auth_locked(attempt)
            if not attempts and not self._has_active_locked():
                self._state = SftpState.CLOSED
                result = self._result_locked(generation, SftpState.CLOSED)
        if result is not None:
            self._publish(result)
            return
        self._start_helper(
            self._close_in_background, (generation, attempts, checkpoint_attempt, checkpoint_run),
            f"sftp-close-{self.session_id[:8]}-g{generation}")

    def _start_helper(self, target, args, name) -> None:
        helper = threading.Thread(
            target=target, args=args, name=name, daemon=True)
        with timed_lock(self._lock, "SftpService._lock"):
            self._helpers.add(helper)
            helper.start()

    def _current_attempt_locked(self) -> _Attempt | None:
        for attempt in self._attempts:
            if attempt.generation_id == self._generation_id:
                return attempt
        return None

    @staticmethod
    def _unlock_host_key_locked(attempt: _Attempt) -> None:
        if attempt.host_key_request is not None \
                and attempt.host_key_decision is None:
            attempt.host_key_decision = SftpHostKeyAction.CANCEL
        attempt.host_key_event.set()

    @staticmethod
    def _unlock_auth_locked(attempt: _Attempt) -> None:
        if attempt.auth_request is not None and attempt.auth_decision is None:
            attempt.auth_decision = SftpAuthDecision(
                session_id="",
                generation_id=attempt.generation_id,
                request_id=attempt.auth_request.request_id,
                action=SftpAuthAction.CANCEL,
            )
        attempt.auth_event.set()

    def respond_to_host_key(self, decision: SftpHostKeyDecision) -> bool:
        if not isinstance(decision, SftpHostKeyDecision):
            return False
        with timed_lock(self._lock, "SftpService._lock"):
            attempt = self._current_attempt_locked()
            if self._state is not SftpState.CONNECTING \
                    or self._close_requested or attempt is None \
                    or attempt.cancel_event.is_set() \
                    or attempt.host_key_decision is not None:
                return False
            request = attempt.host_key_request
            if request is None or not isinstance(
                    decision.action, SftpHostKeyAction):
                return False
            if (decision.session_id, decision.generation_id,
                    decision.request_id, decision.fingerprint) != (
                        self.session_id, self._generation_id,
                        request.request_id, request.fingerprint):
                return False
            if request.kind is not SftpHostKeyKind.UNKNOWN \
                    and decision.action is not SftpHostKeyAction.CANCEL:
                return False
            attempt.host_key_decision = decision.action
            if request.kind is SftpHostKeyKind.UNKNOWN \
                    and decision.action is SftpHostKeyAction.CANCEL:
                attempt.cancel_event.set()
            attempt.host_key_event.set()
            return True

    def respond_to_auth(self, decision: SftpAuthDecision) -> bool:
        if not isinstance(decision, SftpAuthDecision):
            return False
        with timed_lock(self._lock, "SftpService._lock"):
            attempt = self._current_attempt_locked()
            if self._state is not SftpState.CONNECTING \
                    or self._close_requested or attempt is None \
                    or attempt.cancel_event.is_set() \
                    or attempt.auth_decision is not None:
                return False
            request = attempt.auth_request
            if request is None or not isinstance(
                    decision.action, SftpAuthAction):
                return False
            if (decision.session_id, decision.generation_id,
                    decision.request_id) != (
                        self.session_id, self._generation_id,
                        request.request_id):
                return False
            if decision.action is SftpAuthAction.SUBMIT \
                    and not isinstance(decision.secret, str):
                return False
            if decision.action is SftpAuthAction.CANCEL \
                    and decision.secret is not None:
                return False
            attempt.auth_decision = decision
            if decision.action is SftpAuthAction.CANCEL:
                attempt.cancel_event.set()
            attempt.auth_event.set()
            return True

    def _run_attempt(self, attempt: _Attempt, previous: list[_Attempt]) -> None:
        keep_connected = False
        _LOG.debug("SFTP worker started: generation=%d", attempt.generation_id)
        try:
            if not self._stop_previous(previous):
                raise make_sftp_error(SftpErrorCode.TIMEOUT)
            self._check_cancelled(attempt)
            if self.route_plan.is_direct:
                attempt.connect_step = "tcp"
                _LOG.debug("SFTP connect step: tcp generation=%d", attempt.generation_id)
                started = time.monotonic()
                self._open_socket(attempt)
                _LOG.debug("TCP connected elapsed_ms=%.1f", (time.monotonic() - started) * 1000)
                attempt.connect_step = "handshake"
                _LOG.debug("SFTP connect step: handshake generation=%d",
                           attempt.generation_id)
                started = time.monotonic()
                self._start_transport(attempt)
                _LOG.debug("SSH handshake completed elapsed_ms=%.1f", (time.monotonic() - started) * 1000)
                attempt.connect_step = "host_key"
                _LOG.debug("SFTP connect step: host_key generation=%d",
                           attempt.generation_id)
                self._check_host_key(attempt)
                self._check_cancelled(attempt)
                if self._upload_registry is not None:
                    key = attempt.transport.get_remote_server_key()
                    attempt.verified_host_key = hashlib.sha256(key.asbytes()).digest()
                attempt.connect_step = "auth"
                _LOG.debug("SFTP connect step: auth generation=%d method=%s",
                           attempt.generation_id, self.snapshot.auth_method.value)
                self._authenticate(attempt)
            else:
                self._connect_route(attempt)
            self._check_cancelled(attempt)
            attempt.connect_step = "session_open"
            _LOG.debug("SFTP connect step: session_open generation=%d",
                       attempt.generation_id)
            self._open_sftp(attempt)
            if not attempt.owner.commit():
                self._check_cancelled(attempt)
                raise make_sftp_error(
                    SftpErrorCode.TIMEOUT if attempt.timed_out.is_set()
                    else SftpErrorCode.CANCELLED)
            self._check_cancelled(attempt)
            keep_connected = self._complete(attempt, SftpState.CONNECTED, None)
            if not keep_connected:
                raise make_sftp_error(SftpErrorCode.CANCELLED)
            self._operations_loop(attempt)
        except SftpError as error:
            self._fail_attempt(attempt, error)
        except (socket.timeout, TimeoutError):
            self._fail_attempt(
                attempt, make_sftp_error(SftpErrorCode.TIMEOUT))
        except paramiko.AuthenticationException:
            self._fail_attempt(
                attempt, make_sftp_error(SftpErrorCode.AUTH_FAILED))
        except paramiko.SSHException:
            self._fail_attempt(
                attempt, make_sftp_error(SftpErrorCode.PROTOCOL))
        except (OSError, EOFError) as exc:
            _LOG.debug("SFTP network exception=%s errno=%s", type(exc).__name__,
                       exc.errno if isinstance(exc, OSError) and isinstance(exc.errno, int) else None)
            self._fail_attempt(
                attempt, make_sftp_error(SftpErrorCode.NETWORK))
        except Exception as exc:
            _LOG.debug("SFTP internal exception=%s stage=%s", type(exc).__name__, attempt.connect_step)
            self._fail_attempt(
                attempt, make_sftp_error(SftpErrorCode.INTERNAL))
        finally:
            attempt.secret_provider = None
            attempt.auth_decision = None
            if not keep_connected:
                self._close_resources(attempt)
            _LOG.debug("SFTP worker exited: generation=%d connected=%s",
                      attempt.generation_id, keep_connected)

    def _set_route_stage(self, attempt: _Attempt, stage_index: int,
                         stage: SftpConnectStage) -> None:
        attempt.route_stage_index = stage_index
        attempt.route_stage = stage
        attempt.connect_step = stage.value
        _LOG.debug("SFTP route stage=%s index=%d", stage.value, stage_index)

    def _route_remaining(self, attempt: _Attempt) -> float | None:
        if attempt.route_deadline is None:
            return None
        return attempt.route_deadline - time.monotonic()

    def _bounded_stage_timeout(self, attempt: _Attempt, budget: float) -> float:
        remaining = self._route_remaining(attempt)
        if remaining is None:
            return budget
        return max(0.001, min(budget, remaining))

    def _make_route_error(self, attempt: _Attempt, code: SftpErrorCode, *,
                          stage: SftpConnectStage | None = None,
                          stage_index: int | None = None,
                          channel_reason: int | None = None) -> SftpError:
        hop_count = len(self.route_plan.hops)
        resolved_index = (stage_index if stage_index is not None
                          else attempt.route_stage_index)
        resolved_stage = stage if stage is not None else attempt.route_stage
        if self.route_plan.is_direct or code is SftpErrorCode.CANCELLED \
                or resolved_index is None or resolved_stage is None:
            return make_sftp_error(code)
        hop_index = resolved_index if 0 <= resolved_index < hop_count else None
        snap = (self.route_plan.hops[resolved_index]
                if hop_index is not None else self.route_plan.target)
        endpoint = f"{snap.username}@{snap.host}:{snap.port}"
        base_message = make_sftp_error(code).message
        stage_label = _route_stage_label(resolved_stage)
        if hop_index is not None:
            message = _(
                "SFTP jump hop %(hop)d (%(endpoint)s) stage %(stage)s: %(error)s"
            ) % {
                "hop": hop_index + 1,
                "endpoint": endpoint,
                "stage": stage_label,
                "error": base_message,
            }
        else:
            message = _(
                "SFTP target (%(endpoint)s) stage %(stage)s: %(error)s"
            ) % {
                "endpoint": endpoint,
                "stage": stage_label,
                "error": base_message,
            }
        return SftpError(
            code, message, stage=resolved_stage, stage_index=resolved_index,
            hop_index=hop_index, channel_reason=channel_reason)

    def _contextualize_route_error(self, attempt: _Attempt,
                                   error: SftpError) -> SftpError:
        if self.route_plan.is_direct or error.code is SftpErrorCode.CANCELLED:
            return error
        resolved_index = (error.stage_index if error.stage_index is not None
                          else attempt.route_stage_index)
        resolved_stage = (error.stage if error.stage is not None
                          else attempt.route_stage)
        if resolved_index is None or resolved_stage is None:
            return error
        return self._make_route_error(
            attempt, error.code, stage=resolved_stage,
            stage_index=resolved_index, channel_reason=error.channel_reason)

    def _connect_route(self, attempt: _Attempt) -> None:
        plan = self.route_plan
        hop_count = len(plan.hops)
        stages = (*plan.hops, plan.target)
        attempt.route_deadline = time.monotonic() + self._route_deadline_s
        previous_transport = None
        for index, snap in enumerate(stages):
            self._check_cancelled(attempt)
            if index == 0:
                link = self._open_route_first_socket(attempt, snap)
                transport = paramiko.Transport(link)
                if not attempt.owner.adopt_hop_transport(0, transport):
                    self._check_cancelled(attempt)
                    raise self._make_route_error(
                        attempt,
                        SftpErrorCode.TIMEOUT if attempt.timed_out.is_set()
                        else SftpErrorCode.CANCELLED)
            else:
                transport = self._open_route_channel(
                    attempt, index, snap, previous_transport)
            self._negotiate_stage_transport(attempt, transport, snap)
            self._check_host_key_for(
                attempt, snap, transport, stage_index=index, hop_count=hop_count)
            self._check_cancelled(attempt)
            if index == hop_count and self._upload_registry is not None:
                key = transport.get_remote_server_key()
                attempt.verified_host_key = hashlib.sha256(key.asbytes()).digest()
            self._set_route_stage(attempt, index, SftpConnectStage.AUTH)
            _LOG.debug("SFTP route auth stage=%d method=%s generation=%d",
                       index, snap.auth_method.value, attempt.generation_id)
            self._authenticate_stage(
                attempt, snap, transport, stage_index=index, hop_count=hop_count)
            previous_transport = transport
        self._set_route_stage(attempt, hop_count, SftpConnectStage.SFTP_INIT)

    def _open_route_first_socket(self, attempt: _Attempt,
                                 snap: SessionSnapshot):
        self._set_route_stage(attempt, 0, SftpConnectStage.DNS)
        self._check_cancelled(attempt)
        try:
            addresses = socket.getaddrinfo(
                snap.host, snap.port, type=socket.SOCK_STREAM)
        except socket.gaierror:
            raise self._make_route_error(
                attempt, SftpErrorCode.NETWORK,
                stage=SftpConnectStage.DNS, stage_index=0) from None
        self._set_route_stage(attempt, 0, SftpConnectStage.TCP)
        self._check_cancelled(attempt)
        deadline = time.monotonic() + self._timeouts.tcp
        if attempt.route_deadline is not None:
            deadline = min(deadline, attempt.route_deadline)
        for family, kind, protocol, _, address in addresses:
            self._check_cancelled(attempt)
            raw_socket = socket.socket(family, kind, protocol)
            try:
                self._connect_socket(attempt, raw_socket, address, deadline)
                raw_socket.settimeout(self._timeouts.tcp)
                if not attempt.owner.adopt_hop_socket(0, raw_socket):
                    raw_socket = None
                    self._check_cancelled(attempt)
                    raise self._make_route_error(
                        attempt,
                        SftpErrorCode.TIMEOUT if attempt.timed_out.is_set()
                        else SftpErrorCode.CANCELLED,
                        stage=SftpConnectStage.TCP, stage_index=0)
                self._check_cancelled(attempt)
                return raw_socket
            except TimeoutError:
                if raw_socket is not None:
                    raw_socket.close()
                raise self._make_route_error(
                    attempt, SftpErrorCode.TIMEOUT,
                    stage=SftpConnectStage.TCP, stage_index=0) from None
            except OSError:
                if raw_socket is not None:
                    raw_socket.close()
            except BaseException:
                if raw_socket is not None:
                    raw_socket.close()
                raise
        raise self._make_route_error(
            attempt, SftpErrorCode.NETWORK,
            stage=SftpConnectStage.TCP, stage_index=0) from None

    def _open_route_channel(self, attempt: _Attempt, index: int,
                            snap: SessionSnapshot,
                            prev_transport: paramiko.Transport | None):
        hop_count = len(self.route_plan.hops)
        is_hop = index < hop_count
        self._set_route_stage(attempt, index, SftpConnectStage.CHANNEL)
        self._check_cancelled(attempt)
        if prev_transport is None or not prev_transport.is_active():
            raise self._make_route_error(attempt, SftpErrorCode.NETWORK)
        chan_timeout = self._bounded_stage_timeout(attempt, self._timeouts.tcp)
        watchdog = threading.Timer(
            chan_timeout, self._interrupt_for_timeout, args=(attempt,))
        watchdog.name = (
            f"sftp-channel-timeout-{self.session_id[:8]}-g{attempt.generation_id}")
        watchdog.daemon = True
        watchdog.start()
        channel = None
        channel_adopted = False
        try:
            channel = prev_transport.open_channel(
                "direct-tcpip", (snap.host, snap.port), _ROUTE_CHANNEL_ORIGIN,
                timeout=chan_timeout)
            channel.settimeout(self._timeouts.tcp)
            if is_hop:
                accepted = attempt.owner.adopt_hop_socket(index, channel)
            else:
                accepted = attempt.owner.adopt_target_link(channel)
            if not accepted:
                channel = None
                self._check_cancelled(attempt)
                raise self._make_route_error(
                    attempt,
                    SftpErrorCode.TIMEOUT if attempt.timed_out.is_set()
                    else SftpErrorCode.CANCELLED)
            channel_adopted = True
            transport = paramiko.Transport(channel)
            if is_hop:
                adopted_transport = attempt.owner.adopt_hop_transport(index, transport)
            else:
                adopted_transport = attempt.owner.adopt_transport(transport)
            if not adopted_transport:
                self._check_cancelled(attempt)
                raise self._make_route_error(
                    attempt,
                    SftpErrorCode.TIMEOUT if attempt.timed_out.is_set()
                    else SftpErrorCode.CANCELLED)
            self._check_cancelled(attempt)
            return transport
        except paramiko.ChannelException as exc:
            self._check_cancelled(attempt)
            if attempt.timed_out.is_set():
                raise self._make_route_error(
                    attempt, SftpErrorCode.TIMEOUT) from None
            reason = exc.code if type(getattr(exc, "code", None)) is int else None
            code = (SftpErrorCode.NETWORK if reason in (
                paramiko.OPEN_FAILED_CONNECT_FAILED,
                paramiko.OPEN_FAILED_RESOURCE_SHORTAGE) else SftpErrorCode.PROTOCOL)
            raise self._make_route_error(
                attempt, code, stage=SftpConnectStage.CHANNEL,
                stage_index=index, channel_reason=reason) from None
        except SftpError:
            raise
        except paramiko.SSHException:
            self._check_cancelled(attempt)
            if attempt.timed_out.is_set():
                code = SftpErrorCode.TIMEOUT
            elif not prev_transport.is_active():
                code = SftpErrorCode.NETWORK
            else:
                code = SftpErrorCode.PROTOCOL
            raise self._make_route_error(attempt, code) from None
        except (OSError, EOFError):
            self._check_cancelled(attempt)
            code = (SftpErrorCode.TIMEOUT if attempt.timed_out.is_set()
                    else SftpErrorCode.NETWORK)
            raise self._make_route_error(attempt, code) from None
        finally:
            watchdog.cancel()
            watchdog.join()
            if not channel_adopted and channel is not None:
                try:
                    channel.close()
                except Exception:
                    _LOG.error("SFTP route channel close failed", exc_info=False)

    def _negotiate_stage_transport(self, attempt: _Attempt,
                                   transport: paramiko.Transport,
                                   snap: SessionSnapshot) -> None:
        self._set_route_stage_if_route(
            attempt, SftpConnectStage.HANDSHAKE)
        transport.banner_timeout = self._timeouts.handshake
        transport.handshake_timeout = self._timeouts.handshake
        transport.auth_timeout = self._timeouts.auth
        prefer_saved_host_key_types(
            transport, snap.host, snap.port, self._load_known_hosts())
        self._check_cancelled(attempt)
        negotiated = _HandshakeEvent()
        deadline = time.monotonic() + self._timeouts.handshake
        if attempt.route_deadline is not None:
            deadline = min(deadline, attempt.route_deadline)
        transport.start_client(event=negotiated)
        # Use notification time so a late worker wakeup cannot replace the original failure.
        while not negotiated.is_set():
            if attempt.cancel_event.is_set():
                raise make_sftp_error(SftpErrorCode.CANCELLED)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            negotiated.wait(min(0.1, remaining))
        if attempt.cancel_event.is_set():
            raise make_sftp_error(SftpErrorCode.CANCELLED)
        if negotiated.completed_at is None or negotiated.completed_at >= deadline:
            self._interrupt_for_timeout(attempt)
            raise make_sftp_error(SftpErrorCode.TIMEOUT)
        if not transport.is_active():
            error = transport.get_exception()
            if isinstance(error, paramiko.SSHException):
                cause = error.__cause__ or error.__context__
                if isinstance(cause, (TimeoutError, EOFError, ConnectionError)):
                    raise cause
            if error is not None:
                raise error
            raise make_sftp_error(SftpErrorCode.PROTOCOL)

    def _set_route_stage_if_route(self, attempt: _Attempt,
                                  stage: SftpConnectStage) -> None:
        if not self.route_plan.is_direct and attempt.route_stage_index is not None:
            self._set_route_stage(attempt, attempt.route_stage_index, stage)

    def _load_known_hosts(self) -> KnownHostsSources:
        try:
            return load_known_hosts(
                self._known_hosts_path,
                system_paths=self._system_known_hosts_paths,
                user_paths=self._user_known_hosts_paths)
        except SftpError as error:
            if error.code is not SftpErrorCode.HOST_KEY_UNKNOWN:
                raise
            return KnownHostsSources()

    def _check_host_key(self, attempt: _Attempt) -> None:
        self._check_host_key_for(
            attempt, self.snapshot, attempt.transport, stage_index=None)

    def _check_host_key_for(self, attempt: _Attempt, snap: SessionSnapshot,
                            transport: paramiko.Transport, *,
                            stage_index: int | None,
                            hop_count: int = 0) -> None:
        if stage_index is not None:
            self._set_route_stage(attempt, stage_index, SftpConnectStage.HOST_KEY)
        self._check_cancelled(attempt)
        known_hosts = self._load_known_hosts()
        request = make_host_key_request(
            transport.get_remote_server_key(),
            snap.host,
            snap.port,
            known_hosts,
            session_id=self.session_id,
            generation_id=attempt.generation_id,
            request_id=uuid4().hex,
        )
        if request is None:
            _LOG.debug("SFTP host key verified generation=%d", attempt.generation_id)
            return
        if stage_index is not None:
            request = replace(
                request,
                hop_index=stage_index if stage_index < hop_count else None,
                stage_index=stage_index)
        _LOG.info("SFTP host key decision required: kind=%s", request.kind.value)
        if self._on_host_key_request is None:
            raise make_host_key_error(request.kind)
        self._wait_for_host_key(attempt, request, snap=snap, transport=transport)

    def _wait_for_host_key(self, attempt: _Attempt,
                           request: SftpHostKeyRequest, *,
                           snap: SessionSnapshot | None = None,
                           transport: paramiko.Transport | None = None) -> None:
        snap = self.snapshot if snap is None else snap
        transport = attempt.transport if transport is None else transport
        with timed_lock(self._lock, "SftpService._lock"):
            if attempt.cancel_event.is_set() or self._close_requested \
                    or attempt.generation_id != self._generation_id:
                raise make_sftp_error(SftpErrorCode.CANCELLED)
            attempt.host_key_decision = None
            attempt.host_key_event.clear()
            attempt.host_key_request = request
            attempt.prompt_pause_active = True
        try:
            self._publish_host_key_request(attempt, request)
            wait_started = time.monotonic()
            while not attempt.host_key_event.wait(_HOST_KEY_POLL_SECONDS):
                self._check_cancelled(attempt)
                if transport is None or not transport.is_active():
                    raise make_sftp_error(SftpErrorCode.NETWORK)
            wait_elapsed = time.monotonic() - wait_started
            if wait_elapsed > 0.1:
                _LOG.debug("Event wait exceeded 100 ms: event=host_key_decision "
                           "waiting_thread=%s wait_ms=%.1f",
                           threading.current_thread().name, wait_elapsed * 1000)
            with timed_lock(self._lock, "SftpService._lock"):
                action = attempt.host_key_decision
                attempt.host_key_request = None
                attempt.host_key_decision = None
                if attempt.route_deadline is not None:
                    # Waiting for user input consumes none of the active route budget.
                    attempt.route_deadline += time.monotonic() - wait_started
            self._check_cancelled(attempt)
        finally:
            with timed_lock(self._lock, "SftpService._lock"):
                attempt.prompt_pause_active = False
                if attempt.host_key_request is request:
                    attempt.host_key_request = None
                    attempt.host_key_decision = None

        _LOG.info("SFTP host key decision: kind=%s action=%s", request.kind.value,
                  action.value if action is not None else "none")
        if request.kind is not SftpHostKeyKind.UNKNOWN:
            raise make_host_key_error(request.kind)
        if action is SftpHostKeyAction.CANCEL:
            raise make_sftp_error(SftpErrorCode.CANCELLED)
        if action is SftpHostKeyAction.SAVE:
            self._check_cancelled(attempt)
            _LOG.debug("SFTP host key write started")
            append_known_host(
                self._known_hosts_path, snap.host,
                snap.port, transport.get_remote_server_key())
            _LOG.info("SFTP host key write finished")
            self._check_cancelled(attempt)
        if transport is None or not transport.is_active():
            raise make_sftp_error(SftpErrorCode.NETWORK)

    def _request_auth_secret(self, attempt: _Attempt, kind: SftpAuthKind,
                             number: int, *,
                             snap: SessionSnapshot | None = None,
                             transport: paramiko.Transport | None = None,
                             stage_index: int | None = None,
                             hop_count: int = 0) -> str:
        if self._on_auth_request is None:
            raise make_sftp_error(SftpErrorCode.AUTH_FAILED)
        snap = self.snapshot if snap is None else snap
        transport = attempt.transport if transport is None else transport
        request = SftpAuthRequest(
            session_id=self.session_id,
            generation_id=attempt.generation_id,
            request_id=uuid4().hex,
            kind=kind,
            host=snap.host,
            port=snap.port,
            username=snap.username,
            attempt=number,
            max_attempts=_MAX_AUTH_ATTEMPTS,
            retry=number > 1,
            hop_index=(stage_index
                       if stage_index is not None and stage_index < hop_count
                       else None),
            stage_index=stage_index,
        )
        with timed_lock(self._lock, "SftpService._lock"):
            if attempt.cancel_event.is_set() or self._close_requested \
                    or attempt.generation_id != self._generation_id:
                raise make_sftp_error(SftpErrorCode.CANCELLED)
            attempt.auth_decision = None
            attempt.auth_event.clear()
            attempt.auth_request = request
            attempt.prompt_pause_active = True
        try:
            _LOG.debug("SFTP auth input requested: kind=%s attempt=%d generation=%d",
                       kind.value, number, attempt.generation_id)
            self._publish_auth_request(attempt, request)
            wait_started = time.monotonic()
            while not attempt.auth_event.wait(_HOST_KEY_POLL_SECONDS):
                self._check_cancelled(attempt)
                if transport is None or not transport.is_active():
                    raise make_sftp_error(SftpErrorCode.NETWORK)
            wait_elapsed = time.monotonic() - wait_started
            if wait_elapsed > 0.1:
                _LOG.debug("Event wait exceeded 100 ms: event=auth_decision "
                           "waiting_thread=%s wait_ms=%.1f",
                           threading.current_thread().name, wait_elapsed * 1000)
            with timed_lock(self._lock, "SftpService._lock"):
                decision = attempt.auth_decision
                attempt.auth_decision = None
                attempt.auth_request = None
                if attempt.route_deadline is not None:
                    attempt.route_deadline += time.monotonic() - wait_started
            self._check_cancelled(attempt)
        finally:
            with timed_lock(self._lock, "SftpService._lock"):
                attempt.prompt_pause_active = False
                if attempt.auth_request is request:
                    attempt.auth_request = None
                    attempt.auth_decision = None
        _LOG.debug("SFTP auth input received: kind=%s attempt=%d action=%s",
                   kind.value, number,
                   decision.action.value if decision is not None else "none")
        if decision is None or decision.action is SftpAuthAction.CANCEL:
            raise make_sftp_error(SftpErrorCode.CANCELLED)
        secret = decision.secret
        decision = None
        return secret

    def _publish_auth_request(self, attempt: _Attempt,
                              request: SftpAuthRequest) -> None:
        def deliver() -> None:
            with timed_lock(self._lock, "SftpService._lock"):
                if self._state is not SftpState.CONNECTING \
                        or self._close_requested \
                        or attempt.generation_id != self._generation_id \
                        or attempt.auth_request is not request \
                        or attempt.auth_decision is not None:
                    return
            try:
                self._on_auth_request(request)
            except Exception:
                _LOG.error("SFTP auth request callback failed", exc_info=False)

        try:
            self._dispatch(deliver)
        except Exception:
            _LOG.error("SFTP auth request dispatch failed", exc_info=False)

    def _publish_host_key_request(self, attempt: _Attempt,
                                  request: SftpHostKeyRequest) -> None:
        def deliver() -> None:
            with timed_lock(self._lock, "SftpService._lock"):
                if self._state is not SftpState.CONNECTING \
                        or self._close_requested \
                        or attempt.generation_id != self._generation_id \
                        or attempt.host_key_request is not request \
                        or attempt.host_key_decision is not None:
                    return
            try:
                self._on_host_key_request(request)
            except Exception:
                _LOG.error("SFTP host key request callback failed",
                           exc_info=False)

        try:
            self._dispatch(deliver)
        except Exception:
            _LOG.error("SFTP host key request dispatch failed", exc_info=False)

    def _open_socket(self, attempt: _Attempt) -> None:
        attempt.connect_step = "dns"
        addresses = socket.getaddrinfo(self.snapshot.host, self.snapshot.port,
                                       type=socket.SOCK_STREAM)
        deadline = time.monotonic() + self._timeouts.tcp
        attempt.connect_step = "tcp"
        last_error = OSError(errno.EHOSTUNREACH, "No SSH address available")
        for family, kind, protocol, _, address in addresses:
            self._check_cancelled(attempt)
            raw_socket = socket.socket(family, kind, protocol)
            try:
                self._connect_socket(attempt, raw_socket, address, deadline)
                raw_socket.settimeout(self._timeouts.tcp)
                if not attempt.owner.adopt_socket(raw_socket):
                    raw_socket = None
                    self._check_cancelled(attempt)
                    raise make_sftp_error(
                        SftpErrorCode.TIMEOUT if attempt.timed_out.is_set()
                        else SftpErrorCode.CANCELLED)
                raw_socket = None
                self._check_cancelled(attempt)
                return
            except TimeoutError:
                if raw_socket is not None:
                    raw_socket.close()
                raise
            except OSError as error:
                if raw_socket is not None:
                    raw_socket.close()
                last_error = error
            except BaseException:
                if raw_socket is not None:
                    raw_socket.close()
                raise
        raise last_error

    def _connect_socket(self, attempt, raw_socket, address, deadline) -> None:
        raw_socket.setblocking(False)
        error = raw_socket.connect_ex(address)
        if error == 0:
            return
        if error != errno.EINPROGRESS:
            raise OSError(error, os.strerror(error))
        with selectors.DefaultSelector() as selector:
            selector.register(raw_socket, selectors.EVENT_WRITE)
            while True:
                self._check_cancelled(attempt)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("SFTP TCP connect expired")
                if selector.select(min(0.1, remaining)):
                    error = raw_socket.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if error:
                        raise OSError(error, os.strerror(error))
                    return

    def _start_transport(self, attempt: _Attempt) -> None:
        self._check_cancelled(attempt)
        raw_socket = attempt.raw_socket
        if raw_socket is None:
            raise make_sftp_error(SftpErrorCode.NETWORK)
        transport = paramiko.Transport(raw_socket)
        if not attempt.owner.adopt_transport(transport):
            self._check_cancelled(attempt)
            raise make_sftp_error(
                SftpErrorCode.TIMEOUT if attempt.timed_out.is_set()
                else SftpErrorCode.CANCELLED)
        self._negotiate_stage_transport(attempt, transport, self.snapshot)

    def _authenticate(self, attempt: _Attempt) -> None:
        self._authenticate_stage(
            attempt, self.snapshot, attempt.transport, stage_index=None)

    def _authenticate_stage(self, attempt: _Attempt, snap: SessionSnapshot,
                            transport: paramiko.Transport, *,
                            stage_index: int | None,
                            hop_count: int = 0) -> None:
        if snap.auth_method is AuthMethod.PASSWORD:
            self._authenticate_password(
                attempt, snap=snap, transport=transport,
                stage_index=stage_index, hop_count=hop_count)
        elif snap.auth_method is AuthMethod.KEY_FILE:
            self._authenticate_key_file(
                attempt, snap=snap, transport=transport,
                stage_index=stage_index, hop_count=hop_count)
        elif snap.auth_method is AuthMethod.SSH_AGENT:
            self._authenticate_agent(
                attempt, snap=snap, transport=transport)
        else:
            raise make_sftp_error(SftpErrorCode.UNSUPPORTED_AUTH)
        transport.set_keepalive(KEEPALIVE_INTERVAL_S)
        _LOG.info("SFTP auth succeeded: generation=%d method=%s stage_index=%s",
                  attempt.generation_id, snap.auth_method.value, stage_index)

    @staticmethod
    def _take_provider_secret(provider) -> str:
        try:
            take = getattr(provider, "take", None)
            if callable(take):
                secret = take()
            elif callable(provider):
                secret = provider()
            else:
                raise TypeError("secret provider is not callable")
            if not isinstance(secret, str):
                raise TypeError("secret provider must return str")
            return secret
        finally:
            provider = None

    def _wait_stage_event(self, attempt: _Attempt, event: threading.Event,
                          timeout: float, name: str) -> bool:
        """Poll for cancellation and deadlines even if Paramiko closes without notifying the waiter."""
        deadline = time.monotonic() + timeout
        while True:
            self._check_cancelled(attempt)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return event.is_set()
            if event.wait(min(0.1, remaining)):
                return True

    def _await_auth(self, attempt: _Attempt,
                    authenticated: threading.Event, *,
                    transport: paramiko.Transport | None = None) -> bool:
        transport = attempt.transport if transport is None else transport
        if not self._wait_stage_event(
                attempt, authenticated,
                self._bounded_stage_timeout(attempt, self._timeouts.auth),
                "authentication"):
            self._interrupt_for_timeout(attempt)
            raise make_sftp_error(SftpErrorCode.TIMEOUT)
        self._check_cancelled(attempt)
        return transport.is_authenticated()

    def _check_auth_transport(self, attempt: _Attempt, *,
                              transport: paramiko.Transport | None = None) -> None:
        self._check_cancelled(attempt)
        transport = attempt.transport if transport is None else transport
        if transport is None or not transport.is_active():
            raise make_sftp_error(SftpErrorCode.NETWORK)

    def _authenticate_password(self, attempt: _Attempt, *,
                               snap: SessionSnapshot | None = None,
                               transport: paramiko.Transport | None = None,
                               stage_index: int | None = None,
                               hop_count: int = 0) -> None:
        snap = self.snapshot if snap is None else snap
        transport = attempt.transport if transport is None else transport
        provider = attempt.secret_provider
        attempt.secret_provider = None
        for number in range(1, _MAX_AUTH_ATTEMPTS + 1):
            self._check_auth_transport(attempt, transport=transport)
            secret = None
            authenticated = None
            try:
                if number == 1 and provider is not None:
                    secret = self._take_provider_secret(provider)
                    provider = None
                else:
                    secret = self._request_auth_secret(
                        attempt, SftpAuthKind.PASSWORD, number,
                        snap=snap, transport=transport,
                        stage_index=stage_index, hop_count=hop_count)
                self._check_auth_transport(attempt, transport=transport)
                authenticated = threading.Event()
                try:
                    transport.auth_password(
                        snap.username, secret, event=authenticated,
                        fallback=False)
                except paramiko.AuthenticationException:
                    authenticated = None
                if authenticated is not None and self._await_auth(
                        attempt, authenticated, transport=transport):
                    return
            finally:
                secret = None
                authenticated = None
            self._check_auth_transport(attempt, transport=transport)
            # Asking again is useless when the server never checked the password.
            if isinstance(transport.get_exception(), paramiko.BadAuthenticationType):
                raise make_sftp_error(SftpErrorCode.UNSUPPORTED_AUTH)
        raise make_sftp_error(SftpErrorCode.AUTH_FAILED)

    def _authenticate_key_file(self, attempt: _Attempt, *,
                               snap: SessionSnapshot | None = None,
                               transport: paramiko.Transport | None = None,
                               stage_index: int | None = None,
                               hop_count: int = 0) -> None:
        snap = self.snapshot if snap is None else snap
        transport = attempt.transport if transport is None else transport
        key = self._load_private_key(
            attempt, snap=snap, transport=transport,
            stage_index=stage_index, hop_count=hop_count)
        try:
            self._check_auth_transport(attempt, transport=transport)
            authenticated = threading.Event()
            try:
                transport.auth_publickey(
                    snap.username, key, event=authenticated)
            except paramiko.AuthenticationException:
                authenticated = None
            if authenticated is not None and self._await_auth(
                    attempt, authenticated, transport=transport):
                return
        finally:
            key = None
        raise make_sftp_error(SftpErrorCode.AUTH_FAILED)

    def _load_private_key(self, attempt: _Attempt, *,
                          snap: SessionSnapshot | None = None,
                          transport: paramiko.Transport | None = None,
                          stage_index: int | None = None,
                          hop_count: int = 0):
        snap = self.snapshot if snap is None else snap
        try:
            encrypted = _key_requires_passphrase(snap.key_path)
        except Exception:
            raise make_sftp_error(SftpErrorCode.KEY_FILE_ERROR) from None
        if not encrypted:
            try:
                return paramiko.PKey.from_path(snap.key_path)
            except Exception:
                raise make_sftp_error(SftpErrorCode.KEY_FILE_ERROR) from None

        requests = 1
        passphrase = self._request_auth_secret(
            attempt, SftpAuthKind.PASSPHRASE, requests, snap=snap,
            transport=transport, stage_index=stage_index, hop_count=hop_count)
        while True:
            encoded = None
            try:
                encoded = passphrase.encode("utf-8")
                # Paramiko 5 renamed the second parameter to password.
                return paramiko.PKey.from_path(snap.key_path, encoded)
            except ValueError:
                if requests >= _MAX_AUTH_ATTEMPTS:
                    raise make_sftp_error(SftpErrorCode.AUTH_FAILED) from None
            except Exception:
                raise make_sftp_error(SftpErrorCode.KEY_FILE_ERROR) from None
            finally:
                passphrase = None
                encoded = None
            requests += 1
            passphrase = self._request_auth_secret(
                attempt, SftpAuthKind.PASSPHRASE, requests, snap=snap,
                transport=transport, stage_index=stage_index, hop_count=hop_count)

    def _authenticate_agent(self, attempt: _Attempt, *,
                            snap: SessionSnapshot | None = None,
                            transport: paramiko.Transport | None = None) -> None:
        snap = self.snapshot if snap is None else snap
        transport = attempt.transport if transport is None else transport
        agent = None
        try:
            try:
                agent = paramiko.Agent()
                keys = tuple(agent.get_keys())
            except (OSError, paramiko.SSHException):
                raise make_sftp_error(SftpErrorCode.AGENT_ERROR) from None
            if not keys:
                raise make_sftp_error(SftpErrorCode.AGENT_ERROR)
            for key in keys[:_MAX_AUTH_ATTEMPTS]:
                self._check_auth_transport(attempt, transport=transport)
                authenticated = threading.Event()
                try:
                    transport.auth_publickey(
                        snap.username, key, event=authenticated)
                except paramiko.AuthenticationException:
                    authenticated = None
                if authenticated is not None and self._await_auth(
                        attempt, authenticated, transport=transport):
                    return
                self._check_auth_transport(attempt, transport=transport)
            raise make_sftp_error(SftpErrorCode.AUTH_FAILED)
        finally:
            if agent is not None:
                try:
                    agent.close()
                except Exception:
                    _LOG.error("SFTP agent close failed", exc_info=False)

    def _operations_loop(self, attempt: _Attempt) -> None:
        self._submit_listing(
            start_path(self.snapshot.initial_sftp_path), resolve_relative=False)
        while True:
            with timed_lock(self._lock, "SftpService._lock"):
                if attempt.cancel_event.is_set() or self._close_requested \
                        or attempt.generation_id != self._generation_id \
                        or self._state is not SftpState.CONNECTED:
                    return
                operation = attempt.pending_operation
                orphan_job = attempt.orphan_job
                run = None
                if operation is None and orphan_job is None and attempt.transfer_run is None:
                    item = attempt.transfer_queue.take_next()
                    if item is not None:
                        run = attempt.transfer_run = _TransferRun(item)
                        if item.request.kind is not TransferKind.FILE:
                            run.tree = TreeLedger()
                            attempt.had_tree_transfer = True
                        attempt.last_transfer_progress = None
                request = attempt.pending_listing
                if operation is None and orphan_job is None and run is None and request is None:
                    attempt.operation_event.clear()
            if operation is None and orphan_job is None and run is None and request is None:
                wait_for_event(attempt.operation_event, None, "operation_available")
                continue
            if operation is not None:
                with timed_lock(self._lock, "SftpService._lock"):
                    if attempt.pending_operation is operation:
                        attempt.pending_operation = None
                        attempt.active_operation = operation
                self._run_operation(attempt, operation)
                continue
            if orphan_job is not None:
                self._run_orphan_job(attempt, orphan_job)
                continue
            if run is not None:
                self._run_transfer(attempt, run)
                continue
            with timed_lock(self._lock, "SftpService._lock"):
                if attempt.pending_listing is request:
                    attempt.pending_listing = None
            self._run_listing(attempt, request)

    def _check_transfer_active(self, attempt: _Attempt,
                               run: _TransferRun) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            active = not attempt.cancel_event.is_set() \
                and not self._close_requested \
                and attempt.generation_id == self._generation_id \
                and attempt.transfer_run is run \
                and run.item.state in _TRANSFER_COPYING_STATES \
                and self._state is SftpState.CONNECTED
        if not active:
            raise make_sftp_error(SftpErrorCode.CANCELLED)

    def _claim_transfer_success(self, attempt: _Attempt, run: _TransferRun,
                                result: TransferResult) -> bool:
        with timed_lock(self._lock, "SftpService._lock"):
            # The admitted publication reply remains authoritative even after a reconnect.
            accepted, timer = self._finish_transfer_locked(attempt, run, result)
        return self._announce_transfer_end(attempt, accepted, timer)

    def _finish_transfer_locked(self, attempt: _Attempt, run: _TransferRun,
                                result: TransferResult
                                ) -> tuple[bool, threading.Timer | None]:
        if attempt.transfer_run is not run \
                or not attempt.transfer_queue.finish(run.item.item_id, result):
            return False, None
        return True, self._stop_transfer_progress_locked(attempt)

    def _announce_transfer_end(self, attempt: _Attempt, accepted: bool,
                               timer: threading.Timer | None) -> bool:
        if not accepted:
            return False
        if timer is not None:
            timer.cancel()
        self._schedule_transfer_results(attempt)
        return True

    @staticmethod
    def _stop_transfer_progress_locked(attempt: _Attempt):
        attempt.transfer_progress_outbox = None
        attempt.transfer_scheduled = False
        timer = attempt.transfer_timer
        attempt.transfer_timer = None
        return timer

    def _abandon_transfers_locked(self, attempt: _Attempt) -> None:
        attempt.transfer_queue.fail_all_queued(
            make_sftp_error(SftpErrorCode.RECONNECT_REQUIRED))
        if self._close_requested:
            attempt.transfer_queue.take_results()
        timer = self._stop_transfer_progress_locked(attempt)
        attempt.transfer_factory = None
        if timer is not None:
            timer.cancel()

    def _fail_queued_transfers(self, attempt: _Attempt) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            failed = attempt.transfer_queue.fail_all_queued(
                make_sftp_error(SftpErrorCode.RECONNECT_REQUIRED))
        if failed:
            self._schedule_transfer_results(attempt)

    def _run_transfer(self, attempt: _Attempt, run: _TransferRun) -> None:
        started = time.monotonic()
        _LOG.debug("Transfer started direction=%s kind=%s generation=%d",
                   run.item.request.direction.value, run.item.request.kind.value, attempt.generation_id)
        try:
            if run.tree is None:
                self._run_transfer_operation(attempt, run)
            elif run.item.request.kind is TransferKind.RECURSIVE_DOWNLOAD:
                TreeDownload(self, attempt, run).run()
            else:
                self._run_tree_upload(attempt, run)
        finally:
            if run.upload_temp is not None:
                run.upload_temp.close()
            with timed_lock(self._lock, "SftpService._lock"):
                if attempt.transfer_run is run:
                    attempt.transfer_run = None
            run.done_event.set()

        result = run.item.terminal_result
        if result is not None:
            summary = result.tree_summary
            details = ""
            if summary:
                details = (f" published_files={summary.published_files}"
                           f" skipped={sum(n for _, n in summary.skipped)}"
                           f" failures={sum(n for _, n in summary.failures)}"
                           f" unknown_publication={summary.unknown_publication}")
            level = (logging.ERROR if result.state in (TransferState.FAILED, TransferState.CANCEL_FAILED)
                     else logging.INFO)
            _LOG.log(level, "Transfer direction=%s kind=%s result=%s reason=%s bytes=%d "
                     "expected_bytes=%d partial=%s elapsed_ms=%.1f%s",
                     result.direction.value, run.item.request.kind.value, result.state.value,
                     result.error.code.value if result.error else "none", result.bytes_transferred,
                     result.total_bytes, result.partial_state.value,
                     (time.monotonic() - started) * 1000, details)

    def _remote_scope(self, attempt: _Attempt, directory: bytes) -> RemoteScope:
        # Registry scope binds the verified target identity independently of the hop chain.
        profile = "" if self.profile_kind == "temporary" else self.snapshot.server_id
        return RemoteScope(profile, self.snapshot.host, self.snapshot.port,
                           self.snapshot.username, attempt.verified_host_key, directory)

    def _tree_active_locked(self, attempt: _Attempt, run: _TransferRun) -> bool:
        return attempt.transfer_run is run \
            and run.item.state in _TRANSFER_COPYING_STATES \
            and not self._close_requested and not attempt.cancel_event.is_set() \
            and attempt.generation_id == self._generation_id \
            and self._state is SftpState.CONNECTED

    def _check_tree_active(self, attempt: _Attempt, run: _TransferRun) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            active = self._tree_active_locked(attempt, run)
        if not active:
            raise TreeStopped()

    @staticmethod
    def _set_tree_stop_deadline_locked(run: _TransferRun, deadline: float) -> None:
        if run.tree_stop_deadline is None or deadline < run.tree_stop_deadline:
            run.tree_stop_deadline = deadline

    @staticmethod
    def _tree_can_account_locked(run: _TransferRun) -> bool:
        return run.item.state not in TERMINAL_STATES and (
            run.tree_stop_deadline is None or time.monotonic() < run.tree_stop_deadline)

    def _finish_tree_locked(self, attempt: _Attempt, run: _TransferRun,
                            error: SftpErrorCode | None = None, *,
                            timed_out: bool = False
                            ) -> tuple[bool, threading.Timer | None]:
        if attempt.transfer_run is not run or run.item.state in TERMINAL_STATES:
            return False, None
        timed_out |= not self._tree_can_account_locked(run)
        if timed_out:
            error = (SftpErrorCode.CANCEL_TIMEOUT if
                     run.item.state is QueueItemState.CANCELLING
                     and not self._close_requested else SftpErrorCode.TIMEOUT)
        tree = run.tree
        if run.item.state is QueueItemState.CANCELLING:
            state = TransferState.CANCEL_FAILED if timed_out else TransferState.CANCELLED
            error = (error or SftpErrorCode.CANCEL_TIMEOUT) if timed_out else None
        else:
            if error is None and (attempt.cancel_event.is_set()
                                  or attempt.generation_id != self._generation_id):
                error = SftpErrorCode.RECONNECT_REQUIRED
            error = error or tree.first_error
            state = TransferState.FAILED if error is not None else TransferState.SUCCEEDED
        run.finishing = True
        request = run.item.request
        result = TransferResult(
            request.session_id, request.generation_id, request.transfer_id,
            request.owner_id, request.navigation_generation, request.direction,
            state, tree.bytes_copied, tree.bytes_total,
            make_sftp_error(error) if error is not None else None,
            tree_summary=tree.summary(timed_out=timed_out))
        return self._finish_transfer_locked(attempt, run, result)

    def _begin_transfer_publication(self, attempt: _Attempt,
                                    run: _TransferRun) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            active = not attempt.cancel_event.is_set() \
                and not self._close_requested \
                and attempt.generation_id == self._generation_id \
                and attempt.transfer_run is run \
                and run.item.state is QueueItemState.RUNNING \
                and not run.finishing \
                and self._state is SftpState.CONNECTED
            if not active:
                raise make_sftp_error(SftpErrorCode.CANCELLED)
            run.finishing = True
            run.publishing = True

    def _start_copying(self, attempt: _Attempt, run: _TransferRun,
                       factory: TransferProgressFactory, total: int) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            running = attempt.transfer_queue.mark_running(run.item.item_id)
        if not running:
            raise make_sftp_error(SftpErrorCode.CANCELLED)
        self._queue_transfer_progress(
            attempt, run, factory.snapshot(TransferState.RUNNING, 0, total))

    def _finish_transfer(self, attempt: _Attempt, run: _TransferRun,
                         result: TransferResult) -> bool:
        with timed_lock(self._lock, "SftpService._lock"):
            accepted, timer = self._finish_transfer_locked(attempt, run, result)
        return self._announce_transfer_end(attempt, accepted, timer)

    def _queue_transfer_progress(self, attempt: _Attempt, run: _TransferRun,
                                 progress: TransferProgress, *,
                                 immediate: bool = False) -> None:
        if self._on_transfer_progress is None:
            return
        timer = None
        dispatch_now = False
        with timed_lock(self._lock, "SftpService._lock"):
            if attempt.transfer_run is not run or self._close_requested \
                    or attempt.generation_id != self._generation_id \
                    or progress.transfer_id != run.item.item_id:
                return
            if run.tree is not None:
                if run.item.state in TERMINAL_STATES:
                    return
                if run.item.state is QueueItemState.CANCELLING:
                    progress = replace(progress, state=TransferState.CANCELLING)
            attempt.last_transfer_progress = progress
            attempt.transfer_progress_outbox = progress
            if immediate:
                timer = attempt.transfer_timer
                attempt.transfer_timer = None
                attempt.transfer_scheduled = False
                dispatch_now = True
            else:
                if attempt.transfer_scheduled:
                    return
                attempt.transfer_scheduled = True
                delay = max(0.0, TRANSFER_PUBLISH_INTERVAL - (
                    time.monotonic() - attempt.last_transfer_publish))
                if delay == 0:
                    dispatch_now = True
                else:
                    timer = threading.Timer(
                        delay, self._dispatch_transfer_progress,
                        args=(attempt, run))
                    timer.name = (
                        f"sftp-transfer-{self.session_id[:8]}-"
                        f"g{attempt.generation_id}")
                    timer.daemon = True
                    attempt.transfer_timer = timer
                    self._helpers.add(timer)
        if timer is not None and immediate:
            timer.cancel()
        if dispatch_now:
            self._dispatch_transfer_progress(attempt, run)
        elif timer is not None:
            timer.start()

    def _dispatch_transfer_progress(self, attempt: _Attempt,
                                    run: _TransferRun) -> None:
        if run.tree is not None:
            self._dispatch_tree_progress(attempt, run)
            return
        with timed_lock(self._lock, "SftpService._lock"):
            progress = attempt.transfer_progress_outbox
            attempt.transfer_progress_outbox = None
            attempt.transfer_scheduled = False
            attempt.transfer_timer = None
            if progress is None or attempt.transfer_run is not run \
                    or self._close_requested \
                    or attempt.generation_id != self._generation_id \
                    or progress.transfer_id != run.item.item_id:
                return
            attempt.last_transfer_publish = time.monotonic()

        def deliver() -> None:
            with timed_lock(self._lock, "SftpService._lock"):
                if self._close_requested \
                        or attempt.generation_id != self._generation_id \
                        or attempt.transfer_run is not run \
                        or run.item.item_id != progress.transfer_id:
                    return
            try:
                self._on_transfer_progress(progress)
            except Exception:
                _LOG.error("SFTP transfer progress callback failed", exc_info=False)

        try:
            self._dispatch(deliver)
        except Exception:
            _LOG.error("SFTP transfer progress dispatch failed", exc_info=False)

    def _dispatch_tree_progress(self, attempt: _Attempt, run: _TransferRun) -> None:
        """One pending callback per tree; it takes the newest value on delivery."""
        def deliver() -> None:
            with timed_lock(self._lock, "SftpService._lock"):
                if attempt.transfer_run is not run or self._close_requested \
                        or attempt.generation_id != self._generation_id \
                        or run.item.state in TERMINAL_STATES:
                    return
                progress = attempt.transfer_progress_outbox
                attempt.transfer_progress_outbox = None
                attempt.transfer_scheduled = False
                attempt.transfer_timer = None
                attempt.last_transfer_publish = time.monotonic()
            if progress is not None:
                try:
                    self._on_transfer_progress(progress)
                except Exception:
                    _LOG.error("SFTP transfer progress callback failed", exc_info=False)

        try:
            self._dispatch(deliver)
        except Exception:
            with timed_lock(self._lock, "SftpService._lock"):
                if attempt.transfer_run is run:
                    self._stop_transfer_progress_locked(attempt)
            _LOG.error("SFTP transfer progress dispatch failed", exc_info=False)

    def _schedule_transfer_results(self, attempt: _Attempt) -> None:
        if self._on_transfer_result is None:
            attempt.transfer_queue.take_results()
            return
        with timed_lock(self._lock, "SftpService._lock"):
            if attempt.transfer_delivery_scheduled:
                return
            attempt.transfer_delivery_scheduled = True

        def deliver() -> None:
            with timed_lock(self._lock, "SftpService._lock"):
                results = self._take_transfer_results_locked(attempt)
            for result in results:
                self._deliver_transfer_result(result)

        try:
            self._dispatch(deliver)
        except Exception:
            with timed_lock(self._lock, "SftpService._lock"):
                attempt.transfer_delivery_scheduled = False
            _LOG.error("SFTP transfer result dispatch failed", exc_info=False)

    def _take_transfer_results_locked(self, attempt: _Attempt) -> tuple:
        attempt.transfer_delivery_scheduled = False
        results = attempt.transfer_queue.take_results()
        if self._close_requested or attempt.discard_transfer_results:
            return ()
        return tuple(result for result in results
                     if result.session_id == self.session_id)

    def _deliver_transfer_result(self, result: TransferResult) -> None:
        try:
            self._on_transfer_result(result)
        except Exception:
            _LOG.error("SFTP transfer result callback failed", exc_info=False)

    def _fail_connected(self, attempt: _Attempt, error: SftpError, *,
                        preserve_listing=False, tree_failure=False) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            if attempt.generation_id != self._generation_id \
                    or self._close_requested:
                return
            attempt.cancel_event.set()
            if not preserve_listing:
                attempt.latest_listing = None
                attempt.pending_listing = None
                attempt.listing_outbox = None
                self._navigation_generation += 1
        _LOG.warning("SFTP connection lost generation=%d reason=%s", attempt.generation_id, error.code.value)
        if not tree_failure:
            self._close_resources(attempt)
        result = None
        with timed_lock(self._lock, "SftpService._lock"):
            if attempt.generation_id != self._generation_id \
                    or self._state is not SftpState.CONNECTED or self._close_requested:
                return
            self._state = SftpState.FAILED
            result = self._result_locked(
                attempt.generation_id, SftpState.FAILED, error)
        self._fail_queued_transfers(attempt)
        self._publish(result)
        if tree_failure:
            self._start_tree_resource_close(attempt)

    def _open_sftp(self, attempt: _Attempt) -> None:
        _LOG.debug("SFTP session open entry: generation=%d", attempt.generation_id)
        transport = attempt.transport
        if transport is None or transport.sock is None:
            self._check_cancelled(attempt)
            raise make_sftp_error(SftpErrorCode.NETWORK)
        transport.sock.settimeout(self._timeouts.sftp_io)
        watchdog = threading.Timer(
            self._bounded_stage_timeout(attempt, self._timeouts.sftp_io),
            self._interrupt_for_timeout, args=(attempt,))
        watchdog.name = \
            f"sftp-io-timeout-{self.session_id[:8]}-g{attempt.generation_id}"
        watchdog.daemon = True
        watchdog.start()
        channel = None
        channel_owned = False
        sftp = None
        try:
            channel = transport.open_session(
                timeout=self._timeouts.sftp_io)
            channel.settimeout(self._timeouts.sftp_io)
            if not attempt.owner.adopt_channel(channel):
                channel = None
                self._check_cancelled(attempt)
                raise make_sftp_error(
                    SftpErrorCode.TIMEOUT if attempt.timed_out.is_set()
                    else SftpErrorCode.CANCELLED)
            channel_owned = True
            channel.invoke_subsystem("sftp")
            sftp = paramiko.SFTPClient(channel)
            if not attempt.owner.adopt_sftp(sftp):
                sftp = None
                self._check_cancelled(attempt)
                raise make_sftp_error(
                    SftpErrorCode.TIMEOUT if attempt.timed_out.is_set()
                    else SftpErrorCode.CANCELLED)
            sftp = None
            if attempt.timed_out.is_set():
                raise make_sftp_error(SftpErrorCode.TIMEOUT)
            _LOG.debug("SFTP session open exit: generation=%d state=open",
                      attempt.generation_id)
        finally:
            attempt.owner.close_rejected(
                channel=None if channel_owned else channel)
            watchdog.cancel()
            watchdog.join()

    def _interrupt_for_timeout(self, attempt: _Attempt) -> None:
        attempt.timed_out.set()
        self._close_resources(attempt)

    def _check_cancelled(self, attempt: _Attempt) -> None:
        if attempt.cancel_event.is_set():
            raise make_sftp_error(SftpErrorCode.CANCELLED)
        if attempt.route_deadline is not None and not attempt.prompt_pause_active \
                and time.monotonic() >= attempt.route_deadline:
            attempt.timed_out.set()
            raise self._make_route_error(attempt, SftpErrorCode.TIMEOUT)

    def _fail_attempt(self, attempt: _Attempt, error: SftpError) -> None:
        if attempt.timed_out.is_set() and error.code is not SftpErrorCode.TIMEOUT:
            error = make_sftp_error(SftpErrorCode.TIMEOUT)
        error = self._contextualize_route_error(attempt, error)
        self._close_resources(attempt)
        with timed_lock(self._lock, "SftpService._lock"):
            close_requested = self._close_requested
        if close_requested:
            return
        self._fail_queued_transfers(attempt)
        if attempt.cancel_event.is_set():
            self._complete(
                attempt, SftpState.DISCONNECTED,
                make_sftp_error(SftpErrorCode.CANCELLED))
        else:
            self._complete(attempt, SftpState.FAILED, error)

    @staticmethod
    def _close_transfer_channel(sftp) -> None:
        try:
            channel = sftp.get_channel()
            if channel is not None:
                channel.close()
        except Exception:
            _LOG.error("SFTP transfer channel close failed", exc_info=False)

    def _cancel_transfer_in_background(
            self, attempt: _Attempt, run: _TransferRun) -> None:
        started = time.monotonic()
        deadline = run.tree_stop_deadline or started + self._timeouts.stop
        grace = min(TRANSFER_CANCEL_GRACE, max(0.0, deadline - started))
        if wait_for_event(run.done_event, grace, "transfer_cancel_grace"):
            return
        sftp = None
        with timed_lock(self._lock, "SftpService._lock"):
            if attempt.transfer_run is run \
                    and run.item.state is QueueItemState.CANCELLING \
                    and attempt.generation_id == self._generation_id \
                    and not self._close_requested \
                    and (run.tree is None or run.tree.rpc is TreeRpc.IO):
                run.forced_close = True
                sftp = attempt.sftp
        if sftp is not None:
            self._start_helper(
                self._close_transfer_channel, (sftp,),
                f"sftp-transfer-channel-close-{self.session_id[:8]}-"
                f"g{attempt.generation_id}")
        remaining = max(0.0, deadline - time.monotonic())
        if wait_for_event(run.done_event, remaining, "transfer_cancel_stop"):
            return
        if run.tree is not None:
            with timed_lock(self._lock, "SftpService._lock"):
                if run.item.state is not QueueItemState.CANCELLING \
                        or self._close_requested:
                    return
                accepted, timer = self._finish_tree_locked(
                    attempt, run, SftpErrorCode.CANCEL_TIMEOUT, timed_out=True)
                if accepted:
                    attempt.cancel_event.set()
            if self._announce_transfer_end(attempt, accepted, timer):
                self._fail_connected(
                    attempt, make_sftp_error(SftpErrorCode.CANCEL_TIMEOUT),
                    tree_failure=True)
            return
        request = run.item.request
        with timed_lock(self._lock, "SftpService._lock"):
            if attempt.transfer_run is not run \
                    or run.item.state is not QueueItemState.CANCELLING \
                    or attempt.generation_id != self._generation_id \
                    or self._close_requested:
                return
            current = attempt.last_transfer_progress
            transferred = current.bytes_transferred if current is not None else 0
            total = current.total_bytes if current is not None else 0
            result = TransferResult(
                request.session_id, request.generation_id, request.transfer_id,
                request.owner_id, request.navigation_generation, request.direction,
                TransferState.CANCEL_FAILED, transferred, total,
                make_sftp_error(SftpErrorCode.CANCEL_TIMEOUT), run.remote_partial)
            accepted, timer = self._finish_transfer_locked(attempt, run, result)
            if accepted:
                attempt.cancel_event.set()
        if self._announce_transfer_end(attempt, accepted, timer):
            self._fail_connected(attempt, make_sftp_error(SftpErrorCode.CANCEL_TIMEOUT))

    def _cancel_in_background(self, attempt: _Attempt) -> None:
        self._close_resources(attempt)
        if not self._join_attempts((attempt,)):
            self._complete(
                attempt, SftpState.FAILED,
                make_sftp_error(SftpErrorCode.TIMEOUT))
            return
        self._complete(
            attempt, SftpState.DISCONNECTED,
            make_sftp_error(SftpErrorCode.CANCELLED))

    def _close_in_background(self, generation: int,
                             attempts: list[_Attempt], checkpoint_attempt: _Attempt | None,
                             checkpoint_run: _TransferRun | None) -> None:
        deadline = time.monotonic() + self._timeouts.stop
        stopped = self._stop_attempt_workers(attempts, checkpoint_attempt, checkpoint_run)
        # A timeout is diagnostic; retain ownership until workers and cleanup helpers exit.
        if not stopped or not self._wait_for_close_helpers(max(0.0, deadline - time.monotonic())):
            with timed_lock(self._lock, "SftpService._lock"):
                workers = tuple(thread.name for thread in self._helpers if thread.is_alive()
                                and thread is not threading.current_thread())
            workers += tuple(thread.name for attempt in attempts
                             for thread in (attempt.worker, attempt.transport_thread)
                             if thread is not None and thread.is_alive())
            _LOG.warning("SFTP shutdown still pending: generation=%d workers=%s", generation, workers)
            while not self._join_attempts(attempts, deadline=time.monotonic() + 0.1) \
                    or not self._wait_for_close_helpers(0.1):
                continue
        self._cleanup_local_after_stop(attempts)
        with timed_lock(self._lock, "SftpService._lock"):
            if generation != self._generation_id:
                return
            current = self._current_attempt_locked()
            if current is not None:
                current.final_sent = True
            self._state = SftpState.CLOSED
            result = self._result_locked(generation, SftpState.CLOSED)
        self._publish(result)

    def _wait_for_close_helpers(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with timed_lock(self._lock, "SftpService._lock"):
            helpers = self._helpers - {threading.current_thread()}
        for helper in helpers:
            helper.join(max(0.0, deadline - time.monotonic()))
        return not any(helper.is_alive() for helper in helpers)

    def _stop_previous(self, previous: list[_Attempt]) -> bool:
        for attempt in previous:
            attempt.cancel_event.set()
        stopped = self._stop_attempt_workers(previous)
        self._cleanup_local_after_stop(previous)
        return stopped

    def _stop_attempt_workers(self, attempts: list[_Attempt], checkpoint_attempt: _Attempt | None = None,
                              checkpoint_run: _TransferRun | None = None) -> bool:
        deadline = time.monotonic() + self._timeouts.stop
        closers = []
        for attempt in attempts:
            closers.append(self._start_tree_resource_close(
                attempt, checkpoint_run if attempt is checkpoint_attempt else None))
        stopped = self._join_attempts(attempts, deadline=deadline)
        for closer in closers:
            closer.join(max(0.0, deadline - time.monotonic()))
        if not stopped and not self._close_requested:
            for attempt in attempts:
                with timed_lock(self._lock, "SftpService._lock"):
                    run = attempt.transfer_run
                    if run is None:
                        continue
                    error = SftpErrorCode.CANCEL_TIMEOUT if (
                        run.item.state is QueueItemState.CANCELLING
                        and not self._close_requested) else SftpErrorCode.TIMEOUT
                    if run.tree is not None:
                        accepted, timer = self._finish_tree_locked(
                            attempt, run, error, timed_out=True)
                    else:
                        request = run.item.request
                        unknown = run.publishing and request.direction is TransferDirection.UPLOAD
                        state = (TransferState.CANCEL_FAILED
                                 if run.item.state is QueueItemState.CANCELLING
                                 else TransferState.FAILED)
                        progress = attempt.last_transfer_progress
                        result = TransferResult(
                            request.session_id, request.generation_id, request.transfer_id,
                            request.owner_id, request.navigation_generation, request.direction,
                            state, progress.bytes_transferred if progress else 0,
                            progress.total_bytes if progress else 0,
                            make_sftp_error(SftpErrorCode.REMOTE_PUBLICATION_UNKNOWN
                                            if unknown else error),
                            TransferPartialState.POSSIBLE
                            if unknown else run.remote_partial)
                        accepted, timer = self._finish_transfer_locked(attempt, run, result)
                self._announce_transfer_end(attempt, accepted, timer)
        return stopped and not any(closer.is_alive() for closer in closers)

    def _start_tree_resource_close(self, attempt: _Attempt,
                                   checkpoint_run: _TransferRun | None = None) -> threading.Thread:
        with timed_lock(self._lock, "SftpService._lock"):
            worker = attempt.tree_close_worker
            if worker is None:
                worker = threading.Thread(
                    target=self._close_resources, args=(attempt, checkpoint_run),
                    name=f"sftp-tree-close-{self.session_id[:8]}-g{attempt.generation_id}",
                    daemon=True)
                attempt.tree_close_worker = worker
                self._helpers.add(worker)
                worker.start()
            return worker

    def _join_attempts(self, attempts, *, deadline: float | None = None) -> bool:
        if deadline is None:
            deadline = time.monotonic() + self._timeouts.stop
        for attempt in attempts:
            worker = attempt.worker
            if worker is not None and worker is not threading.current_thread():
                worker.join(max(0.0, deadline - time.monotonic()))
            for transport in attempt.owner.all_transports():
                if transport.ident is not None:
                    transport.join(max(0.0, deadline - time.monotonic()))
        return all(
            (attempt.worker is None or not attempt.worker.is_alive())
            and all(not transport.is_alive()
                    for transport in attempt.owner.all_transports())
            for attempt in attempts
        )

    def _close_resources(self, attempt: _Attempt,
                         checkpoint_run: _TransferRun | None = None) -> None:
        if checkpoint_run is not None:
            # Give the transfer worker a bounded chance to persist final attributes before closing its socket.
            wait_for_event(checkpoint_run.done_event,
                           min(_UPLOAD_CHECKPOINT_GRACE, self._timeouts.stop),
                           "shutdown_upload_checkpoint")
        if attempt.had_tree_transfer:
            with attempt.tree_resource_lock:
                self._close_attempt_resources(attempt)
        else:
            self._close_attempt_resources(attempt)

    def _close_attempt_resources(self, attempt: _Attempt) -> None:
        if attempt.sftp is not None:
            _LOG.info("SFTP session close: generation=%d", attempt.generation_id)
        attempt.auth_decision = None
        attempt.operation_event.set()
        timer = attempt.listing_timer
        attempt.listing_timer = None
        if timer is not None:
            timer.cancel()
        transfer_timer = attempt.transfer_timer
        attempt.transfer_timer = None
        if transfer_timer is not None:
            transfer_timer.cancel()
        attempt.owner.close()

    def _complete(self, attempt: _Attempt, state: SftpState,
                  error: SftpError | None) -> bool:
        # The service lock serializes CONNECTED publication with cancel, close, reconnect and timeout.
        with timed_lock(self._lock, "SftpService._lock"):
            if attempt.generation_id != self._generation_id \
                    or attempt.final_sent or self._close_requested:
                return False
            if state is SftpState.CONNECTED and (
                    attempt.cancel_event.is_set()
                    or attempt.timed_out.is_set()
                    or self._state is not SftpState.CONNECTING
                    or self._current_attempt_locked() is not attempt
                    or not attempt.owner.is_committed_live()):
                return False
            attempt.final_sent = True
            self._state = state
            result = self._result_locked(attempt.generation_id, state, error)
        _LOG.log(logging.ERROR if state is SftpState.FAILED else logging.INFO,
                 "SFTP connection generation=%d state=%s stage=%s index=%s reason=%s elapsed_ms=%.1f",
                 attempt.generation_id, state.value, attempt.connect_step, attempt.route_stage_index,
                 error.code.value if error else "none", (time.monotonic() - attempt.connect_started) * 1000)
        self._publish(result)
        return True

    def _result_locked(self, generation: int, state: SftpState,
                       error: SftpError | None = None) -> SftpResult:
        return SftpResult(self.session_id, generation, state, error)

    def _publish(self, result: SftpResult) -> None:
        def deliver() -> None:
            with timed_lock(self._lock, "SftpService._lock"):
                if result.generation_id != self._generation_id \
                        or result.state is not self._state:
                    return
            try:
                self._on_result(result)
            except Exception:
                _LOG.error("SFTP result callback failed", exc_info=False)

        try:
            self._dispatch(deliver)
        except Exception:
            _LOG.error("SFTP result dispatch failed", exc_info=False)
