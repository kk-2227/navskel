from __future__ import annotations

import os
import platform
import re
import socket
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass

from navskel.i18n import _
from navskel.models import AuthMethod, ConnectionPlan, MAX_ROUTE_HOPS
from navskel.ssh_argv import build_route_ssh_argv, build_ssh_argv

FIRST_HOP_CONNECT_TIMEOUT_S = 10
STAGE_CONNECT_LIMIT_S = 20.0
ROUTE_CONNECT_DEADLINE_S = 90.0
USER_WAIT_LIMIT_S = 300.0
WATCHDOG_INTERVAL_S = 0.15
PROMPT_GAP_TOLERANCE_S = 2.0
MAX_SUN_PATH_BYTES = 100
SERVER_ALIVE_INTERVAL_S = 15
SERVER_ALIVE_COUNT_MAX = 3

# OpenSSH ignores missing Include paths, so both distro paths can be listed.
SYSTEM_CONFIG_INCLUDES = ("/etc/ssh/ssh_config", "/etc/openssh/ssh_config")

TARGET_ALIAS = "sshm-target"
SAFE_DIR_BASE_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
HOP_ALIAS_PREFIX = "sshm-hop-"

_SYS_READ_NR_BY_MACHINE = {"x86_64": 0, "amd64": 0, "aarch64": 63, "arm64": 63}


def hop_alias(index: int) -> str:
    return f"{HOP_ALIAS_PREFIX}{index}"


class RouteConfigError(ValueError):
    def __init__(self, code: str, *, field: str, stage_index: int | None = None):
        super().__init__(f"route config rejected: {code} ({field})")
        self.code = code
        self.field = field
        self.stage_index = stage_index


def _has_control_chars(value: str) -> bool:
    for ch in value:
        code = ord(ch)
        if code < 32 or code == 127 or unicodedata.category(ch) == "Cc":
            return True
    return False


def quote_config_string(value: str) -> str:
    escaped = value.replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _validate_host_value(host, stage_index: int) -> str:
    if not isinstance(host, str) or not host:
        raise RouteConfigError("host_empty", field="host", stage_index=stage_index)
    if host.startswith("-") or host != host.strip() or any(ch.isspace() for ch in host):
        raise RouteConfigError("host_whitespace_or_option", field="host", stage_index=stage_index)
    if _has_control_chars(host) or any(ch in host for ch in ('"', "'", "\\", "#")):
        raise RouteConfigError("host_unsafe_chars", field="host", stage_index=stage_index)
    # OpenSSH expands %% to a literal percent, including in IPv6 zone IDs.
    return host.replace("%", "%%")


def _validate_username_value(username, stage_index: int) -> str:
    if not isinstance(username, str) or not username:
        raise RouteConfigError("username_empty", field="username", stage_index=stage_index)
    if username.startswith("-") or any(ch.isspace() for ch in username) \
            or _has_control_chars(username):
        raise RouteConfigError("username_unsafe_chars", field="username", stage_index=stage_index)
    return quote_config_string(username)


def _validate_key_path_value(key_path, stage_index: int) -> str:
    if not isinstance(key_path, str) or not key_path or not key_path.strip():
        raise RouteConfigError("key_path_empty", field="key_path", stage_index=stage_index)
    if key_path.startswith("-"):
        raise RouteConfigError("key_path_option_injection", field="key_path", stage_index=stage_index)
    if _has_control_chars(key_path):
        raise RouteConfigError("key_path_control_chars", field="key_path", stage_index=stage_index)
    return quote_config_string(key_path)


def _validate_safe_absolute_path(value: str, *, max_bytes: int | None = None) -> str:
    if not isinstance(value, str) or not value.startswith("/"):
        raise ValueError("path must be absolute")
    if "%" in value or _has_control_chars(value) or any(ch.isspace() for ch in value):
        raise ValueError("path has unsafe characters")
    if not SAFE_DIR_BASE_RE.fullmatch(value) or "/../" in value or "//" in value:
        raise ValueError("path has unsafe characters")
    if max_bytes is not None and len(os.fsencode(value)) >= max_bytes:
        raise ValueError("path too long")
    return value


