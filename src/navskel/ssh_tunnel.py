from __future__ import annotations

import logging
import ipaddress
import json
import os
import select
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum

from navskel.models import (
    AddressFamily,
    AuthMethod,
    ConnectionPlan,
    MAX_ROUTE_HOPS,
    TunnelKind,
    TunnelProfile,
    TunnelRule,
)
from navskel.ssh_route import (
    MAX_SUN_PATH_BYTES,
    SYSTEM_CONFIG_INCLUDES,
    TARGET_ALIAS,
    RouteConfigError,
    RoutePreflightIssue,
    _auth_config_lines,
    _has_control_chars,
    _runtime_base_dir,
    _validate_host_value,
    _validate_safe_absolute_path,
    _validate_username_value,
    check_route_auth_availability,
    hop_alias,
    quote_config_string,
    socket_alive,
)

SSH_BIN = "/usr/bin/ssh"
WORK_DIR_PREFIX = "navskel-t-"
CONFIG_FILENAME = "ssh_config"
MASTER_SOCKET_FILENAME = "cm.sock"
OWNER_RECORD_FILENAME = "owner.json"

DEFAULT_STAGE_LIMIT_S = 20.0
DEFAULT_CONNECT_DEADLINE_S = 60.0
DEFAULT_RULE_ACK_TIMEOUT_S = 10.0
DEFAULT_STOP_GRACE_S = 3.0
DEFAULT_MONITOR_INTERVAL_S = 0.05
DEFAULT_SERVER_ALIVE_INTERVAL_S = 15

_LAUNCHER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tunnel_launcher.py")

CODE_AUTH_PREFLIGHT = "AUTH_PREFLIGHT_FAILED"
CODE_MASTER_STARTUP_FAILED = "MASTER_STARTUP_FAILED"
CODE_STARTUP_TIMEOUT = "STARTUP_TIMEOUT"
CODE_RULE_FORWARD_FAILED = "RULE_FORWARD_FAILED"
CODE_RULE_LISTENER_UNVERIFIED = "RULE_LISTENER_UNVERIFIED"
CODE_CANCELLED = "CANCELLED"
CODE_CONNECTION_LOST = "CONNECTION_LOST"
CODE_CLEANUP_INCOMPLETE = "CLEANUP_INCOMPLETE"

WITHDRAWAL_UNVERIFIED = "unverified"
WITHDRAWAL_VERIFIED = "verified"
WITHDRAWAL_NOT_APPLICABLE = "not_applicable"


class TunnelPhase(Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    ACTIVE = "active"
    STOPPING = "stopping"
    FAILED = "failed"
    LOST = "lost"


class TunnelError:
    def __init__(self, code: str, *, stage_index: int | None = None,
                 rule_index: int | None = None, rule_id: str | None = None,
                 master_exit_code: int | None = None,
                 cancelled_rules: int = 0,
                 local_listeners_released: bool | None = None,
                 remote_listener_withdrawal: str = WITHDRAWAL_UNVERIFIED,
                 detail: str = ""):
        self.code = code
        self.stage_index = stage_index
        self.rule_index = rule_index
        self.rule_id = rule_id
        self.master_exit_code = master_exit_code
        self.cancelled_rules = cancelled_rules
        self.local_listeners_released = local_listeners_released
        self.remote_listener_withdrawal = remote_listener_withdrawal
        self.detail = detail

    def __str__(self) -> str:
        parts = [f"tunnel error: {self.code}"]
        if self.stage_index is not None:
            parts.append(f"stage_index={self.stage_index}")
        if self.rule_index is not None:
            parts.append(f"rule_index={self.rule_index}")
        if self.master_exit_code is not None:
            parts.append(f"master_exit_code={self.master_exit_code}")
        if self.cancelled_rules:
            parts.append(f"cancelled_rules={self.cancelled_rules}")
        if self.detail:
            parts.append(self.detail)
        return " ".join(parts)


class TunnelStartError(Exception):
    def __init__(self, error: TunnelError, status: TunnelStatus):
        super().__init__(str(error))
        self.error = error
        self.status = status


class TunnelConfigError(ValueError):
    def __init__(self, code: str, *, field_name: str, rule_index: int | None = None):
        super().__init__(f"tunnel config rejected: {code} ({field_name})")
        self.code = code
        self.field_name = field_name
        self.rule_index = rule_index


@dataclass(frozen=True)
class TunnelBudgets:
    stage_limit_s: float = DEFAULT_STAGE_LIMIT_S
    connect_deadline_s: float = DEFAULT_CONNECT_DEADLINE_S
    rule_ack_timeout_s: float = DEFAULT_RULE_ACK_TIMEOUT_S
    stop_grace_s: float = DEFAULT_STOP_GRACE_S
    monitor_interval_s: float = DEFAULT_MONITOR_INTERVAL_S
    server_alive_interval_s: int = DEFAULT_SERVER_ALIVE_INTERVAL_S

    def __post_init__(self):
        for name in ("stage_limit_s", "connect_deadline_s", "rule_ack_timeout_s",
                     "stop_grace_s"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
                raise ValueError(f"{name} must be positive number")
        if self.server_alive_interval_s < 0:
            raise ValueError("server_alive_interval_s must be >= 0")


@dataclass(frozen=True)
class TunnelRuleStatus:
    rule_id: str
    index: int
    kind: TunnelKind
    installed: bool
    listener_verified: bool
    bind_address_guaranteed: bool


@dataclass(frozen=True)
class TunnelStatus:
    phase: TunnelPhase
    rules: tuple[TunnelRuleStatus, ...]
    master_pid: int | None = None
    error: TunnelError | None = None
    remote_listener_withdrawal: str = WITHDRAWAL_UNVERIFIED
    changed_at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    ppid: int
    pgid: int
    state: str
    starttime: int
    uid: int
    cmdline: tuple[str, ...]


def read_process_identity(pid: int, *, proc_root: str = "/proc") -> ProcessIdentity | None:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    base = f"{proc_root}/{pid}"
    try:
        with open(f"{base}/stat", encoding="ascii") as fh:
            text = fh.read()
        end = text.rfind(")")
        if end < 0:
            return None
        fields = text[end + 2:].split()
        if len(fields) < 20:
            return None
        state = fields[0]
        ppid = int(fields[1])
        pgid = int(fields[2])
        starttime = int(fields[19])
        uid = os.stat(base).st_uid
        with open(f"{base}/cmdline", "rb") as fh:
            raw = fh.read()
        cmdline = tuple(p.decode("utf-8", "replace") for p in raw.split(b"\0") if p)
        return ProcessIdentity(pid, ppid, pgid, state, starttime, uid, cmdline)
    except (OSError, ValueError, IndexError):
        return None


def read_boot_id(*, proc_root: str = "/proc") -> str | None:
    try:
        with open(f"{proc_root}/sys/kernel/random/boot_id", encoding="ascii") as fh:
            val = fh.read().strip()
        return val or None
    except OSError:
        return None


def _has_arg_pair(argv: tuple[str, ...], flag: str, value: str) -> bool:
    return any(argv[i] == flag and argv[i + 1] == value
               for i in range(len(argv) - 1))


def process_matches_master(identity: ProcessIdentity | None, *,
                           starttime: int | None, pgid: int | None,
                           config_path: str, uid: int,
                           expected_boot_id: str | None = None,
                           current_boot_id: str | None = None) -> bool:
    """Match the process identity before considering a signal; a saved PID is not authority."""
    if identity is None or identity.state == "Z" or starttime is None:
        return False
    if identity.starttime != starttime or identity.uid != uid:
        return False
    if expected_boot_id is not None and expected_boot_id != current_boot_id:
        return False
    if pgid != identity.pid or identity.pgid != pgid:
        return False
    argv = identity.cmdline
    if not _has_arg_pair(argv, "-F", config_path):
        return False
    return "-N" in argv and TARGET_ALIAS in argv


def is_owned_route_process(identity: ProcessIdentity | None, *,
                           config_path: str, uid: int) -> bool:
    if identity is None or identity.state == "Z" or identity.uid != uid:
        return False
    argv = identity.cmdline
    if not _has_arg_pair(argv, "-F", config_path):
        return False
    return TARGET_ALIAS in argv or any(a.startswith("sshm-hop-") for a in argv)


def list_owned_route_pids(config_path: str, *, uid: int | None = None,
                          proc_root: str = "/proc") -> list[int]:
    """Diagnostic listing by command line. It confers no authority to signal."""
    owner_uid = os.geteuid() if uid is None else uid
    try:
        entries = [int(n) for n in os.listdir(proc_root) if n.isdigit()]
    except OSError:
        return []
    found = []
    for pid in sorted(entries):
        ident = read_process_identity(pid, proc_root=proc_root)
        if is_owned_route_process(ident, config_path=config_path, uid=owner_uid):
            found.append(pid)
    return found


def _pidfd_events(fd: int) -> int:
    poll = select.poll()
    poll.register(fd, select.POLLIN)
    events = poll.poll(0)
    return events[0][1] if events else 0


def _pidfd_alive(fd: int) -> bool:
    return not _pidfd_events(fd)


def _send_pidfd(fd: int, sig: int) -> bool:
    try:
        signal.pidfd_send_signal(fd, sig)
        return True
    except OSError:
        return False


@dataclass
class _RouteChildren:
    pgid: int
    starttime: int
    config_path: str
    hop_count: int
    proc_root: str
    pidfds: dict[int, int] = field(default_factory=dict)

    def scan(self) -> bool:
        certain = True
        for pid, fd in list(self.pidfds.items()):
            events = _pidfd_events(fd)
            if events & select.POLLIN:
                os.close(self.pidfds.pop(pid))
            elif events:
                certain = False
        try:
            entries = os.listdir(self.proc_root)
        except OSError:
            return False
        for entry in entries:
            if not entry.isascii() or not entry.isdecimal():
                continue
            pid = int(entry)
            if pid == self.pgid or pid in self.pidfds:
                continue
            try:
                pgid = os.getpgid(pid)
            except ProcessLookupError:
                continue
            except OSError:
                certain = False
                continue
            if pgid != self.pgid:
                continue
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            except OSError:
                certain = False
                continue
            ident = read_process_identity(pid, proc_root=self.proc_root)
            events = _pidfd_events(fd)
            # Check pidfd after reading procfs to reject a recycled PID and detect zombies.
            if events & select.POLLIN:
                os.close(fd)
                continue
            if (not events and ident is not None and ident.pgid == self.pgid
                    and ident.starttime >= self.starttime
                    and is_owned_route_process(ident, config_path=self.config_path, uid=os.geteuid())
                    and "-W" in ident.cmdline
                    and ident.cmdline[-1] in (hop_alias(i) for i in range(self.hop_count))):
                self.pidfds[pid] = fd
            else:
                os.close(fd)
                certain = False
        return certain

    def signal(self, sig: int) -> list[int]:
        return [pid for pid, fd in self.pidfds.items()
                if _pidfd_alive(fd) and _send_pidfd(fd, sig)]

    def close(self) -> None:
        for fd in self.pidfds.values():
            os.close(fd)
        self.pidfds.clear()


def _decode_proc_ip(hex_addr: str) -> str | None:
    try:
        raw = bytes.fromhex(hex_addr)
    except ValueError:
        return None
    if len(raw) == 4:
        return str(ipaddress.IPv4Address(raw[::-1]))
    if len(raw) == 16:
        ordered = b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))
        return str(ipaddress.IPv6Address(ordered))
    return None


