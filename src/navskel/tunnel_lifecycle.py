"""Application-thread lifecycle state receives immutable controller results from workers."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import fcntl
import os
from pathlib import Path
import stat
from threading import Event
from typing import Callable, Iterator

from navskel.models import AuthMethod, MissingKeyError, TunnelProfile
from navskel.ssh_route import _runtime_base_dir
from navskel.ssh_tunnel import (
    OWNER_RECORD_FILENAME, WORK_DIR_PREFIX, TunnelConfigError, TunnelController,
    TunnelPhase, TunnelStartError, TunnelStatus, recover_stale_tunnel,
)
from navskel.storage import Storage

_PARALLEL = 4


def _open_runtime(directory: Path) -> int:
    directory.mkdir(mode=0o700, exist_ok=True)
    metadata = directory.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o077 or directory.resolve() != directory):
        raise OSError("unsafe tunnel runtime directory")
    fd = os.open(directory / "lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        metadata = os.fstat(fd)
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o077):
            raise OSError("unsafe tunnel runtime lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise
    return fd


@dataclass
class TunnelAttempt:
    server_id: str
    profile_id: str
    interactive: bool
    stdio_fd: int | None
    status: TunnelStatus | None = None
    profile: TunnelProfile | None = None
    problem: str | None = None
    missing_key: MissingKeyError | None = None
    starting: bool = True
    stopping: bool = False
    stop_completed: bool = False
    clean: bool = False
    restart: bool = False
    controller: TunnelController | None = None
    entered: Event = field(default_factory=Event)
    cancel: Event = field(default_factory=Event)


class TunnelLifecycle:
    def __init__(self, path: str | Path, dispatch: Callable, changed: Callable[[], None], *,
                 runtime_dir: str | Path | None = None,
                 controller_factory=TunnelController):
        self.path = path
        self.dispatch = dispatch
        self.changed = changed
        self.runtime_dir = Path(runtime_dir) if runtime_dir is not None else None
        self.controller_factory = controller_factory
        self.attempts: dict[str, TunnelAttempt] = {}
        self.initializing = False
        self.ready = False
        self.closing = False
        self.problem: str | None = None
        self._lock_fd: int | None = None
        self._starts = ThreadPoolExecutor(_PARALLEL, thread_name_prefix="tunnel-start")
        self._stops = ThreadPoolExecutor(_PARALLEL, thread_name_prefix="tunnel-stop")
        self._autostart: deque[tuple[str, str]] = deque()
        self._restart_requests: deque[tuple[str, str]] = deque()

    def initialize(self, *, autostart: bool = False) -> None:
        if self.initializing or self.ready or self.closing:
            return
        self.initializing = True
        self.problem = None

        def work():
            fd = self._lock_fd
            directory = self.runtime_dir
            problem = None
            profiles = ()
            try:
                if directory is None:
                    directory = Path(_runtime_base_dir()) / f"ssht-{os.geteuid()}"
                if fd is None:
                    fd = _open_runtime(directory)
                # Under the cross-instance lease, finish scanning before acting on any recovery record.
                with os.scandir(directory) as entries:
                    attempt_dirs = sorted(directory / entry.name for entry in entries
                                          if entry.name.startswith(WORK_DIR_PREFIX))
                for attempt_dir in attempt_dirs:
                    report = recover_stale_tunnel(
                        str(attempt_dir / OWNER_RECORD_FILENAME), runtime_dir=str(directory))
                    if not report.work_dir_removed:
                        problem = "recovery"
                if problem is None and autostart:
                    try:
                        with Storage.open(self.path) as storage:
                            profiles = storage.autostart_tunnel_ids()
                    except Exception:
                        problem = "autostart_read"
            except OSError:
                problem = "runtime" if fd is None else "recovery"
            except Exception:
                problem = "recovery"
            self.dispatch(self._initialized, directory, fd, problem, profiles)

        self._starts.submit(work)
        self.changed()

    def _initialized(self, directory: Path | None, fd: int | None, problem: str | None,
                     profiles: tuple[tuple[str, str], ...]) -> None:
        self.runtime_dir = directory
        self._lock_fd = fd
        self.initializing = False
        self.ready = problem in (None, "autostart_read")
        self.problem = problem
        if not self.closing and self.ready:
            self._autostart.extend(profiles)
            self._pump_autostart()
        self.changed()

    @property
    def has_start_slot(self) -> bool:
        return sum(attempt.starting for attempt in self.attempts.values()) < _PARALLEL

    def _pump_autostart(self) -> None:
        while self._autostart and self.has_start_slot and not self.closing:
            server_id, profile_id = self._autostart.popleft()
            if profile_id not in self.attempts:
                self.start(server_id, profile_id, interactive=False)

    def remove_queued_autostart(self, profile_id: str) -> None:
        self._autostart = deque(item for item in self._autostart if item[1] != profile_id)

    def start(self, server_id: str, profile_id: str, *, interactive: bool,
              stdio_fd: int | None = None) -> bool:
        previous = self.attempts.get(profile_id)
        if (self.closing or not self.ready or not self.has_start_slot
                or (previous and (not previous.clean or previous.starting
                                  or previous.stopping))):
            return False
        if interactive and stdio_fd is None:
            raise ValueError("interactive tunnel requires a private PTY slave")
        attempt = TunnelAttempt(server_id, profile_id, interactive,
                                os.dup(stdio_fd) if stdio_fd is not None else None)
        self.attempts[profile_id] = attempt
        self._starts.submit(self._start_worker, attempt)
        self.changed()
        return True

    def _start_worker(self, attempt: TunnelAttempt) -> None:
        problem = None
        missing_key = None
        profile = None
        try:
            if attempt.cancel.is_set():
                return
            with Storage.open(self.path) as storage:
                plan = storage.connection_plan(attempt.server_id)
            if plan is not None:
                profile = next((saved for saved in plan.tunnels
                                if saved.id == attempt.profile_id), None)
            if profile is None:
                problem = "profile_missing"
                return
            if not attempt.interactive:
                if not profile.autostart:
                    return
                if any(step.auth_method is AuthMethod.PASSWORD
                       for step in (*plan.hops, plan.target)):
                    problem = "autostart_input"
                    return
            if attempt.cancel.is_set():
                return

            def state_changed(status: TunnelStatus) -> None:
                if status.phase is TunnelPhase.STARTING:
                    attempt.entered.set()
                self.dispatch(self._apply_state, attempt, status)

            attempt.controller = self.controller_factory(
                plan, profile, runtime_dir=str(self.runtime_dir),
                noninteractive=not attempt.interactive, master_stdio_fd=attempt.stdio_fd,
                on_state_change=state_changed)
            self.dispatch(self._apply_profile, attempt, profile)
            attempt.controller.start()
        except MissingKeyError as exc:
            missing_key = exc
            problem = "missing_key"
        except TunnelStartError:
            pass
        except TunnelConfigError as exc:
            problem = "consent" if exc.code == "external_bind_consent" else "start"
        except Exception:
            problem = "start"
        finally:
            attempt.entered.set()
            controller = attempt.controller
            status = controller.status if controller else None
            clean = (controller is None or controller.last_cleanup_ok is True
                     or (controller.last_cleanup_ok is None
                         and status.phase is TunnelPhase.FAILED
                         and controller.work_dir is None))
            self.dispatch(self._start_finished, attempt, profile, status, clean, problem, missing_key)

    def _current(self, attempt: TunnelAttempt) -> bool:
        return self.attempts.get(attempt.profile_id) is attempt

    def _apply_profile(self, attempt: TunnelAttempt, profile: TunnelProfile) -> None:
        if self._current(attempt):
            attempt.profile = profile
            self.changed()

    def _apply_state(self, attempt: TunnelAttempt, status: TunnelStatus) -> None:
        if not self._current(attempt):
            return
        if attempt.status is not None and status.changed_at <= attempt.status.changed_at:
            return
        attempt.status = status
        if (status.phase is TunnelPhase.LOST and not attempt.stopping
                and attempt.controller.last_cleanup_ok is True):
            attempt.clean = True
            self._close_stdio(attempt)
        self.changed()

    def _start_finished(self, attempt: TunnelAttempt, profile: TunnelProfile | None,
                        status: TunnelStatus | None, clean: bool, problem: str | None,
                        missing_key: MissingKeyError | None = None) -> None:
        if not self._current(attempt):
            return
        attempt.starting = False
        attempt.profile = profile
        if not attempt.stop_completed:
            attempt.problem = problem
            attempt.missing_key = missing_key
        if not attempt.stopping and not attempt.stop_completed:
            attempt.clean = attempt.clean or clean
        if status is not None:
            self._apply_state(attempt, status)
        if attempt.clean:
            self._close_stdio(attempt)
        self._finish_restart(attempt)
        self._pump_autostart()
        self.changed()

    @staticmethod
    def _close_stdio(attempt: TunnelAttempt) -> None:
        if attempt.stdio_fd is not None:
            os.close(attempt.stdio_fd)
            attempt.stdio_fd = None

    def stop(self, profile_id: str, *, restart: bool = False) -> None:
        attempt = self.attempts.get(profile_id)
        if attempt is None:
            return
        if self.closing:
            restart = False
        attempt.restart = restart
        if attempt.stopping:
            return
        if attempt.clean and not attempt.starting:
            self._finish_restart(attempt)
            self.changed()
            return
        attempt.stopping = True
        attempt.stop_completed = False
        attempt.cancel.set()

        def work():
            attempt.entered.wait()
            status, clean = None, False
            try:
                controller = attempt.controller
                if controller is None:
                    clean = True
                else:
                    status = controller.stop()
                    clean = controller.last_cleanup_ok is True
            except Exception:
                pass
            self.dispatch(self._stop_finished, attempt, status, clean)

        self._stops.submit(work)
        self.changed()

    def _stop_finished(self, attempt: TunnelAttempt, status: TunnelStatus | None,
                       clean: bool) -> None:
        if not self._current(attempt):
            return
        attempt.stopping = False
        attempt.stop_completed = True
        attempt.clean = clean
        attempt.problem = None if clean else "cleanup"
        if status is not None:
            self._apply_state(attempt, status)
        if clean:
            self._close_stdio(attempt)
        else:
            attempt.restart = False
        self._finish_restart(attempt)
        self.changed()

    def _finish_restart(self, attempt: TunnelAttempt) -> None:
        if attempt.restart and attempt.clean and not attempt.starting and not attempt.stopping:
            attempt.restart = False
            if not self.closing:
                self._restart_requests.append((attempt.server_id, attempt.profile_id))

    def take_restarts(self) -> Iterator[tuple[str, str]]:
        while self.has_start_slot and self._restart_requests and not self.closing:
            yield self._restart_requests.popleft()

    def begin_shutdown(self) -> None:
        self.closing = True
        self._autostart.clear()
        self._restart_requests.clear()
        for profile_id in tuple(self.attempts):
            self.stop(profile_id)

    @property
    def shutdown_complete(self) -> bool:
        return not self.initializing and all(
            attempt.clean and not attempt.starting and not attempt.stopping
            for attempt in self.attempts.values())

    def release(self) -> None:
        if not self.closing or not self.shutdown_complete:
            raise RuntimeError("tunnel shutdown is incomplete")
        self._starts.shutdown(wait=False)
        self._stops.shutdown(wait=False)
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None