def _auth_config_lines(snapshot, stage_index: int) -> list[str]:
    method = snapshot.auth_method
    if method is AuthMethod.KEY_FILE:
        return [
            f"    IdentityFile {_validate_key_path_value(snapshot.key_path, stage_index)}",
            "    IdentitiesOnly yes",
            "    IdentityAgent none",
        ]
    if method is AuthMethod.PASSWORD:
        return [
            "    PubkeyAuthentication no",
            "    PreferredAuthentications password,keyboard-interactive",
            "    NumberOfPasswordPrompts 3",
            "    IdentityAgent none",
        ]
    if method is AuthMethod.SSH_AGENT:
        return [
            "    IdentityFile none",
            "    IdentityAgent SSH_AUTH_SOCK",
        ]
    raise RouteConfigError("auth_method", field="auth_method", stage_index=stage_index)


def _endpoint_lines(snapshot, alias: str, control_path: str,
                    stage_index: int, is_target: bool, hop_count: int) -> list[str]:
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
        "    ConnectionAttempts 1",
        "    ControlMaster auto",
        f"    ControlPath {control_path}",
        "    ControlPersist no",
    ]
    if is_target and hop_count:
        aliases = ",".join(hop_alias(i) for i in range(hop_count))
        lines.append(f"    ProxyJump {aliases}")
    elif not is_target:
        lines.append("    ProxyCommand none")
        lines.append("    ProxyJump none")
        if stage_index == 0:
            lines.append(f"    ConnectTimeout {FIRST_HOP_CONNECT_TIMEOUT_S}")
    return lines


def _common_tail_lines(known_hosts_file: str | None) -> list[str]:
    lines = [
        f"    ServerAliveInterval {SERVER_ALIVE_INTERVAL_S}",
        f"    ServerAliveCountMax {SERVER_ALIVE_COUNT_MAX}",
    ]
    if known_hosts_file is not None:
        if not isinstance(known_hosts_file, str) or not known_hosts_file.startswith("/") \
                or _has_control_chars(known_hosts_file):
            raise ValueError("known_hosts_file must be a safe absolute path")
        lines.append(f"    UserKnownHostsFile {quote_config_string(known_hosts_file)}")
    lines.extend(f"Include {sys_cfg}" for sys_cfg in SYSTEM_CONFIG_INCLUDES)
    return lines


def compile_direct_config(*, known_hosts_file: str | None = None) -> str:
    # The endpoint and authentication stay in argv, so system Host blocks still match the real host.
    return "\n".join([
        "# Managed OpenSSH direct configuration; temporary, no secrets.",
        "Host *",
        "    HostName %h",
        "    IdentityAgent SSH_AUTH_SOCK",
        "    ControlMaster no",
        "    ControlPath none",
        *_common_tail_lines(known_hosts_file),
    ]) + "\n"


def compile_route_config(plan: ConnectionPlan, *, config_path: str,
                         control_paths: tuple[str, ...],
                         known_hosts_file: str | None = None) -> str:
    if not isinstance(plan, ConnectionPlan):
        raise ValueError("plan: ожидается ConnectionPlan")
    if plan.is_direct:
        raise ValueError("route config requires non-direct plan")
    hop_count = len(plan.hops)
    if hop_count > MAX_ROUTE_HOPS:
        raise RouteConfigError("too_many_hops", field="hops")
    if not isinstance(control_paths, tuple) or len(control_paths) != hop_count + 1:
        raise ValueError("control_paths must have len(hops) + 1 items")
    safe_socks = []
    for sp in control_paths:
        _validate_safe_absolute_path(sp, max_bytes=MAX_SUN_PATH_BYTES)
        safe_socks.append(sp)
    safe_config_path = _validate_safe_absolute_path(config_path)
    if not isinstance(safe_config_path, str):
        raise ValueError("invalid config_path")

    hop_aliases = tuple(hop_alias(i) for i in range(hop_count))
    lines = ["# Managed OpenSSH route configuration; temporary, no secrets."]
    for idx, snap in enumerate(plan.hops):
        lines.extend(_endpoint_lines(snap, hop_aliases[idx], safe_socks[idx],
                                     idx, False, hop_count))
    lines.extend(_endpoint_lines(plan.target, TARGET_ALIAS, safe_socks[hop_count],
                                 hop_count, True, hop_count))
    lines.extend([
        "Host *",
        "    ForwardAgent no",
        "    StrictHostKeyChecking ask",
        "    PermitLocalCommand no",
        "    ClearAllForwardings yes",
        "    ConnectionAttempts 1",
        *_common_tail_lines(known_hosts_file),
    ])
    return "\n".join(lines) + "\n"