def process_listen_sockets(pid: int, *, proc_root: str = "/proc") -> frozenset[tuple[str, int]]:
    try:
        fd_names = os.listdir(f"{proc_root}/{pid}/fd")
    except OSError:
        return frozenset()
    inodes: set[str] = set()
    for name in fd_names:
        try:
            target = os.readlink(f"{proc_root}/{pid}/fd/{name}")
        except OSError:
            continue
        if target.startswith("socket:[") and target.endswith("]"):
            inodes.add(target[8:-1])
    if not inodes:
        return frozenset()
    result: set[tuple[str, int]] = set()
    for table in (f"{proc_root}/{pid}/net/tcp", f"{proc_root}/{pid}/net/tcp6"):
        try:
            with open(table, encoding="ascii") as fh:
                lines = fh.read().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            cols = line.split()
            if len(cols) < 10 or cols[3] != "0A" or cols[9] not in inodes:
                continue
            parts = cols[1].split(":")
            if len(parts) != 2:
                continue
            ip = _decode_proc_ip(parts[0])
            try:
                port = int(parts[1], 16)
            except ValueError:
                continue
            if ip is not None and port > 0:
                result.add((ip, port))
    return frozenset(result)


def format_forward_spec(rule: TunnelRule) -> tuple[str, str]:
    if not isinstance(rule, TunnelRule):
        raise TunnelConfigError("rule_type", field_name="rule")
    bind_ip = ipaddress.ip_address(rule.bind_address)
    if bind_ip.is_unspecified or bind_ip.is_multicast:
        raise TunnelConfigError("wildcard_bind", field_name="bind_address")
    bind_addr = f"[{rule.bind_address}]" if rule.family is AddressFamily.IPV6 \
        else rule.bind_address
    bind = f"{bind_addr}:{rule.bind_port}"
    if rule.kind is TunnelKind.DYNAMIC:
        return "-D", bind
    target_host = rule.target_host or ""
    if ":" in target_host and not target_host.startswith("["):
        target_host = f"[{target_host}]"
    spec = f"{bind}:{target_host}:{rule.target_port}"
    if rule.kind is TunnelKind.LOCAL:
        return "-L", spec
    return "-R", spec


def validate_tunnel_profile(profile: TunnelProfile) -> None:
    if not isinstance(profile, TunnelProfile):
        raise TunnelConfigError("profile_type", field_name="profile")
    if not profile.rules:
        raise TunnelConfigError("empty_rules", field_name="rules")
    for index, rule in enumerate(profile.rules):
        flag, _spec = format_forward_spec(rule)
        assert flag in ("-L", "-R", "-D")
        # GatewayPorts yes can expose even a requested remote loopback bind.
        if (rule.kind is TunnelKind.REMOTE or not rule.is_loopback) \
                and not profile.external_bind_approved:
            raise TunnelConfigError(
                "external_bind_consent", field_name="external_bind_approved",
                rule_index=index)


def _tunnel_endpoint_lines(snapshot, alias: str, control_path: str,
                           stage_index: int, is_target: bool, hop_count: int,
                           noninteractive: bool) -> list[str]:
    batch = "yes" if noninteractive else "no"
    lines = [
        f"Host {alias}",
        f"    HostName {_validate_host_value(snapshot.host, stage_index)}",
        f"    Port {int(snapshot.port)}",
        f"    User {_validate_username_value(snapshot.username, stage_index)}",
        *_auth_config_lines(snapshot, stage_index),
        "    ForwardAgent no",
        "    StrictHostKeyChecking ask",
        "    PermitLocalCommand no",
        "    ClearAllForwardings yes",
        "    ForkAfterAuthentication no",
        "    CanonicalizeHostname no",
        "    ProxyUseFdpass no",
        "    Tunnel no",
        "    ConnectionAttempts 1",
        f"    BatchMode {batch}",
        "    ControlMaster auto",
        f"    ControlPath {control_path}",
        "    ControlPersist no",
    ]
    if is_target and hop_count:
        aliases = ",".join(hop_alias(i) for i in range(hop_count))
        lines.append(f"    ProxyJump {aliases}")
    else:
        lines.append("    ProxyCommand none")
        lines.append("    ProxyJump none")
        if not is_target and stage_index == 0:
            lines.append("    ConnectTimeout 10")
    return lines