class ManagedRouteConfig:
    def __init__(self, *, plan: ConnectionPlan, work_dir: str, config_path: str,
                 control_paths: tuple[str, ...], argv: list[str]):
        self.plan = plan
        self.work_dir = work_dir
        self.config_path = config_path
        self.control_paths = control_paths
        self.argv = argv
        self._cleaned = False

    @classmethod
    def create(cls, plan: ConnectionPlan, *, runtime_dir: str | None = None,
               known_hosts_file: str | None = None) -> ManagedRouteConfig:
        if not isinstance(plan, ConnectionPlan):
            raise ValueError("plan: ожидается ConnectionPlan")
        base = runtime_dir if runtime_dir is not None else _runtime_base_dir()
        _validate_safe_absolute_path(base)
        work_dir = tempfile.mkdtemp(prefix="navskel-r-", dir=base)
        os.chmod(work_dir, 0o700)
        hop_count = len(plan.hops)
        control_paths = () if plan.is_direct else tuple(
            os.path.join(work_dir, f"cm-{i}.sock") for i in range(hop_count + 1))
        config_path = os.path.join(work_dir, "ssh_config")
        try:
            for sp in control_paths:
                _validate_safe_absolute_path(sp, max_bytes=MAX_SUN_PATH_BYTES)
            if plan.is_direct:
                text = compile_direct_config(known_hosts_file=known_hosts_file)
                argv = build_ssh_argv(plan.target, config_path=config_path)
            else:
                text = compile_route_config(
                    plan, config_path=config_path, control_paths=control_paths,
                    known_hosts_file=known_hosts_file)
                argv = build_route_ssh_argv(config_path, TARGET_ALIAS)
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
            for sp in control_paths:
                try:
                    os.unlink(sp)
                except OSError:
                    pass
            try:
                os.unlink(config_path)
            except OSError:
                pass
            try:
                os.rmdir(work_dir)
            except OSError:
                pass
            raise
        return cls(plan=plan, work_dir=work_dir, config_path=config_path,
                   control_paths=control_paths, argv=argv)

    def control_path_for_stage(self, stage_index: int) -> str:
        return self.control_paths[stage_index]

    def cleanup(self) -> bool:
        """Remove only this attempt's config and sockets after all its processes have stopped."""
        for path in (self.config_path, *self.control_paths):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError:
                pass
        try:
            os.rmdir(self.work_dir)
            self._cleaned = True
            return True
        except OSError:
            return not os.path.exists(self.work_dir)


def _runtime_base_dir() -> str:
    candidate = os.environ.get("XDG_RUNTIME_DIR")
    if candidate and candidate.startswith("/"):
        try:
            st = os.stat(candidate)
            safe = SAFE_DIR_BASE_RE.fullmatch(candidate) \
                and "%" not in candidate and " " not in candidate \
                and st.st_uid == os.geteuid() and (st.st_mode & 0o077) == 0
            if safe:
                return candidate
        except OSError:
            pass
    return tempfile.gettempdir()


def build_route_environment(plan: ConnectionPlan, environ=None) -> list[str]:
    from navskel.i18n import restore_startup_locale

    source = os.environ if environ is None else environ
    env = dict(source)
    if environ is None:
        restore_startup_locale(env)
    env["TERM"] = "xterm-256color"
    env["SSH_ASKPASS_REQUIRE"] = "never"
    uses_agent = any(s.auth_method is AuthMethod.SSH_AGENT
                     for s in (*plan.hops, plan.target))
    if uses_agent:
        if "SSH_AUTH_SOCK" in source and source["SSH_AUTH_SOCK"]:
            env["SSH_AUTH_SOCK"] = source["SSH_AUTH_SOCK"]
        else:
            env.pop("SSH_AUTH_SOCK", None)
    else:
        # VTE merges envv with its environment, so an empty value masks the agent socket.
        env["SSH_AUTH_SOCK"] = ""
    return [f"{name}={value}" for name, value in env.items()]