def compile_tunnel_config(plan: ConnectionPlan, *, config_path: str,
                          control_paths: tuple[str, ...],
                          known_hosts_file: str | None = None,
                          noninteractive: bool = True,
                          server_alive_interval_s: int = DEFAULT_SERVER_ALIVE_INTERVAL_S) -> str:
    if not isinstance(plan, ConnectionPlan):
        raise ValueError("plan: expected ConnectionPlan")
    hop_count = len(plan.hops)
    if hop_count > MAX_ROUTE_HOPS:
        raise TunnelConfigError("too_many_hops", field_name="hops")
    if not isinstance(control_paths, tuple) or len(control_paths) != hop_count + 1:
        raise ValueError("control_paths must have len(hops) + 1 items")
    for sp in control_paths:
        _validate_safe_absolute_path(sp, max_bytes=MAX_SUN_PATH_BYTES)
    _validate_safe_absolute_path(config_path)

    lines = ["# Managed OpenSSH tunnel configuration; private, no secrets."]
    for idx, snap in enumerate(plan.hops):
        lines.extend(_tunnel_endpoint_lines(
            snap, hop_alias(idx), control_paths[idx], idx, False, hop_count,
            noninteractive))
    lines.extend(_tunnel_endpoint_lines(
        plan.target, TARGET_ALIAS, control_paths[hop_count], hop_count, True,
        hop_count, noninteractive))
    batch = "yes" if noninteractive else "no"
    lines.extend([
        "Host *",
        "    ForwardAgent no",
        "    StrictHostKeyChecking ask",
        "    PermitLocalCommand no",
        "    ConnectionAttempts 1",
        f"    BatchMode {batch}",
    ])
    if server_alive_interval_s > 0:
        lines.extend([
            f"    ServerAliveInterval {int(server_alive_interval_s)}",
            "    ServerAliveCountMax 3",
        ])
    if known_hosts_file is not None:
        if not isinstance(known_hosts_file, str) or not known_hosts_file.startswith("/") \
                or _has_control_chars(known_hosts_file):
            raise ValueError("known_hosts_file must be a safe absolute path")
        lines.append(f"    UserKnownHostsFile {quote_config_string(known_hosts_file)}")
    for sys_cfg in SYSTEM_CONFIG_INCLUDES:
        lines.append(f"Include {sys_cfg}")
    return "\n".join(lines) + "\n"


def _remove_attempt_directory(work_dir: str, record_path: str | None,
                              removed: list[str]) -> bool:
    try:
        entries = os.listdir(work_dir)
        if not entries:
            os.rmdir(work_dir)
            return True
        if record_path is None or entries != [os.path.basename(record_path)]:
            return False
        backup_dir = tempfile.mkdtemp(prefix=".navskel-cleanup-",
                                      dir=os.path.dirname(work_dir))
    except FileNotFoundError:
        return not os.path.lexists(work_dir)
    except OSError:
        return False

    # Keep the original recovery file intact if finalizing the removal fails.
    backup_path = os.path.join(backup_dir, OWNER_RECORD_FILENAME)
    try:
        os.rename(record_path, backup_path)
        try:
            os.rmdir(work_dir)
        except OSError:
            os.rename(backup_path, record_path)
            return False
        removed.append(record_path)
        os.unlink(backup_path)
        return True
    except OSError:
        return False
    finally:
        try:
            os.rmdir(backup_dir)
        except OSError:
            pass


def _finalize_attempt_files(work_dir: str, owned_files: tuple[str, ...],
                            record_path: str | None) -> tuple[bool, tuple[str, ...]]:
    removed: list[str] = []
    for path in owned_files:
        if path == record_path:
            continue
        try:
            os.unlink(path)
            removed.append(path)
        except FileNotFoundError:
            continue
        except OSError:
            return False, tuple(removed)
    complete = _remove_attempt_directory(work_dir, record_path, removed)
    return complete, tuple(removed)


class ManagedTunnelConfig:
    def __init__(self, *, work_dir: str, config_path: str,
                 control_paths: tuple[str, ...], master_socket: str,
                 extra_owned_files: tuple[str, ...] = ()):
        self.work_dir = work_dir
        self.config_path = config_path
        self.control_paths = control_paths
        self.master_socket = master_socket
        self.extra_owned_files = list(extra_owned_files)
        self._cleaned = False

    @classmethod
    def create(cls, plan: ConnectionPlan, *, noninteractive: bool = True,
               known_hosts_file: str | None = None,
               server_alive_interval_s: int = DEFAULT_SERVER_ALIVE_INTERVAL_S,
               runtime_dir: str | None = None) -> ManagedTunnelConfig:
        if not isinstance(plan, ConnectionPlan):
            raise ValueError("plan: expected ConnectionPlan")
        base = runtime_dir if runtime_dir is not None else _runtime_base_dir()
        _validate_safe_absolute_path(base)
        work_dir = tempfile.mkdtemp(prefix=WORK_DIR_PREFIX, dir=base)
        os.chmod(work_dir, 0o700)
        hop_count = len(plan.hops)
        hop_socks = tuple(
            os.path.join(work_dir, f"cm-hop-{i}.sock") for i in range(hop_count))
        master_sock = os.path.join(work_dir, MASTER_SOCKET_FILENAME)
        control_paths = (*hop_socks, master_sock)
        config_path = os.path.join(work_dir, CONFIG_FILENAME)
        try:
            for sp in control_paths:
                _validate_safe_absolute_path(sp, max_bytes=MAX_SUN_PATH_BYTES)
            text = compile_tunnel_config(
                plan, config_path=config_path, control_paths=control_paths,
                known_hosts_file=known_hosts_file,
                noninteractive=noninteractive,
                server_alive_interval_s=server_alive_interval_s)
            fd = os.open(config_path,
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600)
            try:
                os.fchmod(fd, 0o600)
                data = text.encode("utf-8")
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
            finally:
                os.close(fd)
        except Exception:
            for sp in (*control_paths, config_path):
                try:
                    os.unlink(sp)
                except OSError:
                    pass
            try:
                os.rmdir(work_dir)
            except OSError:
                pass
            raise
        return cls(work_dir=work_dir, config_path=config_path,
                   control_paths=control_paths, master_socket=master_sock)

    def control_path_for_stage(self, stage_index: int) -> str:
        return self.control_paths[stage_index]

    def cleanup(self) -> bool:
        """Remove explicitly owned files without traversing links, after processes stop."""
        record_path = os.path.join(self.work_dir, OWNER_RECORD_FILENAME)
        self._cleaned, _ = _finalize_attempt_files(
            self.work_dir, (self.config_path, *self.control_paths, *self.extra_owned_files),
            record_path if record_path in self.extra_owned_files else None)
        return self._cleaned


def build_tunnel_environment(plan: ConnectionPlan, environ=None) -> dict[str, str]:
    source = dict(os.environ if environ is None else environ)
    env = dict(source)
    env["SSH_ASKPASS_REQUIRE"] = "never"
    env["TERM"] = "dumb"
    uses_agent = any(s.auth_method is AuthMethod.SSH_AGENT
                     for s in (*plan.hops, plan.target))
    if not uses_agent:
        env.pop("SSH_AUTH_SOCK", None)
    return env


def build_master_argv(config_path: str, control_path: str, *,
                      noninteractive: bool = True,
                      ssh_bin: str = SSH_BIN) -> list[str]:
    _validate_safe_absolute_path(config_path)
    _validate_safe_absolute_path(control_path, max_bytes=MAX_SUN_PATH_BYTES)
    argv = [ssh_bin, "-F", config_path, "-N"]
    if noninteractive:
        argv += ["-o", "BatchMode=yes"]
    argv += [
        "-o", f"ControlPath={control_path}",
        "-o", "ControlMaster=yes",
        "-o", "ControlPersist=no",
        "-o", "ExitOnForwardFailure=yes",
        "--", TARGET_ALIAS,
    ]
    return argv


def build_mux_argv(control_path: str, operation: str,
                   rule_flag: str | None = None, rule_spec: str | None = None,
                   *, noninteractive: bool = True, ssh_bin: str = SSH_BIN) -> list[str]:
    _validate_safe_absolute_path(control_path, max_bytes=MAX_SUN_PATH_BYTES)
    if operation not in ("check", "forward", "cancel", "exit"):
        raise ValueError("unsupported mux operation")
    if operation in ("forward", "cancel"):
        if rule_flag not in ("-L", "-R", "-D") or not rule_spec \
                or _has_control_chars(rule_spec) or any(ch.isspace() for ch in rule_spec) \
                or rule_spec.startswith("-"):
            raise ValueError("unsafe or missing forward spec")
    elif rule_flag is not None or rule_spec is not None:
        raise ValueError("rule spec not allowed for this operation")
    argv = [
        # OpenSSH mux commands exit if the existing master socket cannot be opened.
        ssh_bin, "-F", "none",
        "-o", f"ControlPath={control_path}",
        "-o", "ControlMaster=no",
        "-o", "ControlPersist=no",
        "-o", "ClearAllForwardings=no",
    ]
    if noninteractive:
        argv += ["-o", "BatchMode=yes"]
    argv += ["-O", operation]
    if rule_flag is not None and rule_spec is not None:
        argv += [rule_flag, rule_spec]
    argv += ["--", TARGET_ALIAS]
    return argv


@dataclass
class _MasterSpawn:
    gate: int | None
    ready: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    process: subprocess.Popen | None = None
    pidfd: int | None = None

    def close_gate(self, *, allow_exec: bool = False) -> None:
        if self.gate is None:
            return
        fd, self.gate = self.gate, None
        try:
            if allow_exec:
                os.write(fd, b"1")
        finally:
            os.close(fd)


@dataclass(frozen=True)
class MuxResult:
    returncode: int | None
    timed_out: bool = False
    cancelled: bool = False