@dataclass(frozen=True)
class RoutePreflightIssue:
    stage_index: int
    kind: str


def _agent_socket_available(address: str | None) -> bool:
    if not address:
        return False
    if address.startswith("@"):
        address = "\0" + address[1:]
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.settimeout(0.5)
        client.connect(address)
    except (OSError, ValueError):
        return False
    finally:
        client.close()
    return True


def check_route_auth_availability(plan: ConnectionPlan, *,
                                  environ=None) -> RoutePreflightIssue | None:
    source = os.environ if environ is None else environ
    stages = (*plan.hops, plan.target)
    for index, snap in enumerate(stages):
        if snap.auth_method is AuthMethod.KEY_FILE:
            path = os.path.expanduser(snap.key_path or "")
            if not path or not os.path.isfile(path) or not os.access(path, os.R_OK):
                return RoutePreflightIssue(index, "key_file")
        elif snap.auth_method is AuthMethod.SSH_AGENT:
            if not _agent_socket_available(source.get("SSH_AUTH_SOCK")):
                return RoutePreflightIssue(index, "ssh_agent")
    return None


@dataclass(frozen=True)
class ProcessRow:
    pid: int
    ppid: int
    syscall_nr: int | None
    fd_target: str | None
    argv: tuple[str, ...]


@dataclass(frozen=True)
class PromptObservation:
    user_waiting: bool
    stage_index: int | None
    uncertain_stage: bool


def analyze_process_rows(rows: dict[int, ProcessRow], *, root_pid: int,
                         hop_count: int, sys_read_nr: int) -> PromptObservation:
    family = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, row in rows.items():
            if row.ppid in family and pid not in family:
                family.add(pid)
                changed = True
    aliases = {hop_alias(i): i for i in range(hop_count)}
    aliases[TARGET_ALIAS] = hop_count
    tty_stages: set[int] = set()
    unknown_tty_reader = False
    any_tty_read = False
    for pid in family:
        row = rows.get(pid)
        if row is None or row.syscall_nr != sys_read_nr or row.fd_target is None:
            continue
        target = row.fd_target
        if target != "/dev/tty" and not target.startswith("/dev/pts/"):
            continue
        any_tty_read = True
        last_arg = row.argv[-1] if row.argv else ""
        if last_arg in aliases:
            tty_stages.add(aliases[last_arg])
        else:
            unknown_tty_reader = True
    if not any_tty_read:
        return PromptObservation(False, None, False)
    if not unknown_tty_reader and len(tty_stages) == 1:
        return PromptObservation(True, next(iter(tty_stages)), False)
    return PromptObservation(True, None, True)


def _sys_read_number() -> int | None:
    return _SYS_READ_NR_BY_MACHINE.get(platform.machine())