class TunnelController:
    def __init__(self, plan: ConnectionPlan, profile: TunnelProfile, *,
                 budgets: TunnelBudgets | None = None,
                 known_hosts_file: str | None = None,
                 runtime_dir: str | None = None,
                 noninteractive: bool = True,
                 master_stdio_fd: int | None = None,
                 on_state_change: Callable[[TunnelStatus], None] | None = None,
                 verify_remote_withdrawn: Callable[[TunnelRule], bool] | None = None,
                 environ: Mapping[str, str] | None = None,
                 proc_root: str = "/proc",
                 ssh_bin: str = SSH_BIN):
        if not isinstance(plan, ConnectionPlan):
            raise ValueError("plan must be ConnectionPlan")
        validate_tunnel_profile(profile)
        if profile.server_id != plan.target.server_id:
            raise ValueError("profile.server_id does not match plan.target.server_id")
        if master_stdio_fd is not None and noninteractive:
            raise ValueError("master_stdio_fd allowed only when noninteractive=False")
        self.plan = plan
        self.profile = profile
        self.budgets = budgets or TunnelBudgets()
        self.known_hosts_file = known_hosts_file
        self.runtime_dir = runtime_dir
        self.noninteractive = noninteractive
        self.master_stdio_fd = master_stdio_fd
        self.on_state_change = on_state_change
        self.verify_remote_withdrawn = verify_remote_withdrawn
        self.environ = environ
        self.proc_root = proc_root
        self.ssh_bin = ssh_bin

        self._lock = threading.RLock()
        self._op_lock = threading.Lock()
        self._status = TunnelStatus(
            phase=TunnelPhase.STOPPED,
            rules=self._initial_rule_statuses(False),
            remote_listener_withdrawal=WITHDRAWAL_NOT_APPLICABLE,
        )
        self._stop_event = threading.Event()
        self._stop_requested = False
        self._generation = 0
        self._monitor_stop: threading.Event | None = None
        self._monitor_thread: threading.Thread | None = None
        self._spawn: _MasterSpawn | None = None
        self._children: _RouteChildren | None = None
        self._pending_mux: list[tuple[subprocess.Popen, int | None]] = []
        self._managed: ManagedTunnelConfig | None = None
        self._confirmed_indices: list[int] = []
        self._remote_requested = False
        self.last_cleanup_ok: bool | None = None

    def _initial_rule_statuses(self, installed: bool) -> tuple[TunnelRuleStatus, ...]:
        out = []
        for index, rule in enumerate(self.profile.rules):
            local_kind = rule.kind in (TunnelKind.LOCAL, TunnelKind.DYNAMIC)
            out.append(TunnelRuleStatus(
                rule_id=rule.id, index=index, kind=rule.kind,
                installed=installed,
                listener_verified=bool(installed and local_kind),
                bind_address_guaranteed=bool(installed and local_kind),
            ))
        return tuple(out)

    @property
    def status(self) -> TunnelStatus:
        with self._lock:
            return self._status

    @property
    def state(self) -> TunnelPhase:
        return self.status.phase

    @property
    def master_pid(self) -> int | None:
        return self.status.master_pid

    @property
    def config_path(self) -> str | None:
        m = self._managed
        return m.config_path if m is not None else None

    @property
    def control_path(self) -> str | None:
        m = self._managed
        return m.master_socket if m is not None else None

    @property
    def work_dir(self) -> str | None:
        m = self._managed
        return m.work_dir if m is not None else None

    def start(self) -> TunnelStatus:
        with self._op_lock:
            with self._lock:
                if self._status.phase in (TunnelPhase.STARTING, TunnelPhase.ACTIVE,
                                          TunnelPhase.STOPPING) or self._managed is not None:
                    raise RuntimeError("tunnel controller is active or cleanup is pending")
                self._generation += 1
                generation = self._generation
                self._stop_event = threading.Event()
                self._stop_requested = False
                self._confirmed_indices = []
                self._remote_requested = False
                self.last_cleanup_ok = None
                self._status = TunnelStatus(
                    phase=TunnelPhase.STARTING,
                    rules=self._initial_rule_statuses(False),
                    remote_listener_withdrawal=WITHDRAWAL_NOT_APPLICABLE)
                starting_status = self._status

            self._phase_started = time.monotonic()
            self._emit(starting_status)

            budgets = self.budgets
            overall_deadline = time.monotonic() + budgets.connect_deadline_s
            preflight = check_route_auth_availability(self.plan, environ=self.environ)
            if preflight is not None:
                return self._fail_startup(
                    generation, CODE_AUTH_PREFLIGHT, stage_index=preflight.stage_index,
                    detail=self._preflight_detail(preflight))

            try:
                managed = ManagedTunnelConfig.create(
                    self.plan, noninteractive=self.noninteractive,
                    known_hosts_file=self.known_hosts_file,
                    server_alive_interval_s=self.budgets.server_alive_interval_s,
                    runtime_dir=self.runtime_dir)
            except (OSError, ValueError, RouteConfigError):
                return self._fail_startup(
                    generation, CODE_MASTER_STARTUP_FAILED,
                    detail="managed config creation failed")

            self._managed = managed
            env = build_tunnel_environment(self.plan, self.environ)
            argv = build_master_argv(
                managed.config_path, managed.master_socket,
                noninteractive=self.noninteractive, ssh_bin=self.ssh_bin)
            stdin_target = subprocess.DEVNULL if self.noninteractive else (
                self.master_stdio_fd if self.master_stdio_fd is not None else subprocess.DEVNULL)
            failure = self._begin_master(argv, env, stdin_target, overall_deadline)
            if failure is not None:
                return self._rollback_and_fail(generation, failure, managed)

            spawn = self._spawn
            assert spawn is not None and spawn.process is not None and spawn.pidfd is not None
            master = spawn.process
            logging.getLogger(__name__).debug("Tunnel master started generation=%d", generation)
            with self._lock:
                self._status = TunnelStatus(
                    phase=TunnelPhase.STARTING,
                    rules=self._initial_rule_statuses(False),
                    master_pid=master.pid,
                    remote_listener_withdrawal=WITHDRAWAL_NOT_APPLICABLE)

            ident = read_process_identity(master.pid)
            boot_id = read_boot_id()
            if (ident is None or ident.ppid != os.getpid()
                    or ident.pgid != master.pid or ident.uid != os.geteuid()
                    or not _pidfd_alive(spawn.pidfd) or not boot_id):
                return self._rollback_and_fail(
                    generation, TunnelError(CODE_MASTER_STARTUP_FAILED,
                                            detail="could not establish master identity"), managed)
            try:
                self._write_owner_record(managed, ident, boot_id)
                self._children = _RouteChildren(
                    master.pid, ident.starttime, managed.config_path,
                    len(self.plan.hops), "/proc")
                if self._stop_event.is_set() or time.monotonic() >= overall_deadline:
                    code = CODE_CANCELLED if self._stop_event.is_set() else CODE_STARTUP_TIMEOUT
                    return self._rollback_and_fail(generation, TunnelError(code), managed)
                spawn.close_gate(allow_exec=True)
            except OSError:
                return self._rollback_and_fail(
                    generation, TunnelError(CODE_MASTER_STARTUP_FAILED,
                                            detail="master handoff failed"), managed)

            failure = self._await_master_ready(managed, master, overall_deadline)
            if failure is not None:
                failure = self._maybe_cancelled(failure)
                return self._rollback_and_fail(generation, failure, managed)

            confirmed = self._confirmed_indices
            for index, rule in enumerate(self.profile.rules):
                remaining = overall_deadline - time.monotonic()
                if self._stop_event.is_set():
                    return self._rollback_and_fail(
                        generation, TunnelError(CODE_CANCELLED, cancelled_rules=len(confirmed)),
                        managed)
                if remaining <= 0:
                    return self._rollback_and_fail(
                        generation, TunnelError(
                            CODE_STARTUP_TIMEOUT, rule_index=index, rule_id=rule.id,
                            cancelled_rules=len(confirmed), detail="startup deadline exhausted"),
                        managed)
                if master.poll() is not None:
                    return self._rollback_and_fail(
                        generation, TunnelError(
                            CODE_MASTER_STARTUP_FAILED, rule_index=index, rule_id=rule.id,
                            master_exit_code=master.poll(), cancelled_rules=len(confirmed)),
                        managed)

                flag, spec = format_forward_spec(rule)
                if rule.kind is TunnelKind.REMOTE:
                    self._remote_requested = True
                res = self._run_mux(
                    managed, "forward", flag, spec,
                    timeout=min(budgets.rule_ack_timeout_s, max(0.05, remaining)),
                    respect_stop=True)
                if res.cancelled or self._stop_event.is_set():
                    return self._rollback_and_fail(
                        generation, TunnelError(CODE_CANCELLED, rule_index=index,
                                                rule_id=rule.id, cancelled_rules=len(confirmed)),
                        managed)
                if master.poll() is not None:
                    return self._rollback_and_fail(
                        generation, TunnelError(
                            CODE_MASTER_STARTUP_FAILED, rule_index=index, rule_id=rule.id,
                            master_exit_code=master.poll(), cancelled_rules=len(confirmed)),
                        managed)
                if res.timed_out:
                    return self._rollback_and_fail(
                        generation, TunnelError(
                            CODE_STARTUP_TIMEOUT, rule_index=index, rule_id=rule.id,
                            cancelled_rules=len(confirmed), detail="rule forward ack timed out"),
                        managed)
                if res.returncode != 0:
                    return self._rollback_and_fail(
                        generation, TunnelError(
                            CODE_RULE_FORWARD_FAILED, rule_index=index, rule_id=rule.id,
                            cancelled_rules=len(confirmed)),
                        managed)
                if rule.kind in (TunnelKind.LOCAL, TunnelKind.DYNAMIC):
                    if not self._await_local_listener(rule, master.pid):
                        return self._rollback_and_fail(
                            generation, TunnelError(
                                CODE_RULE_LISTENER_UNVERIFIED, rule_index=index,
                                rule_id=rule.id, cancelled_rules=len(confirmed)),
                            managed)
                if master.poll() is not None:
                    return self._rollback_and_fail(
                        generation, TunnelError(
                            CODE_MASTER_STARTUP_FAILED, rule_index=index, rule_id=rule.id,
                            master_exit_code=master.poll(), cancelled_rules=len(confirmed)),
                        managed)
                confirmed.append(index)

            activated = False
            with self._lock:
                if not self._stop_event.is_set() and generation == self._generation:
                    rules_status = self._rule_statuses_installed(len(self.profile.rules))
                    st = TunnelStatus(
                        phase=TunnelPhase.ACTIVE, rules=rules_status,
                        master_pid=master.pid, error=None,
                        remote_listener_withdrawal=self._remote_withdrawal_evidence(False))
                    self._status = st
                    self._start_monitor_locked(generation, master, managed)
                    activated = True
            if not activated:
                return self._rollback_and_fail(
                    generation, TunnelError(CODE_CANCELLED),
                    managed)
            self._emit(st)
            return st

    def _rule_statuses_installed(self, count: int) -> tuple[TunnelRuleStatus, ...]:
        out = []
        for index, rule in enumerate(self.profile.rules):
            local_kind = rule.kind in (TunnelKind.LOCAL, TunnelKind.DYNAMIC)
            out.append(TunnelRuleStatus(
                rule_id=rule.id, index=index, kind=rule.kind,
                installed=index < count,
                listener_verified=bool(index < count and local_kind),
                bind_address_guaranteed=bool(index < count and local_kind),
            ))
        return tuple(out)

    def _emit(self, status: TunnelStatus) -> None:
        level = (logging.ERROR if status.phase in (TunnelPhase.LOST, TunnelPhase.FAILED)
                 else logging.WARNING if status.phase is TunnelPhase.STOPPING
                 else logging.DEBUG if status.phase is TunnelPhase.STARTING else logging.INFO)
        now = time.monotonic()
        logging.getLogger(__name__).log(
            level, "Tunnel phase=%s route=%s hops=%d rules=%d types=%s reason=%s "
            "stage_index=%s rule_index=%s cleanup_ok=%s elapsed_ms=%.1f", status.phase.value,
            "direct" if self.plan.is_direct else "routed", len(self.plan.hops),
            len(status.rules), ",".join(sorted({r.kind.value for r in status.rules})),
            status.error.code if status.error else "none",
            status.error.stage_index if status.error else None,
            status.error.rule_index if status.error else None, self.last_cleanup_ok,
            (now - getattr(self, "_phase_started", now)) * 1000)
        cb = self.on_state_change
        if cb is not None:
            try:
                cb(status)
            except Exception:
                pass

    @staticmethod
    def _preflight_detail(issue: RoutePreflightIssue) -> str:
        return "key file unavailable" if issue.kind == "key_file" else "agent socket unavailable"

    def _begin_master(self, argv: list[str], env: dict[str, str], stdin_target: int,
                      deadline: float) -> TunnelError | None:
        try:
            read_gate, write_gate = os.pipe()
        except OSError:
            return TunnelError(CODE_MASTER_STARTUP_FAILED, detail="master gate creation failed")
        spawn = _MasterSpawn(write_gate)
        owner_pid = os.getpid()

        def owner_main():
            try:
                launcher_argv = [
                    sys.executable, "-I", "-S", _LAUNCHER, str(owner_pid),
                    str(threading.get_native_id()), str(read_gate),
                ]
                spawn_options = {"process_group": 0}
                output = subprocess.DEVNULL
                if self.master_stdio_fd is not None:
                    launcher_argv.append("--controlling-tty")
                    spawn_options = {"start_new_session": True}
                    output = stdin_target
                spawn.process = subprocess.Popen(
                    [*launcher_argv, *argv], stdin=stdin_target, stdout=output,
                    stderr=output, env=env, pass_fds=(read_gate,), **spawn_options)
                fd = os.pidfd_open(spawn.process.pid)
                ident = read_process_identity(spawn.process.pid)
                if (ident is not None and ident.ppid == owner_pid
                        and ident.pgid == spawn.process.pid and ident.uid == os.geteuid()
                        and _pidfd_alive(fd)):
                    spawn.pidfd = fd
                else:
                    os.close(fd)
            except (OSError, subprocess.SubprocessError):
                return
            finally:
                os.close(read_gate)
                spawn.ready.set()
                if spawn.process is not None:
                    spawn.release.wait()

        thread = threading.Thread(
            target=owner_main, daemon=True, name=f"ssh-tunnel-owner-{self._generation}")
        try:
            thread.start()
        except RuntimeError:
            os.close(read_gate)
            spawn.close_gate()
            return TunnelError(CODE_MASTER_STARTUP_FAILED, detail="master owner thread failed")
        spawn.thread = thread
        self._spawn = spawn
        while not self._stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return TunnelError(CODE_STARTUP_TIMEOUT, detail="master spawn timed out")
            if spawn.ready.wait(min(0.02, remaining)):
                if spawn.pidfd is None:
                    return TunnelError(CODE_MASTER_STARTUP_FAILED,
                                       detail="master spawn or pidfd_open failed")
                return None
        return TunnelError(CODE_CANCELLED)

    def _write_owner_record(self, managed: ManagedTunnelConfig,
                            ident: ProcessIdentity, boot_id: str) -> None:
        record = {
            "version": 1,
            "work_dir": managed.work_dir,
            "config_path": managed.config_path,
            "pid": ident.pid,
            "pgid": ident.pgid,
            "starttime": ident.starttime,
            "boot_id": boot_id,
            "uid": ident.uid,
            "hop_count": len(self.plan.hops),
        }
        tmp = os.path.join(managed.work_dir, "owner.json.tmp")
        dst = os.path.join(managed.work_dir, OWNER_RECORD_FILENAME)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        managed.extra_owned_files.append(tmp)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fd, 0o600)
            json.dump(record, fh, sort_keys=True)
        os.replace(tmp, dst)
        managed.extra_owned_files.append(dst)

    def _stage_progress(self, managed: ManagedTunnelConfig) -> int:
        done = 0
        for i in range(len(self.plan.hops)):
            if socket_alive(managed.control_path_for_stage(i)):
                done += 1
            else:
                break
        return done

    def _await_master_ready(self, managed: ManagedTunnelConfig,
                            master: subprocess.Popen,
                            deadline: float) -> TunnelError | None:
        budgets = self.budgets
        total_stages = len(self.plan.hops) + 1
        stage_index = 0
        stage_started = time.monotonic()
        while True:
            if master.poll() is not None:
                return TunnelError(
                    CODE_MASTER_STARTUP_FAILED,
                    stage_index=(stage_index if stage_index < len(self.plan.hops) else None),
                    master_exit_code=master.poll())
            now = time.monotonic()
            if self._stop_event.is_set():
                return TunnelError(CODE_CANCELLED)
            if socket_alive(managed.master_socket):
                res = self._run_mux(
                    managed, "check", None, None,
                    timeout=min(budgets.rule_ack_timeout_s, max(0.05, deadline - now)),
                    respect_stop=True)
                if master.poll() is None and res.returncode == 0 and not res.timed_out \
                        and not res.cancelled and socket_alive(managed.master_socket):
                    return None
                if master.poll() is None and not self._stop_event.is_set() \
                        and now >= deadline:
                    return TunnelError(CODE_STARTUP_TIMEOUT, stage_index=len(self.plan.hops))
            if now >= deadline:
                stage = self._stage_progress(managed)
                return TunnelError(
                    CODE_STARTUP_TIMEOUT,
                    stage_index=stage if stage < total_stages else None)
            hop_done = self._stage_progress(managed)
            if hop_done > stage_index:
                stage_index = hop_done
                stage_started = now
            if stage_index < len(self.plan.hops) and now - stage_started > budgets.stage_limit_s:
                return TunnelError(CODE_STARTUP_TIMEOUT, stage_index=stage_index)
            self._stop_event.wait(min(0.05, max(0.01, deadline - now)))

    def _await_local_listener(self, rule: TunnelRule, master_pid: int) -> bool:
        deadline = time.monotonic() + min(1.0, self.budgets.rule_ack_timeout_s)
        while True:
            socks = process_listen_sockets(master_pid, proc_root=self.proc_root)
            if (rule.bind_address, rule.bind_port) in socks:
                return True
            if time.monotonic() >= deadline or self._stop_event.is_set():
                return False
            self._stop_event.wait(0.02)

    def _run_mux(self, managed: ManagedTunnelConfig, operation: str,
                 flag: str | None, spec: str | None, *, timeout: float,
                 respect_stop: bool = True) -> MuxResult:
        argv = build_mux_argv(
            managed.master_socket, operation, flag, spec,
            noninteractive=self.noninteractive, ssh_bin=self.ssh_bin)
        env = build_tunnel_environment(self.plan, self.environ)
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, env=env, close_fds=True,
                process_group=0)
        except OSError:
            return MuxResult(returncode=None)
        deadline = time.monotonic() + max(0.05, timeout)
        timed_out = False
        cancelled = False
        while True:
            rc = proc.poll()
            if rc is not None:
                break
            now = time.monotonic()
            if respect_stop and self._stop_event.is_set():
                cancelled = True
            elif now >= deadline:
                timed_out = True
            if cancelled or timed_out:
                try:
                    fd = os.pidfd_open(proc.pid)
                except OSError:
                    fd = None
                self._pending_mux.append((proc, fd))
                self._reap_mux_clients()
                break
            if respect_stop:
                self._stop_event.wait(0.02)
            else:
                time.sleep(0.02)
        return MuxResult(returncode=proc.poll(), timed_out=timed_out, cancelled=cancelled)

    def _reap_mux_clients(self) -> bool:
        remaining = []
        for proc, fd in self._pending_mux:
            if proc.poll() is None:
                if fd is None:
                    try:
                        fd = os.pidfd_open(proc.pid)
                    except OSError:
                        remaining.append((proc, fd))
                        continue
                _send_pidfd(fd, signal.SIGKILL)
                try:
                    proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    remaining.append((proc, fd))
                    continue
            if fd is not None:
                os.close(fd)
        self._pending_mux = remaining
        return not remaining

    def _stop_master_and_verify(self, managed: ManagedTunnelConfig) -> bool:
        mux_ok = self._reap_mux_clients()
        spawn = self._spawn
        if spawn is None:
            return mux_ok
        spawn.close_gate()
        if not spawn.ready.is_set():
            return False
        master = spawn.process
        if master is None:
            return mux_ok

        children = self._children
        grace = self.budgets.stop_grace_s

        def exited() -> bool:
            master_exited = master.poll() is not None
            children_exited = children is None or (children.scan() and not children.pidfds)
            return master_exited and children_exited

        def wait_until_exited(timeout: float) -> bool:
            deadline = time.monotonic() + timeout
            while not exited():
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.02)
            return True

        if exited():
            return mux_ok
        if master.poll() is None and socket_alive(managed.master_socket):
            self._run_mux(managed, "exit", None, None, timeout=min(1.0, grace), respect_stop=False)
            if wait_until_exited(grace):
                return self._reap_mux_clients()
        for sig, timeout in ((signal.SIGTERM, min(1.5, max(0.3, grace))),
                             (signal.SIGKILL, 2.0)):
            if spawn.pidfd is not None and master.poll() is None:
                _send_pidfd(spawn.pidfd, sig)
            if children is not None:
                children.scan()
                children.signal(sig)
            if wait_until_exited(timeout):
                return self._reap_mux_clients()
        return False

    def _cleanup_attempt(self, managed: ManagedTunnelConfig) -> tuple[bool, bool]:
        if not self._stop_master_and_verify(managed):
            self.last_cleanup_ok = False
            return False, False

        spawn = self._spawn
        if spawn is not None:
            spawn.release.set()
            if spawn.thread is not None:
                spawn.thread.join()
            if spawn.pidfd is not None:
                os.close(spawn.pidfd)
            self._spawn = None
        if self._children is not None:
            self._children.close()
            self._children = None
        local_released = self._check_local_listeners_released(self._confirmed_indices)
        files_clean = managed.cleanup()
        self.last_cleanup_ok = local_released and files_clean
        if files_clean:
            self._managed = None
        return True, local_released

    def _check_local_listeners_released(self, indices: list[int]) -> bool:
        # Only previously verified listeners can be attributed to our attempt.
        for index in indices:
            rule = self.profile.rules[index]
            if rule.kind not in (TunnelKind.LOCAL, TunnelKind.DYNAMIC):
                continue
            if _port_bound_locally(rule, self.proc_root):
                return False
        return True

    def _remote_withdrawal_evidence(self, processes_exited: bool = True) -> str:
        if not self._remote_requested:
            return WITHDRAWAL_NOT_APPLICABLE
        if processes_exited and self.verify_remote_withdrawn is not None:
            try:
                for rule in self.profile.rules:
                    if rule.kind is TunnelKind.REMOTE and not self.verify_remote_withdrawn(rule):
                        return WITHDRAWAL_UNVERIFIED
                return WITHDRAWAL_VERIFIED
            except Exception:
                return WITHDRAWAL_UNVERIFIED
        return WITHDRAWAL_UNVERIFIED

    def _maybe_cancelled(self, failure: TunnelError) -> TunnelError:
        if failure.code == CODE_STARTUP_TIMEOUT and self._stop_event.is_set():
            return TunnelError(CODE_CANCELLED, stage_index=failure.stage_index,
                               rule_index=failure.rule_index, rule_id=failure.rule_id)
        return failure

    def _fail_startup(self, generation: int, code: str, *,
                      stage_index: int | None = None,
                      detail: str = "") -> TunnelStatus:
        err = TunnelError(code, stage_index=stage_index, detail=detail)
        phase = TunnelPhase.STOPPED if self._stop_requested else TunnelPhase.FAILED
        with self._lock:
            if generation != self._generation:
                return self._status
            rules = self._initial_rule_statuses(False)
            self._status = TunnelStatus(
                phase=phase, rules=rules, master_pid=None, error=err,
                remote_listener_withdrawal=self._remote_withdrawal_evidence())
            st = self._status
        self._emit(st)
        if phase is TunnelPhase.STOPPED:
            return st
        raise TunnelStartError(err, st)

    def _rollback_and_fail(self, generation: int, error: TunnelError,
                           managed: ManagedTunnelConfig) -> TunnelStatus:
        spawn = self._spawn
        master = spawn.process if spawn is not None and spawn.ready.is_set() else None
        confirmed = self._confirmed_indices
        cancel_deadline = time.monotonic() + min(4.0, max(1.0, self.budgets.stop_grace_s))
        if master is not None and not self._stop_event.is_set():
            for index in reversed(confirmed):
                remaining = cancel_deadline - time.monotonic()
                if remaining <= 0 or master.poll() is not None \
                        or not socket_alive(managed.master_socket):
                    break
                flag, spec = format_forward_spec(self.profile.rules[index])
                self._run_mux(managed, "cancel", flag, spec,
                              timeout=min(1.0, remaining), respect_stop=False)

        exited, local_released = self._cleanup_attempt(managed)
        remote_state = self._remote_withdrawal_evidence(exited)
        detail = error.detail
        if not self.last_cleanup_ok:
            detail = " ".join(filter(None, (detail, CODE_CLEANUP_INCOMPLETE.lower())))
        final_error = TunnelError(
            error.code, stage_index=error.stage_index,
            rule_index=error.rule_index, rule_id=error.rule_id,
            master_exit_code=error.master_exit_code if master is None else master.returncode,
            cancelled_rules=len(confirmed),
            local_listeners_released=local_released,
            remote_listener_withdrawal=remote_state,
            detail=detail)

        cancelled = error.code == CODE_CANCELLED or self._stop_requested
        phase = TunnelPhase.FAILED
        if cancelled:
            phase = TunnelPhase.STOPPED if self.last_cleanup_ok else TunnelPhase.STOPPING
        with self._lock:
            if generation == self._generation:
                self._status = TunnelStatus(
                    phase=phase, rules=self._initial_rule_statuses(False),
                    master_pid=master.pid if master is not None and not exited else None,
                    error=final_error, remote_listener_withdrawal=remote_state)
            st = self._status
        self._emit(st)
        if cancelled:
            return st
        raise TunnelStartError(final_error, st)

    def _start_monitor_locked(self, generation: int, master: subprocess.Popen,
                              managed: ManagedTunnelConfig) -> None:
        mon_stop = threading.Event()
        self._monitor_stop = mon_stop
        thread = threading.Thread(
            target=self._monitor_loop, args=(generation, master, managed, mon_stop),
            daemon=True, name=f"ssh-tunnel-monitor-{generation}")
        self._monitor_thread = thread
        thread.start()

    def _monitor_loop(self, generation: int, master: subprocess.Popen,
                      managed: ManagedTunnelConfig, mon_stop: threading.Event) -> None:
        """Serialize loss cleanup with stop and the next start, including fd release."""
        while not mon_stop.wait(max(0.01, self.budgets.monitor_interval_s)):
            with self._op_lock:
                with self._lock:
                    if (generation != self._generation or self._stop_requested
                            or self._status.phase is not TunnelPhase.ACTIVE):
                        return
                    rc = master.poll()
                    if rc is None:
                        continue
                    self._status = TunnelStatus(
                        phase=TunnelPhase.LOST, rules=self._initial_rule_statuses(False),
                        master_pid=master.pid,
                        error=TunnelError(CODE_CONNECTION_LOST, master_exit_code=rc),
                        remote_listener_withdrawal=self._remote_withdrawal_evidence(False))

                exited, local_released = self._cleanup_attempt(managed)
                remote_state = self._remote_withdrawal_evidence(exited)
                detail = "" if self.last_cleanup_ok else CODE_CLEANUP_INCOMPLETE.lower()
                err = TunnelError(
                    CODE_CONNECTION_LOST, master_exit_code=rc,
                    local_listeners_released=local_released,
                    remote_listener_withdrawal=remote_state, detail=detail)
                with self._lock:
                    self._status = TunnelStatus(
                        phase=TunnelPhase.LOST, rules=self._initial_rule_statuses(False),
                        master_pid=master.pid, error=err, remote_listener_withdrawal=remote_state)
                    st = self._status
            if self.status is st:
                self._emit(st)
            return

    def stop(self, timeout_s: float | None = None) -> TunnelStatus:
        """Stop the owned attempt or retain its resources for an explicit retry."""
        logging.getLogger(__name__).debug("Tunnel stop requested")
        with self._lock:
            self._stop_requested = True
            self._stop_event.set()
        grace = self.budgets.stop_grace_s if timeout_s is None else max(0.1, timeout_s)
        if not self._op_lock.acquire(timeout=grace + 15.0):
            raise RuntimeError("timed out acquiring tunnel operation lock in stop()")
        try:
            self._phase_started = time.monotonic()
            mon_thread = self._monitor_thread
            if self._monitor_stop is not None:
                self._monitor_stop.set()
            self._monitor_stop = self._monitor_thread = None
            previous = self.status
            managed = self._managed
            if managed is None:
                exited = True
                local_released = self._check_local_listeners_released(self._confirmed_indices)
                self.last_cleanup_ok = local_released
            else:
                exited, local_released = self._cleanup_attempt(managed)

            remote_state = self._remote_withdrawal_evidence(exited)
            err = None
            if previous.phase is TunnelPhase.LOST:
                phase = TunnelPhase.LOST
                err = TunnelError(
                    CODE_CONNECTION_LOST, master_exit_code=previous.error.master_exit_code,
                    local_listeners_released=local_released, remote_listener_withdrawal=remote_state,
                    detail="" if self.last_cleanup_ok else CODE_CLEANUP_INCOMPLETE.lower())
            elif self.last_cleanup_ok:
                phase = TunnelPhase.STOPPED
            else:
                phase = TunnelPhase.STOPPING
                err = TunnelError(CODE_CLEANUP_INCOMPLETE, local_listeners_released=local_released,
                                  remote_listener_withdrawal=remote_state)

            with self._lock:
                self._generation += 1
                self._status = TunnelStatus(
                    phase=phase, rules=self._initial_rule_statuses(False),
                    master_pid=None if exited else previous.master_pid,
                    error=err, remote_listener_withdrawal=remote_state)
                st = self._status
            self._emit(st)
        finally:
            self._op_lock.release()
        if mon_thread is not None and mon_thread is not threading.current_thread():
            mon_thread.join(timeout=min(grace, 3.0))
        return st

    def __enter__(self) -> TunnelController:
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()


def _port_bound_locally(rule: TunnelRule, proc_root: str) -> bool:
    target_ip = ipaddress.ip_address(rule.bind_address)
    for table in (f"{proc_root}/net/tcp", f"{proc_root}/net/tcp6"):
        try:
            with open(table, encoding="ascii") as fh:
                lines = fh.read().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            cols = line.split()
            if len(cols) < 5 or cols[3] != "0A":
                continue
            parts = cols[1].split(":")
            if len(parts) != 2:
                continue
            ip_s = _decode_proc_ip(parts[0])
            try:
                port = int(parts[1], 16)
            except ValueError:
                continue
            if port != rule.bind_port or ip_s is None:
                continue
            ip = ipaddress.ip_address(ip_s)
            if ip == target_ip or ip.is_unspecified:
                return True
    return False


@dataclass(frozen=True)
class StaleRecoveryReport:
    status: str
    signaled_pids: tuple[int, ...] = ()
    removed_files: tuple[str, ...] = ()
    work_dir_removed: bool = False


def _safe_owned_work_dir(record_path: str, runtime_base: str) -> tuple[str, str] | None:
    base_real = os.path.realpath(runtime_base)
    parent = os.path.dirname(os.path.abspath(record_path))
    if os.path.basename(os.path.abspath(record_path)) != OWNER_RECORD_FILENAME:
        return None
    try:
        st_dir = os.lstat(parent)
    except OSError:
        return None
    if not stat.S_ISDIR(st_dir.st_mode) or stat.S_ISLNK(st_dir.st_mode):
        return None
    if not os.path.basename(parent).startswith(WORK_DIR_PREFIX):
        return None
    if st_dir.st_uid != os.geteuid() or (st_dir.st_mode & 0o077) != 0:
        return None
    if os.path.realpath(parent) != parent:
        return None
    if os.path.dirname(os.path.realpath(parent)) != base_real:
        return None
    return parent, base_real