def read_prompt_observation(proc_root: str, *, root_pid: int,
                            hop_count: int) -> PromptObservation | None:
    """Read process prompt state off the GTK thread; incomplete observations are inconclusive."""
    sys_read_nr = _sys_read_number()
    if sys_read_nr is None:
        return None
    try:
        entries = [int(name) for name in os.listdir(proc_root) if name.isdigit()]
    except OSError:
        return None
    ppids: dict[int, int] = {}
    for pid in entries:
        try:
            with open(f"{proc_root}/{pid}/stat", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            end = text.rfind(")")
            if end < 0:
                continue
            fields = text[end + 2:].split()
            ppids[pid] = int(fields[1])
        except (OSError, ValueError, IndexError):
            continue
    family = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, ppid in ppids.items():
            if ppid in family and pid not in family:
                family.add(pid)
                changed = True
    rows: dict[int, ProcessRow] = {}
    for pid in family:
        try:
            with open(f"{proc_root}/{pid}/cmdline", "rb") as fh:
                raw_cmd = fh.read()
            argv = tuple(p.decode("utf-8", "replace")
                         for p in raw_cmd.split(b"\0") if p)
            syscall_nr = None
            fd_target = None
            try:
                with open(f"{proc_root}/{pid}/syscall", encoding="ascii") as fh:
                    sc = fh.read().split()
                if sc and sc[0] != "-1":
                    syscall_nr = int(sc[0])
                    if syscall_nr == sys_read_nr and len(sc) > 1:
                        fd = int(sc[1], 16)
                        try:
                            fd_target = os.readlink(f"{proc_root}/{pid}/fd/{fd}")
                        except OSError:
                            fd_target = None
            except (OSError, ValueError, IndexError):
                syscall_nr = None
            rows[pid] = ProcessRow(pid, ppids.get(pid, 0), syscall_nr, fd_target, argv)
        except (OSError, ValueError):
            continue
    return analyze_process_rows(rows, root_pid=root_pid, hop_count=hop_count,
                                sys_read_nr=sys_read_nr)


def socket_alive(path: str, *, timeout: float = 0.05) -> bool:
    if not os.path.exists(path):
        return False
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(path)
    except OSError:
        return False
    finally:
        sock.close()
    return True


@dataclass(frozen=True)
class RouteBudgets:
    stage_limit_s: float = STAGE_CONNECT_LIMIT_S
    route_deadline_s: float = ROUTE_CONNECT_DEADLINE_S
    user_wait_limit_s: float = USER_WAIT_LIMIT_S
    interval_s: float = WATCHDOG_INTERVAL_S
    prompt_gap_tolerance_s: float = PROMPT_GAP_TOLERANCE_S


@dataclass(frozen=True)
class RouteTimeoutEvent:
    kind: str
    stage_index: int | None
    completed_stages: int
    uncertain: bool = False


def format_stage_label(plan: ConnectionPlan, stage_index: int | None) -> str:
    if stage_index is None:
        return _("stage not determined")
    if 0 <= stage_index < len(plan.hops):
        snap = plan.hops[stage_index]
        return _("hop %(index)s (%(endpoint)s)") % {
            "index": stage_index + 1,
            "endpoint": f"{snap.username}@{snap.host}:{snap.port}",
        }
    if stage_index == len(plan.hops):
        snap = plan.target
        return _("target (%(endpoint)s)") % {
            "endpoint": f"{snap.username}@{snap.host}:{snap.port}",
        }
    return _("stage not determined")


def format_preflight_issue_status(issue: RoutePreflightIssue,
                                  plan: ConnectionPlan) -> str:
    if issue.stage_index == len(plan.hops):
        from navskel.ui.ssh_auth_hints import unavailable_auth_hint
        snap = plan.target
        if issue.kind == "key_file":
            hint = unavailable_auth_hint(snap, key_file_available=False)
        else:
            hint = unavailable_auth_hint(snap, agent_available=False)
        if hint is not None:
            return hint
    if issue.kind == "key_file":
        return _(
            "Route stage %(stage)s: key file unavailable; check the path "
            "and read permissions") % {
            "stage": format_stage_label(plan, issue.stage_index)}
    return _(
        "Route stage %(stage)s: SSH agent unavailable; check SSH_AUTH_SOCK "
        "and the running agent") % {
        "stage": format_stage_label(plan, issue.stage_index)}


def format_route_timeout_status(event: RouteTimeoutEvent,
                                plan: ConnectionPlan) -> str:
    if event.kind == "user_wait_timeout":
        if event.stage_index is not None and not event.uncertain:
            return _(
                "Authentication prompt timed out on %(stage)s") % {
                "stage": format_stage_label(plan, event.stage_index)}
        return _("Authentication prompt timed out; stage not determined")
    if event.kind == "stage_timeout" and event.stage_index is not None:
        return _(
            "Route stage timed out on %(stage)s (network or non-interactive "
            "stage limit)") % {"stage": format_stage_label(plan, event.stage_index)}
    if event.kind == "route_timeout":
        return _(
            "Route connection deadline exceeded; current stage: %(stage)s") % {
            "stage": format_stage_label(plan, event.stage_index)}
    return _("Route connection timed out; stage not determined")


def format_route_exit_status(status, *, established: bool) -> str:
    try:
        code = os.waitstatus_to_exitcode(status)
    except (TypeError, ValueError):
        code = None
    if established and code is not None and code >= 0:
        return _("SSH process exited (code %(code)s)") % {"code": code}
    if code is not None and code >= 0:
        return _(
            "Route SSH exited (code %(code)s); failure stage is not "
            "determined (see terminal output)") % {"code": code}
    return _(
        "Route SSH stopped before completing; failure stage is not "
        "determined (see terminal output)")


class RouteWatchdog:
    def __init__(self, managed: ManagedRouteConfig, root_pid: int,
                 budgets: RouteBudgets | None = None,
                 on_timeout=None, on_established=None, *, proc_root: str = "/proc"):
        self.plan = managed.plan
        self.managed = managed
        self.root_pid = root_pid
        self.budgets = budgets or RouteBudgets()
        self.on_timeout = on_timeout
        self.on_established = on_established
        self.proc_root = proc_root
        self.established = False
        self.completed_stages = 0
        self.last_prompt_stage: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._callback_sent = False

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="ssh-route-watchdog")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        budgets = self.budgets
        total_stages = len(self.plan.hops) + 1
        stage_index = 0
        stage_spent = 0.0
        route_spent = 0.0
        user_wait_spent = 0.0
        gap_since_prompt = 0.0
        last_tick = time.monotonic()

        while not self._stop.is_set():
            if not os.path.exists(f"{self.proc_root}/{self.root_pid}"):
                return
            while stage_index < total_stages and socket_alive(
                    self.managed.control_path_for_stage(stage_index)):
                stage_index += 1
                self.completed_stages = stage_index
                stage_spent = 0.0
            if stage_index == total_stages:
                self.established = True
                callback = self.on_established
                if callback is not None and not self._stop.is_set():
                    try:
                        callback()
                    except Exception:
                        pass
                return

            obs = read_prompt_observation(
                self.proc_root, root_pid=self.root_pid,
                hop_count=len(self.plan.hops))
            now = time.monotonic()
            dt = max(0.0, now - last_tick)
            last_tick = now
            user_waiting = bool(obs is not None and obs.user_waiting)
            if user_waiting:
                user_wait_spent += dt
                gap_since_prompt = 0.0
                self.last_prompt_stage = obs.stage_index
                in_prompt_window = True
            else:
                gap_since_prompt += dt
                if gap_since_prompt > budgets.prompt_gap_tolerance_s:
                    user_wait_spent = 0.0
                    in_prompt_window = False
                else:
                    in_prompt_window = user_wait_spent > 0.0

            if user_wait_spent > budgets.user_wait_limit_s:
                self._emit_timeout(RouteTimeoutEvent(
                    kind="user_wait_timeout",
                    stage_index=self.last_prompt_stage,
                    completed_stages=self.completed_stages,
                    uncertain=(user_waiting and obs is not None
                               and obs.uncertain_stage),
                ))
                return

            if not in_prompt_window:
                stage_spent += dt
                route_spent += dt
                if route_spent > budgets.route_deadline_s \
                        or stage_spent > budgets.stage_limit_s:
                    recheck = read_prompt_observation(
                        self.proc_root, root_pid=self.root_pid,
                        hop_count=len(self.plan.hops))
                    if recheck is not None and recheck.user_waiting:
                        continue
                    if stage_spent > budgets.stage_limit_s:
                        event = RouteTimeoutEvent(
                            kind="stage_timeout", stage_index=stage_index,
                            completed_stages=self.completed_stages)
                    else:
                        event = RouteTimeoutEvent(
                            kind="route_timeout", stage_index=stage_index,
                            completed_stages=self.completed_stages)
                    self._emit_timeout(event)
                    return

            if self._stop.wait(budgets.interval_s):
                return

    def _emit_timeout(self, event: RouteTimeoutEvent) -> None:
        if self._stop.is_set() or self._callback_sent:
            return
        self._callback_sent = True
        callback = self.on_timeout
        if callback is not None:
            try:
                callback(event)
            except Exception:
                pass