def recover_stale_tunnel(record_path: str, *, runtime_dir: str | None = None,
                         proc_root: str = "/proc",
                         grace_s: float = 2.0) -> StaleRecoveryReport:
    base = runtime_dir if runtime_dir is not None else _runtime_base_dir()
    paths = _safe_owned_work_dir(record_path, base)
    if paths is None:
        return StaleRecoveryReport(status="refused_unsafe_record")
    work_dir, _ = paths
    unsafe = StaleRecoveryReport(status="refused_unsafe_record")
    mismatch = StaleRecoveryReport(status="refused_identity_mismatch")
    try:
        fd = os.open(record_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as fh:
            st_file = os.fstat(fh.fileno())
            if (not stat.S_ISREG(st_file.st_mode) or st_file.st_uid != os.geteuid()
                    or stat.S_IMODE(st_file.st_mode) != 0o600):
                return unsafe
            record = json.load(fh)
    except (OSError, ValueError):
        return unsafe

    config_path = os.path.join(work_dir, CONFIG_FILENAME)
    if not isinstance(record, dict) or record.get("work_dir") != work_dir \
            or record.get("config_path") != config_path:
        return unsafe
    integer_fields = ("version", "pid", "pgid", "starttime", "uid", "hop_count")
    if any(type(record.get(key)) is not int for key in integer_fields):
        return unsafe
    pid, pgid, starttime = record["pid"], record["pgid"], record["starttime"]
    hop_count, uid, boot_id = record["hop_count"], record["uid"], record.get("boot_id")
    if (record["version"] != 1 or pid <= 1 or pgid != pid or starttime <= 0
            or uid != os.geteuid() or not 0 <= hop_count <= MAX_ROUTE_HOPS
            or not isinstance(boot_id, str) or not boot_id):
        return unsafe
    current_boot = read_boot_id(proc_root=proc_root)
    if current_boot != boot_id:
        return mismatch
    try:
        if not os.path.samefile(proc_root, "/proc"):
            return unsafe
    except OSError:
        return unsafe

    children = _RouteChildren(pgid, starttime, config_path, hop_count, proc_root)
    master_fd = None
    signaled: list[int] = []
    try:
        try:
            master_fd = os.pidfd_open(pid)
        except ProcessLookupError:
            if os.path.lexists(f"{proc_root}/{pid}"):
                return mismatch
        except (OSError, OverflowError):
            return mismatch
        if master_fd is not None:
            ident = read_process_identity(pid, proc_root=proc_root)
            events = _pidfd_events(master_fd)
            if events & select.POLLIN:
                if ident is not None and (
                        ident.state != "Z" or ident.starttime != starttime
                        or ident.uid != uid or ident.pgid != pgid):
                    return mismatch
            elif events or not process_matches_master(
                    ident, starttime=starttime, pgid=pgid, config_path=config_path, uid=uid,
                    expected_boot_id=boot_id, current_boot_id=current_boot):
                return mismatch
        if not children.scan():
            return mismatch

        def exited() -> bool:
            master_exited = master_fd is None or bool(_pidfd_events(master_fd) & select.POLLIN)
            # Wait for the master to exit before scanning for ProxyJump children it could still spawn.
            certain = children.scan()
            return certain and master_exited and not children.pidfds

        for sig, timeout in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 2.0)):
            if exited():
                break
            if not children.scan():
                return StaleRecoveryReport("cleanup_incomplete", tuple(signaled))
            if master_fd is not None and _pidfd_alive(master_fd) and _send_pidfd(master_fd, sig):
                signaled.append(pid)
            signaled.extend(children.signal(sig))
            deadline = time.monotonic() + timeout
            while not exited() and time.monotonic() < deadline:
                time.sleep(0.03)
        if not exited():
            return StaleRecoveryReport("cleanup_incomplete", tuple(signaled))
    finally:
        children.close()
        if master_fd is not None:
            os.close(master_fd)

    socket_files = [os.path.join(work_dir, MASTER_SOCKET_FILENAME)] + [
        os.path.join(work_dir, f"cm-hop-{i}.sock") for i in range(hop_count)]
    complete, removed = _finalize_attempt_files(
        work_dir, (config_path, *socket_files, os.path.join(work_dir, "owner.json.tmp")),
        record_path)
    if not complete:
        return StaleRecoveryReport("cleanup_incomplete", tuple(signaled), removed)
    return StaleRecoveryReport(
        status="stopped_verified_owned" if signaled else "cleaned_dead_process",
        signaled_pids=tuple(signaled), removed_files=removed, work_dir_removed=True)
