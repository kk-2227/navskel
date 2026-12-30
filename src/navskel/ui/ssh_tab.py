import inspect
import logging
import time
import os
import re
import signal
import threading
import weakref
from uuid import uuid4

from navskel.i18n import _, restore_startup_locale
from navskel.models import AuthMethod, ConnectionPlan
from navskel.sftp import (
    SftpAuthAction,
    SftpAuthDecision,
    SftpAuthRequest,
    SftpErrorCode,
    SftpHostKeyDecision,
    SftpState,
    TransferKind,
    TransferState,
)
from navskel.sftp_service import SftpService
from navskel.ssh_askpass import AskpassBroker
from navskel.ssh_argv import build_ssh_argv
from navskel.ssh_route import (
    ManagedRouteConfig,
    RouteWatchdog,
    build_route_environment,
    check_route_auth_availability,
    format_preflight_issue_status,
    format_route_exit_status,
    format_route_timeout_status,
)
from navskel.ui import log_failure
from navskel.ui.sftp_tab_state import SftpTabState, SftpTabStatus
from navskel.ui.ssh_auth_hints import check_auth_availability

_LOG = logging.getLogger(__name__)
STATE_STARTING = "starting"
STATE_RUNNING = "running"
STATE_CLOSING = "closing"
STATE_EXITED = "exited"

STATUS_STARTING = _("Starting SSH…")
STATUS_RUNNING = _("SSH process started")
STATUS_CONNECTING = _("Connecting…")
STATUS_CLOSING = _("Stopping SSH…")
STATUS_SFTP_CLOSING = _("Closing SFTP…")
STATUS_SFTP_CLOSE_TIMEOUT = _("SFTP did not stop within 5 seconds")
STATUS_EXITED = _("SSH process exited")
ROUTINE_STATUSES = frozenset((
    STATUS_STARTING, STATUS_RUNNING, STATUS_CLOSING, STATUS_SFTP_CLOSING))
STATUS_SPAWN_FAILED = _("Could not start SSH")
STATUS_OPEN_FAILED = _("Could not open server")
STATUS_CONNECT_CANCELLED = _("Connection cancelled")
STATUS_ROUTE_CANCELLED = _("Route connection cancelled")
STATUS_ROUTE_INVALID = _(
    "Route configuration is invalid; direct connection was not started")
RECONNECT_SEPARATOR = _("\r\n—— New SSH attempt ——\r\n")

KILL_GRACE_MS = 300
AUTH_REJECT_WINDOW_S = 10.0
TERMINAL_SCROLLBACK_LINES = 10_000
SFTP_WINDOW_CLOSE_TIMEOUT_MS = 5000

_AUTH_LABELS = {
    AuthMethod.KEY_FILE: _("key"),
    AuthMethod.PASSWORD: _("password"),
    AuthMethod.SSH_AGENT: _("agent"),
}


def format_connection_label(snapshot) -> str:
    endpoint = f"{snapshot.username}@{snapshot.host}:{snapshot.port}"
    return _("%(endpoint)s · %(auth)s") % {
        "endpoint": endpoint,
        "auth": _AUTH_LABELS[snapshot.auth_method],
    }


def _parse_tab_color(value) -> tuple[float, float, float] | None:
    if not isinstance(value, str) \
            or re.fullmatch(r"#[0-9A-Fa-f]{6}", value) is None:
        return None
    return tuple(int(value[index:index + 2], 16) / 255.0
                 for index in (1, 3, 5))


def build_spawn_environment(snapshot, environ=None) -> list[str]:
    source = os.environ if environ is None else environ
    env = dict(source)
    if environ is None:
        restore_startup_locale(env)
    env["TERM"] = "xterm-256color"
    env["SSH_ASKPASS_REQUIRE"] = "never"
    if snapshot.auth_method is AuthMethod.SSH_AGENT:
        if "SSH_AUTH_SOCK" in source:
            env["SSH_AUTH_SOCK"] = source["SSH_AUTH_SOCK"]
        else:
            env.pop("SSH_AUTH_SOCK", None)
    else:
        env["SSH_AUTH_SOCK"] = ""
    return [f"{name}={value}" for name, value in env.items()]


def format_child_exit_status(status) -> str:
    try:
        code = os.waitstatus_to_exitcode(status)
    except (TypeError, ValueError):
        return STATUS_EXITED
    if code < 0:
        return STATUS_EXITED
    if code == 255:
        return _("Connection failed or was lost (code 255); see terminal output")
    return _("SSH process exited (code %(code)s)") % {"code": code}


def _confirm_active_process(parent, callback, message=None):
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio, Gtk

    dialog = Gtk.AlertDialog(
        message=message or _("Close the tab and terminate the SSH process?"))
    dialog.set_buttons([_("Close"), _("Cancel")])
    dialog.set_cancel_button(1)
    dialog.set_default_button(1)

    def done(source, result):
        try:
            accepted = source.choose_finish(result) == 0
        except Exception as exc:
            dismissed = False
            matches = getattr(exc, "matches", None)
            if callable(matches):
                dismissed = any(matches(quark, int(code)) for quark, code in (
                    (Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED),
                    (Gtk.DialogError.quark(), Gtk.DialogError.CANCELLED),
                ))
            if not dismissed:
                log_failure("подтверждение закрытия SSH", exc)
            accepted = False
        callback(accepted)

    cancellable = Gio.Cancellable()
    dialog.choose(parent, cancellable, done)
    return cancellable


def _confirm_active_transfer(parent, callback, *, window=False, message=None):
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio, Gtk

    if message is None:
        message = (_("Close the application and cancel its file transfers?")
                   if window else _("Close the tab and cancel its file transfers?"))
    dialog = Gtk.AlertDialog(message=message)
    dialog.set_buttons([_("Continue working"), _("Cancel transfers and close")])
    dialog.set_cancel_button(0)
    dialog.set_default_button(0)

    def done(source, result):
        try:
            accepted = source.choose_finish(result) == 1
        except Exception as exc:
            dismissed = False
            matches = getattr(exc, "matches", None)
            if callable(matches):
                try:
                    dismissed = matches(Gio.io_error_quark(),
                                        Gio.IOErrorEnum.CANCELLED)
                except Exception:
                    dismissed = False
            if not dismissed:
                log_failure("подтверждение закрытия передачи SFTP", exc)
            accepted = False
        callback(accepted)

    cancellable = Gio.Cancellable()
    dialog.choose(parent, cancellable, done)
    return cancellable


def _confirm_all_processes(parent, callback) -> None:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    dialog = Gtk.AlertDialog(
        message=_("Terminate all SSH processes and close the window?"))
    dialog.set_buttons([_("Close"), _("Cancel")])
    dialog.set_cancel_button(1)
    dialog.set_default_button(1)

    def done(source, result):
        try:
            accepted = source.choose_finish(result) == 0
        except Exception as exc:
            dismissed = False
            matches = getattr(exc, "matches", None)
            if callable(matches):
                dismissed = any(matches(quark, int(code)) for quark, code in (
                    (Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED),
                    (Gtk.DialogError.quark(), Gtk.DialogError.CANCELLED),
                ))
            if not dismissed:
                log_failure("подтверждение закрытия окна", exc)
            accepted = False
        callback(accepted)

    dialog.choose(parent, None, done)


_KEY_C_SYMS = (0x63, 0x43, 0x441, 0x6D3)
_KEY_V_SYMS = (0x76, 0x56, 0x44C, 0x6CD)


def _latin_letter_keycodes(display, keyvals) -> set[int]:
    result = set()
    for keycode in range(8, 256):
        try:
            matched, _keys, values = display.map_keycode(keycode)
        except Exception:
            continue
        if not matched:
            continue
        for value in values:
            if value in keyvals:
                result.add(keycode)
                break
    return result


def _install_clipboard_shortcuts(terminal, paste_handler=None) -> None:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Vte", "3.91")
    from gi.repository import Gdk, Gtk, Vte

    terminal_ref = weakref.ref(terminal)
    cached_keycodes = None

    def letter_keycodes():
        # Keep only a weak reference or the keyboard controller would retain the terminal.
        nonlocal cached_keycodes
        if cached_keycodes is None:
            target = terminal_ref()
            if target is None:
                return None
            display = target.get_display()
            cached_keycodes = {
                "c": _latin_letter_keycodes(display, _KEY_C_SYMS),
                "v": _latin_letter_keycodes(display, _KEY_V_SYMS),
            }
        return cached_keycodes

    def key_pressed(_controller, keyval, keycode, state):
        codes = letter_keycodes()
        if codes is None:
            return True
        modifiers = state & (
            Gdk.ModifierType.SHIFT_MASK
            | Gdk.ModifierType.CONTROL_MASK
            | Gdk.ModifierType.ALT_MASK
            | Gdk.ModifierType.SUPER_MASK
            | Gdk.ModifierType.HYPER_MASK
            | Gdk.ModifierType.META_MASK
        )
        codes = letter_keycodes()
        code = keycode if isinstance(keycode, int) else 0
        # Use the keyval fallback only when the keymap has no Latin binding.
        c_key = code in codes["c"] \
            or (not codes["c"] and keyval in (Gdk.KEY_c, Gdk.KEY_C))
        v_key = code in codes["v"] \
            or (not codes["v"] and keyval in (Gdk.KEY_v, Gdk.KEY_V))
        copy = (
            c_key
            and modifiers == (Gdk.ModifierType.CONTROL_MASK
                              | Gdk.ModifierType.SHIFT_MASK)
        ) or (
            keyval == Gdk.KEY_Insert
            and modifiers == Gdk.ModifierType.CONTROL_MASK
        )
        paste = (
            v_key
            and modifiers == (Gdk.ModifierType.CONTROL_MASK
                              | Gdk.ModifierType.SHIFT_MASK)
        ) or (
            keyval == Gdk.KEY_Insert
            and modifiers == Gdk.ModifierType.SHIFT_MASK
        )
        if not copy and not paste:
            return False
        target = terminal_ref()
        if target is None:
            return True
        if copy:
            if target.get_has_selection():
                target.copy_clipboard_format(Vte.Format.TEXT)
        else:
            if paste_handler is None:
                target.paste_clipboard()
            else:
                paste_handler()
        return True

    controller = Gtk.EventControllerKey()
    controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    controller.connect("key-pressed", key_pressed)
    terminal.add_controller(controller)
    return controller


class SshTab:
    def __init__(self, notebook, snapshot, on_status, on_closed,
                 argv_factory=build_ssh_argv,
                 env_factory=build_spawn_environment,
                 confirm_close=_confirm_active_process,
                 confirm_transfer_close=None,
                 sftp_factory=SftpService,
                 route_plan=None,
                 route_budgets=None,
                 known_hosts_file=None):
        if route_plan is not None:
            if not isinstance(route_plan, ConnectionPlan):
                raise ValueError("route_plan должен быть ConnectionPlan")
            if route_plan.target != snapshot:
                raise ValueError("route_plan.target не совпадает со snapshot")
        self.notebook = notebook
        self.snapshot = snapshot
        self.route_plan = route_plan if route_plan is not None \
            else ConnectionPlan(target=snapshot)
        self.route_budgets = route_budgets
        self._route_files = {}
        self._route_watchdogs = {}
        self._route_stop_status = None
        self._route_cancel_only = False
        self._route_connecting = False
        self._route_budgets = route_budgets
        self._known_hosts_file = known_hosts_file
        self.profile_kind = "persistent"
        self.session_id = uuid4().hex
        self.terminal = None
        self.page = None
        self.pane = None
        self.group = None
        self.split_from = None
        self.split_handler = None
        self.pane_shortcuts = None
        self._pane_header = None
        self._pane_status = STATUS_STARTING
        self.clipboard_controller = None
        self.terminal_usability = None
        self.terminal_zoom = None
        self.terminal_search = None
        self.reconnect_button = None
        self.cancel_button = None
        self.color_marker = None
        self.pid = None
        self._pidfd = None
        self._child_starttime = None
        self.state = STATE_STARTING
        self.exit_status = None
        self._attempt_id = 0
        self._kill_timer = None
        self._auth_preflight_thread = None
        self._page_removed = False
        self._window_closing = False
        self._close_confirmation_open = False
        self._close_confirmation = None
        self._close_confirmation_token = None
        self._tab_stopping = False
        self._switch_page_handler = None
        self._on_status = on_status
        self._on_closed = on_closed
        self._argv_factory = argv_factory
        self._env_factory = env_factory
        self._confirm_close = confirm_close
        self._confirm_transfer_close = confirm_transfer_close \
            or _confirm_active_transfer
        self.sftp_result = None
        self._host_key_dialog = None
        self._auth_dialog = None
        self._sftp_tried = {}
        self._askpass = None
        self._askpass_waiter = None
        self._askpass_request = None
        self._askpass_tried = {}
        self._askpass_answered = None
        parameters = inspect.signature(sftp_factory).parameters.values()
        accepts_listing = any(
            parameter.name == "on_listing_result"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters)
        accepts_operation = any(
            parameter.name == "on_operation_result"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters)
        accepts_transfer_progress = any(
            parameter.name == "on_transfer_progress"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters)
        accepts_transfer_result = any(
            parameter.name == "on_transfer_result"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters)
        sftp_kwargs = {}
        if any(parameter.name == "owner_id"
               or parameter.kind is inspect.Parameter.VAR_KEYWORD
               for parameter in parameters):
            sftp_kwargs["owner_id"] = self.session_id
        if any(parameter.name == "route_plan"
               or parameter.kind is inspect.Parameter.VAR_KEYWORD
               for parameter in parameters):
            sftp_kwargs["route_plan"] = self.route_plan
        if accepts_listing:
            sftp_kwargs["on_listing_result"] = self._on_listing_result
        if accepts_operation:
            sftp_kwargs["on_operation_result"] = self._on_operation_result
        if accepts_transfer_progress:
            sftp_kwargs["on_transfer_progress"] = self._on_transfer_progress
        if accepts_transfer_result:
            sftp_kwargs["on_transfer_result"] = self._on_transfer_result
        if sftp_factory is SftpService and getattr(notebook, "main_layout", None) is not None:
            from navskel.storage import default_database_path

            sftp_kwargs["registry_path"] = default_database_path()
        self.sftp = sftp_factory(
            snapshot, self._on_sftp_result, self._dispatch_sftp_result,
            self._on_host_key_request, self._on_auth_request, **sftp_kwargs)
        self.sftp_tab_state = SftpTabState(self.session_id, self.sftp.session_id)

    def _dispatch_sftp_result(self, callback) -> None:
        from gi.repository import GLib

        GLib.idle_add(callback)

    def _on_host_key_request(self, request) -> bool:
        if self._page_removed or self._window_closing \
                or request.session_id != self.sftp.session_id \
                or request.generation_id != self.sftp.generation_id:
            return False
        from navskel.ui.sftp_host_key_dialog import show_host_key_dialog

        self._dismiss_host_key_dialog()

        def decided(action) -> None:
            _LOG.info("Host key UI decision: action=%s", action.value)
            self._host_key_dialog = None
            decision = SftpHostKeyDecision(
                session_id=request.session_id,
                generation_id=request.generation_id,
                request_id=request.request_id,
                fingerprint=request.fingerprint,
                action=action,
            )
            try:
                self.sftp.respond_to_host_key(decision)
            except Exception as exc:
                log_failure("ответ на запрос доверия SFTP", exc)

        self._host_key_dialog = show_host_key_dialog(
            self.notebook.get_root(), request, decided)
        return False

    def _dismiss_host_key_dialog(self) -> None:
        dialog = self._host_key_dialog
        if dialog is not None:
            dialog.cancel()

    def _on_auth_request(self, request) -> bool:
        if self._page_removed or self._window_closing \
                or request.session_id != self.sftp.session_id \
                or request.generation_id != self.sftp.generation_id:
            return False
        self._dismiss_auth_dialog()
        shared = self.route_plan.is_direct and self.group is not None
        if not request.retry:
            self._sftp_tried.clear()

        def decided(action, secret) -> None:
            _LOG.info("SFTP auth UI decision: action=%s", action.value)
            self._auth_dialog = None
            decision = SftpAuthDecision(
                session_id=request.session_id,
                generation_id=request.generation_id,
                request_id=request.request_id,
                action=action,
                secret=secret,
            )
            secret = None
            try:
                self.sftp.respond_to_auth(decision)
            except Exception as exc:
                log_failure("ответ на запрос аутентификации SFTP", exc)
            finally:
                decision = None

        if shared:
            def answered(secret) -> None:
                self._sftp_tried[request.kind] = secret
                decided(SftpAuthAction.CANCEL if secret is None
                        else SftpAuthAction.SUBMIT, secret)

            self._auth_dialog = self.group.secrets.request(
                request, self._sftp_tried.get(request.kind), answered)
            return False
        from navskel.ui.sftp_auth_dialog import show_sftp_auth_dialog

        self._auth_dialog = show_sftp_auth_dialog(
            self.notebook.get_root(), request, decided)
        return False

    def _on_askpass_request(self, broker, request) -> None:
        if broker is not self._askpass or self._page_removed or self._window_closing \
                or self.state not in (STATE_STARTING, STATE_RUNNING):
            request.respond(None)
            return
        kind = request.kind
        rejected = self._askpass_tried.get(kind)

        def answered(secret) -> None:
            if self._askpass_request is not request:
                return
            self._askpass_waiter = self._askpass_request = None
            self._update_pane_state()
            if secret is not None:
                self._askpass_tried[kind] = secret
                self._askpass_answered = time.monotonic()
            request.respond(secret)
            if secret is None:
                self._cancel_authentication()

        self._askpass_request = request
        self._update_pane_state()
        try:
            self._askpass_waiter = self.group.secrets.request(
                SftpAuthRequest(
                    session_id=self.session_id, generation_id=self._attempt_id,
                    request_id=uuid4().hex, kind=kind, host=self.snapshot.host,
                    port=self.snapshot.port, username=self.snapshot.username,
                    attempt=1 if rejected is None else 2, max_attempts=3,
                    retry=rejected is not None),
                rejected, answered)
        except Exception as exc:
            log_failure("запрос пароля SSH", exc)
            self._drop_askpass_request()
            self._cancel_authentication()

    def _cancel_authentication(self) -> None:
        if self.state not in (STATE_STARTING, STATE_RUNNING):
            return
        self._route_stop_status = STATUS_CONNECT_CANCELLED
        self._route_cancel_only = True
        self.state = STATE_CLOSING
        self._update_reconnect_button()
        if self.pid is not None:
            self._terminate_child(self.pid, self._attempt_id)

    def _open_askpass(self, managed, envv) -> list[str]:
        tab_ref = weakref.ref(self)

        def on_request(request) -> None:
            from gi.repository import GLib

            GLib.idle_add(_dispatch_askpass, tab_ref, broker, request)

        try:
            broker = AskpassBroker(managed.work_dir, on_request)
        except Exception as exc:
            # OpenSSH still asks in the terminal without the helper.
            log_failure("подготовка запроса пароля SSH", exc)
            return envv
        self._askpass = broker
        self._askpass_tried.clear()
        self._askpass_answered = None
        return broker.environment(envv)

    def _drop_askpass_request(self) -> None:
        waiter, self._askpass_waiter = self._askpass_waiter, None
        request, self._askpass_request = self._askpass_request, None
        self._update_pane_state()
        if waiter is not None:
            waiter.cancel()
        if request is not None:
            request.respond(None)

    def _close_askpass(self) -> None:
        self._drop_askpass_request()
        broker, self._askpass = self._askpass, None
        if broker is not None:
            broker.close()
        self._askpass_tried.clear()

    def _forget_rejected_secrets(self, code) -> None:
        # OpenSSH reports rejection and connection loss alike, so only an early exit counts.
        if code == 255 and self._askpass_answered is not None \
                and time.monotonic() - self._askpass_answered < AUTH_REJECT_WINDOW_S:
            for kind, secret in self._askpass_tried.items():
                self.group.secrets.forget(kind, secret)

    def _dismiss_auth_dialog(self) -> None:
        dialog, self._auth_dialog = self._auth_dialog, None
        if dialog is not None:
            dialog.cancel()

    def _on_sftp_result(self, result) -> bool:
        if self._page_removed \
                or result.session_id != self.sftp.session_id \
                or result.generation_id != self.sftp.generation_id:
            return False
        self._dismiss_host_key_dialog()
        self._dismiss_auth_dialog()
        if result.error is not None and result.error.code is SftpErrorCode.AUTH_FAILED:
            for kind, secret in self._sftp_tried.items():
                self.group.secrets.forget(kind, secret)
        self._sftp_tried.clear()
        self.sftp_result = result
        panel = self._sftp_panel()
        if panel is not None:
            panel.accept_service_result(self.sftp, result, self.sftp_tab_state)
        else:
            self.sftp_tab_state.apply_service_result(result)
        self._update_transfer_strip()
        return False

    def _sftp_panel(self):
        if self._page_removed or self._window_closing or self.page is None:
            return None
        return getattr(self.notebook, "sftp_panel", None)

    def _selected_sftp_panel(self):
        if self._sftp_panel() is None \
                or self.group.active is not self or not self.group.is_current():
            return None
        return self.notebook.sftp_panel

    def _on_listing_result(self, result) -> bool:
        panel = self._sftp_panel()
        if panel is not None:
            panel.accept_listing(self.sftp, result, self.sftp_tab_state)
        return False

    def _on_operation_result(self, result) -> bool:
        if self._page_removed or self._window_closing \
                or result.session_id != self.sftp.session_id \
                or result.generation_id != self.sftp.generation_id \
                or result.owner_id != self.session_id:
            return False
        panel = self._sftp_panel()
        if panel is not None:
            panel.accept_operation(self.sftp, result, self.sftp_tab_state)
        return False

    def _on_transfer_progress(self, progress) -> bool:
        if self._page_removed or self._window_closing \
                or progress.session_id != self.sftp.session_id \
                or progress.generation_id != self.sftp.generation_id \
                or progress.owner_id != self.session_id:
            return False
        panel = self._sftp_panel()
        if panel is not None:
            panel.accept_transfer_progress(
                self.sftp, progress, self.sftp_tab_state)
        else:
            self.sftp_tab_state.accept_transfer_progress(progress)
        self._update_transfer_strip()
        return False

    def _on_transfer_result(self, result) -> bool:
        if self._page_removed or self._window_closing \
                or result.session_id != self.sftp.session_id \
                or result.owner_id != self.session_id:
            return False
        # A stale generation can deliver a result only for a transfer still owned by this session.
        if result.generation_id != self.sftp.generation_id \
                and not self.sftp_tab_state.journal_holds(
                        result.session_id, result.transfer_id):
            return False
        panel = self._sftp_panel()
        if panel is not None:
            accepted = panel.accept_transfer(self.sftp, result, self.sftp_tab_state)
        else:
            accepted = self.sftp_tab_state.accept_transfer(result)
        if accepted:
            self._notify_hidden_transfer(panel, result.state)
        self._update_transfer_strip()
        return False

    def _notify_hidden_transfer(self, panel, state) -> None:
        layout = getattr(self.notebook, "main_layout", None)
        if layout is None or panel is None or layout.is_sftp_visible() \
                or state not in (TransferState.SUCCEEDED, TransferState.FAILED,
                                 TransferState.CANCEL_FAILED):
            return
        layout.record_hidden_transfer(state is TransferState.SUCCEEDED)

    def _update_transfer_strip(self) -> None:
        if self._selected_sftp_panel() is None:
            return
        layout = getattr(self.notebook, "main_layout", None)
        if layout is not None:
            layout.update_transfer(
                self.sftp_tab_state, server_name=self.snapshot.name)
            layout.update_transfer_queue(self.sftp_tab_state)
            layout.update_transfer_indicator(self.sftp_tab_state)

    def _explain_cancel_rejection(self, transfer_id) -> None:
        finishing = getattr(self.sftp, "is_transfer_finishing", None)
        if not callable(finishing) or self._page_removed \
                or self._window_closing:
            return
        try:
            publishing = bool(finishing(transfer_id))
        except Exception as exc:
            log_failure("проверка публикации передачи SFTP", exc)
            return
        if publishing:
            self._publish_status(_("Cannot cancel: the transfer is finishing"))

    def cancel_current_transfer(self) -> bool:
        request = self.sftp_tab_state.transfer
        progress = self.sftp_tab_state.transfer_progress
        if self._page_removed or self._window_closing or request is None \
                or (progress is not None
                    and progress.state is TransferState.CANCELLING):
            return False
        try:
            accepted = self.sftp.cancel_transfer(request.transfer_id)
        except Exception as exc:
            log_failure("отмена передачи SFTP", exc)
            return False
        if not accepted:
            self._explain_cancel_rejection(request.transfer_id)
            return False
        if not self.sftp_tab_state.begin_cancel_transfer(
                request.transfer_id):
            return False
        self._update_transfer_strip()
        return True

    def cancel_journal_transfer(self, transfer_id) -> bool:
        if self._page_removed or self._window_closing \
                or not isinstance(transfer_id, str) or not transfer_id:
            return False
        request = self.sftp_tab_state.transfer
        if request is not None and request.transfer_id == transfer_id \
                and request.kind is not TransferKind.FILE:
            return self.cancel_current_transfer()
        try:
            accepted = bool(self.sftp.cancel_transfer(transfer_id))
        except Exception as exc:
            log_failure("отмена передачи SFTP", exc)
            return False
        if not accepted:
            self._explain_cancel_rejection(transfer_id)
        return accepted

    def _on_sftp_panel_shown(self) -> None:
        if self._selected_sftp_panel() is not None:
            self._ensure_sftp_connected()

    def _ensure_sftp_connected(self) -> None:
        if self._page_removed or self._window_closing or self._tab_stopping \
                or self.sftp_tab_state.attempted \
                or self.sftp_tab_state.status is not SftpTabStatus.DISCONNECTED \
                or self.sftp.state is not SftpState.DISCONNECTED:
            return
        panel = self._selected_sftp_panel()
        if panel is not None:
            panel.begin_connection(self.sftp, self.sftp_tab_state)
        else:
            self.sftp_tab_state.begin_connection(self.sftp.generation_id + 1)
        self.sftp.connect(None)

    def _on_sftp_connect_clicked(self) -> None:
        self._connect_sftp_explicit()

    def _connect_sftp_explicit(self) -> None:
        if self._page_removed or self._window_closing or self._tab_stopping \
                or self.sftp_tab_state.closed \
                or self.sftp.state in (
                    SftpState.CONNECTING, SftpState.CONNECTED,
                    SftpState.CLOSING, SftpState.CLOSED):
            return
        retry = self.sftp_tab_state.attempted or self.sftp_result is not None \
            or self.sftp.state is SftpState.FAILED
        panel = self._selected_sftp_panel()
        if panel is not None:
            panel.begin_connection(self.sftp, self.sftp_tab_state)
        else:
            self.sftp_tab_state.begin_connection(self.sftp.generation_id + 1)
        if retry:
            self.sftp.reconnect(None)
        else:
            self.sftp.connect(None)

    def has_active_sftp(self) -> bool:
        return self.sftp.has_active_worker or self.sftp.state in (
            SftpState.CONNECTING, SftpState.CONNECTED, SftpState.CLOSING)

    def _close_sftp(self) -> None:
        self._dismiss_host_key_dialog()
        self._dismiss_auth_dialog()
        self.sftp_tab_state.begin_close()
        panel = getattr(self.notebook, "sftp_panel", None)
        if panel is not None:
            panel.close_operation_dialogs(self.session_id)
        try:
            self.sftp.close()
        except Exception as exc:
            log_failure("закрытие SFTP-вкладки", exc)
        if panel is not None and not self.sftp_tab_state.closed:
            panel.update_service_state(self.sftp, self.sftp_tab_state)

    def _publish_status(self, text) -> None:
        if self._pane_header is not None:
            self._pane_status = text
            self._update_pane_state()
        try:
            self._on_status(text)
        except Exception:
            log_failure("статус SSH-вкладки")

    def _pane_state(self) -> str:
        if self.state == STATE_EXITED:
            return "stopped"
        if self.state == STATE_RUNNING and not self._route_connecting \
                and self._askpass_request is None:
            return "running"
        return "busy"

    def _update_pane_state(self) -> None:
        if self._pane_header is not None:
            state = self._pane_state()
            text = self._pane_status
            if state == "busy" and text == STATUS_RUNNING:
                text = STATUS_CONNECTING
            self._pane_header.show_state(state, text)

    def _update_reconnect_button(self) -> None:
        self._update_pane_state()
        if self.reconnect_button is not None:
            available = (self.state == STATE_EXITED
                         and not self._page_removed
                         and not self._tab_stopping
                         and not self._window_closing)
            self.reconnect_button.set_visible(available)
            self.reconnect_button.set_sensitive(available)
        if self.cancel_button is not None:
            cancel_available = (self.route_plan.is_direct is False
                                and self._route_connecting
                                and self.state in (STATE_STARTING, STATE_RUNNING)
                                and not self._page_removed
                                and not self._tab_stopping
                                and not self._window_closing)
            self.cancel_button.set_visible(cancel_available)
            self.cancel_button.set_sensitive(cancel_available)

    def _build_color_marker(self):
        from gi.repository import Gtk

        color = _parse_tab_color(self.snapshot.color)
        if color is None:
            return None
        marker = Gtk.DrawingArea()
        marker.set_name(f"ssh-color-{self.session_id}")
        marker.set_size_request(10, 10)
        marker.set_valign(Gtk.Align.CENTER)

        def draw(_area, context, width, height):
            context.set_source_rgb(*color)
            context.rectangle(0, 0, width, height)
            context.fill()

        marker.set_draw_func(draw)
        return marker

    def _build_page(self) -> None:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Vte", "3.91")
        from gi.repository import Gtk, Vte

        self.terminal = Vte.Terminal(hexpand=True, vexpand=True)
        self.terminal.set_name(f"ssh-terminal-{self.session_id}")
        self.terminal.set_scrollback_lines(TERMINAL_SCROLLBACK_LINES)
        self.terminal.connect("child-exited", self._on_child_exited)
        from navskel.ui.terminal_usability import (
            TerminalUsabilityController)
        self.terminal_usability = TerminalUsabilityController(
            self.terminal, self)
        from navskel.ui.terminal_zoom import TerminalZoomController
        self.terminal_zoom = TerminalZoomController(self.terminal)
        from navskel.ui.terminal_search import TerminalSearch
        self.terminal_search = TerminalSearch(self.terminal)
        self.clipboard_controller = _install_clipboard_shortcuts(
            self.terminal, self.terminal_usability.paste)
        from navskel.ui.terminal_panes import (
            PaneGroup, PaneHeader, build_pane, install_pane_shortcuts)
        self.pane_shortcuts = install_pane_shortcuts(self.terminal, self)

        self.reconnect_button = Gtk.Button(label=_("Reconnect"))
        self.reconnect_button.set_name(f"ssh-reconnect-{self.session_id}")
        self.reconnect_button.connect(
            "clicked", lambda _button: self.reconnect())
        self.cancel_button = Gtk.Button(label=_("Cancel"))
        self.cancel_button.set_name(f"ssh-cancel-{self.session_id}")
        self.cancel_button.connect(
            "clicked", lambda _button: self.cancel_connect())
        self._pane_header = PaneHeader(self)
        self.pane = build_pane(self, self._pane_header)
        self._update_reconnect_button()

        if self.split_from is not None:
            source, vertical = self.split_from
            self.split_from = None
            self.group = source.group
            self.page = self.group.page
            self.group.insert(self, source, vertical)
        else:
            self.color_marker = self._build_color_marker()
            self.group = PaneGroup(self.notebook)
            self.group.build(self, self.color_marker)
            self.page = self.group.page
        self._switch_page_handler = self.notebook.connect(
            "switch-page", self._on_notebook_switch_page)
        panel = self._selected_sftp_panel()
        if panel is not None:
            self.notebook.sftp_panel_owner = self
            panel.bind_service(
                self.sftp, self.sftp_tab_state, self._on_sftp_connect_clicked,
                self._update_transfer_strip)
            self._update_transfer_strip()

    def place_actions(self, tab_actions) -> None:
        target = tab_actions if tab_actions is not None \
            else self._pane_header.actions
        for button in (self.reconnect_button, self.cancel_button):
            parent = button.get_parent()
            if parent is target:
                continue
            if parent is not None:
                parent.remove(button)
            target.append(button)

    def update_pane_header(self, *, split, active, maximized) -> None:
        self._pane_header.update(split, active, maximized)

    def request_split(self, vertical) -> None:
        if self.split_handler is None or self.group is None or self._page_removed \
                or self._window_closing or self._tab_stopping:
            return
        if not self.group.can_split(self, vertical):
            self._on_status(_("Not enough space to split the terminal"))
            return
        self.split_handler(self, vertical)

    def is_process_running(self) -> bool:
        return self.state == STATE_RUNNING

    def confirm_process_close(self, callback, message):
        parent = self.notebook.get_root()
        if self._confirm_close is _confirm_active_process:
            return _confirm_active_process(parent, callback, message)
        return self._confirm_close(parent, callback)

    def _on_notebook_switch_page(self, _notebook, page, _page_num) -> None:
        if page is not self.page or self.group.active is not self \
                or self._page_removed \
                or self._window_closing:
            return
        from gi.repository import GLib

        GLib.idle_add(self._bind_selected_sftp_panel)
        root = self.notebook.get_root()
        if root is None or not root.is_active():
            return
        previous_focus = root.get_focus()
        from gi.repository import Vte

        if not isinstance(previous_focus, Vte.Terminal):
            return
        name = previous_focus.get_name() or ""
        if not name.startswith("ssh-terminal-"):
            return
        GLib.idle_add(self._restore_terminal_focus, previous_focus)

    def _bind_selected_sftp_panel(self) -> bool:
        panel = self._selected_sftp_panel()
        if panel is not None:
            self.notebook.sftp_panel_owner = self
            panel.bind_service(
                self.sftp, self.sftp_tab_state, self._on_sftp_connect_clicked,
                self._update_transfer_strip)
            self._update_transfer_strip()
        return False

    def _restore_terminal_focus(self, previous_focus) -> bool:
        if self._page_removed or self._window_closing or self.terminal is None \
                or self.group.active is not self:
            return False
        root = self.notebook.get_root()
        if root is None or not root.is_active() \
                or self.notebook.get_current_page() != \
                self.notebook.page_num(self.page):
            return False
        current_focus = root.get_focus()
        if current_focus not in (previous_focus, self.notebook, self.terminal,
                                 None):
            return False
        self.terminal.grab_focus()
        return False

    def start(self) -> None:
        if self.state != STATE_STARTING or self._attempt_id != 0 \
                or self._page_removed or self._window_closing:
            return
        if self.page is None:
            self._build_page()
        self._launch_attempt()

    def reconnect(self) -> None:
        if self.state != STATE_EXITED or self._page_removed \
                or self._window_closing or self._tab_stopping:
            return
        if self.terminal_usability is not None:
            self.terminal_usability.cancel()
        self.state = STATE_STARTING
        self.exit_status = None
        self._update_reconnect_button()
        try:
            self.terminal.feed(RECONNECT_SEPARATOR.encode("utf-8"))
        except Exception as exc:
            log_failure("разделитель повторного запуска SSH", exc)
        self._launch_attempt()

    def _launch_attempt(self) -> None:
        if self.state != STATE_STARTING or self._page_removed \
                or self._window_closing:
            return
        self._route_stop_status = None
        self._route_cancel_only = False
        self._route_connecting = not self.route_plan.is_direct \
            and self._argv_factory is build_ssh_argv
        self._attempt_id += 1
        self._launch_time = time.monotonic()
        _LOG.debug("SSH %s requested attempt=%d route=%s hops=%d auth=%s",
                   "connect" if self._attempt_id == 1 else "reconnect", self._attempt_id,
                   "direct" if self.route_plan.is_direct else "routed", len(self.route_plan.hops),
                   self.snapshot.auth_method.value)
        attempt_id = self._attempt_id
        self._update_reconnect_button()
        self._publish_status(STATUS_STARTING)
        if self._argv_factory is build_ssh_argv:
            self._auth_preflight_thread = threading.Thread(
                target=self._route_prepare_worker, args=(attempt_id,),
                daemon=True, name="ssh-route-prepare")
            self._auth_preflight_thread.start()
            return
        self._spawn_attempt(attempt_id)

    def _route_prepare_worker(self, attempt_id) -> None:
        from gi.repository import GLib

        managed = None
        hint = None
        error = None
        try:
            if self.route_plan.is_direct:
                hint = check_auth_availability(self.snapshot)
            else:
                issue = check_route_auth_availability(self.route_plan)
                hint = None if issue is None \
                    else format_preflight_issue_status(issue, self.route_plan)
            if hint is None:
                managed = ManagedRouteConfig.create(
                    self.route_plan, known_hosts_file=self._known_hosts_file)
        except Exception as exc:
            error = exc
        GLib.idle_add(self._finish_route_prepare, attempt_id, managed, hint, error)

    def _finish_route_prepare(self, attempt_id, managed, hint, error) -> bool:
        if attempt_id != self._attempt_id or self._page_removed:
            if managed is not None:
                managed.cleanup()
            return False
        was_closing = (self.state == STATE_CLOSING or self._tab_stopping
                       or self._window_closing or self._route_cancel_only)
        if was_closing or self.state != STATE_STARTING:
            if managed is not None:
                managed.cleanup()
            self.state = STATE_EXITED
            self._route_connecting = False
            self._cancel_kill_timer()
            if self._route_cancel_only:
                self._publish_status(STATUS_ROUTE_CANCELLED)
            elif self.route_plan.is_direct:
                self._publish_status(hint or STATUS_EXITED)
            self._route_stop_status = None
            self._route_cancel_only = False
            self._update_reconnect_button()
            if self._tab_stopping:
                self._finish_tab_stop()
            return False
        if hint is not None:
            self.state = STATE_EXITED
            self._route_connecting = False
            self.pid = None
            self._cancel_kill_timer()
            self._publish_status(hint)
            self._update_reconnect_button()
            if self._tab_stopping:
                self._finish_tab_stop()
            return False
        if error is not None or managed is None:
            if error is not None:
                log_failure("подготовка конфига маршрута SSH", error)
            if managed is not None:
                managed.cleanup()
            self.state = STATE_EXITED
            self._route_connecting = False
            self.pid = None
            self._cancel_kill_timer()
            self._publish_status(
                STATUS_SPAWN_FAILED if self.route_plan.is_direct
                else STATUS_ROUTE_INVALID)
            self._update_reconnect_button()
            if self._tab_stopping:
                self._finish_tab_stop()
            return False
        self._route_files[attempt_id] = managed
        self._spawn_attempt(attempt_id)
        return False

    def _spawn_attempt(self, attempt_id) -> None:
        try:
            managed = self._route_files.get(attempt_id)
            if managed is not None and self._argv_factory is build_ssh_argv:
                argv = managed.argv
                envv = self._env_factory(self.snapshot) if self.route_plan.is_direct \
                    else build_route_environment(self.route_plan)
                if self.route_plan.is_direct:
                    envv = self._open_askpass(managed, envv)
            else:
                argv = self._argv_factory(self.snapshot)
                envv = self._env_factory(self.snapshot)
            import gi

            gi.require_version("Vte", "3.91")
            from gi.repository import GLib, Vte

            def spawn_ready(terminal, pid, error):
                self._on_spawn_ready(attempt_id, terminal, pid, error)

            _LOG.debug("OpenSSH spawn requested attempt=%d", attempt_id)
            self.terminal.spawn_async(
                Vte.PtyFlags.DEFAULT,
                GLib.get_home_dir(),
                argv,
                envv,
                GLib.SpawnFlags.DEFAULT,
                None,
                None,
                -1,
                None,
                spawn_ready,
            )
        except Exception as exc:
            log_failure("запуск SSH-вкладки", exc)
            self._spawn_failed(attempt_id)

    def _spawn_failed(self, attempt_id=None) -> None:
        if attempt_id is not None and attempt_id != self._attempt_id:
            if attempt_id is not None:
                self._stop_route_watchdog(attempt_id)
                self._cleanup_route_files(attempt_id)
            return
        _LOG.error("OpenSSH spawn failed attempt=%d", self._attempt_id)
        self._stop_route_watchdog(self._attempt_id)
        self._cleanup_route_files(self._attempt_id)
        self._route_connecting = False
        closing = self.state == STATE_CLOSING
        self.state = STATE_EXITED
        self.pid = None
        self._child_starttime = None
        self._cancel_kill_timer()
        self._publish_status(STATUS_SPAWN_FAILED)
        self._update_reconnect_button()
        if closing:
            self._finish_tab_stop()

    def _on_spawn_ready(self, attempt_id, _terminal, pid, error) -> None:
        valid_pid = isinstance(pid, int) and not isinstance(pid, bool) \
            and pid > 0
        if attempt_id != self._attempt_id:
            return
        if error is not None or not valid_pid:
            if error is not None:
                log_failure("spawn SSH-вкладки", error)
            self._spawn_failed(attempt_id)
            return
        if self._page_removed or self.state in (STATE_EXITED, STATE_RUNNING):
            return
        _LOG.debug("OpenSSH process started attempt=%d", attempt_id)
        self.pid = pid
        self._child_starttime = None
        try:
            self._pidfd = os.pidfd_open(pid)
        except ProcessLookupError:
            self._pidfd = None
        except OSError as exc:
            log_failure("получение дескриптора собственного SSH-процесса", exc)
        if self._pidfd is None and not self.route_plan.is_direct:
            identity = _read_child_proc_identity(pid)
            if identity is not None:
                self._child_starttime = identity[2]
        if self.state == STATE_CLOSING or self._window_closing:
            self.state = STATE_CLOSING
            self._update_reconnect_button()
            self._terminate_child(pid, attempt_id)
            return
        self.state = STATE_RUNNING
        self._update_reconnect_button()
        self._publish_status(STATUS_RUNNING)
        managed = self._route_files.get(attempt_id)
        if managed is not None and not self.route_plan.is_direct \
                and attempt_id not in self._route_watchdogs:
            watchdog = RouteWatchdog(
                managed, pid, budgets=self._route_budgets,
                on_timeout=lambda event, _ref=weakref.ref(self), _aid=attempt_id:
                _dispatch_route_timeout(_ref, _aid, event),
                on_established=lambda _ref=weakref.ref(self), _aid=attempt_id:
                _dispatch_route_established(_ref, _aid))
            self._route_watchdogs[attempt_id] = watchdog
            watchdog.start()

    def _on_route_watchdog_timeout(self, attempt_id, event) -> None:
        if attempt_id != self._attempt_id or self._page_removed \
                or self._window_closing or self._tab_stopping \
                or self.state not in (STATE_STARTING, STATE_RUNNING) \
                or self.pid is None:
            return
        self._stop_route_watchdog(attempt_id)
        _LOG.warning("SSH route timed out attempt=%d stage=%s kind=%s", attempt_id,
                     event.stage_index, event.kind)
        self._route_stop_status = format_route_timeout_status(
            event, self.route_plan)
        self._route_connecting = False
        self._route_cancel_only = True
        self.state = STATE_CLOSING
        self._update_reconnect_button()
        self._publish_status(STATUS_CLOSING)
        self._terminate_child(self.pid, attempt_id)

    def _on_route_established(self, attempt_id) -> None:
        if attempt_id != self._attempt_id or self._page_removed:
            return
        self._route_connecting = False
        self._update_reconnect_button()

    def cancel_connect(self) -> None:
        if self.state not in (STATE_STARTING, STATE_RUNNING) \
                or not self._route_connecting \
                or self._page_removed or self._tab_stopping \
                or self._window_closing:
            return
        self._stop_route_watchdog(self._attempt_id)
        _LOG.debug("SSH cancellation requested attempt=%d", self._attempt_id)
        self._route_stop_status = STATUS_ROUTE_CANCELLED
        self._route_connecting = False
        self._route_cancel_only = True
        self.state = STATE_CLOSING
        self._update_reconnect_button()
        self._publish_status(STATUS_CLOSING)
        if self.pid is not None:
            self._terminate_child(self.pid, self._attempt_id)

    def _stop_route_watchdog(self, attempt_id):
        watchdog = self._route_watchdogs.pop(attempt_id, None)
        if watchdog is not None:
            watchdog.stop()
        return watchdog

    def _cleanup_route_files(self, attempt_id) -> None:
        if attempt_id == self._attempt_id:
            self._close_askpass()
        managed = self._route_files.pop(attempt_id, None)
        if managed is not None:
            managed.cleanup()

    def _shutdown_identity(self) -> tuple[int, int]:
        return self._attempt_id, self.sftp.generation_id

    def _has_pending_transfers(self) -> bool:
        return (self.sftp_tab_state.transfer is not None
                or self.sftp_tab_state.transfer_queue_open
                or getattr(self.sftp, "has_pending_transfers", False))

    def request_close(self) -> None:
        if self._page_removed or self._tab_stopping or self._window_closing \
                or self._close_confirmation_open:
            return
        if self._has_pending_transfers():
            confirm = self._confirm_transfer_close
        elif self.state == STATE_RUNNING:
            confirm = self._confirm_close
        else:
            self._begin_tab_stop()
            return

        identity = self._shutdown_identity()
        token = self._close_confirmation_token = object()
        self._close_confirmation_open = True

        def confirmed(accepted):
            if self._close_confirmation_token is not token:
                return
            self._close_confirmation_token = self._close_confirmation = None
            self._close_confirmation_open = False
            if accepted and not self._window_closing and not self._page_removed \
                    and identity == self._shutdown_identity():
                if confirm is self._confirm_close and self._has_pending_transfers():
                    self.request_close()
                else:
                    self._begin_tab_stop()

        try:
            split = self.group is not None and self.group.is_split
            if split and confirm is _confirm_active_process:
                dialog = confirm(self.notebook.get_root(), confirmed,
                                 _("Close the pane and terminate its SSH process?"))
            elif split and confirm is _confirm_active_transfer:
                dialog = confirm(self.notebook.get_root(), confirmed,
                                 message=_("Close the pane and cancel its file transfers?"))
            else:
                dialog = confirm(self.notebook.get_root(), confirmed)
            if self._close_confirmation_token is token:
                self._close_confirmation = dialog
        except Exception as exc:
            confirmed(False)
            log_failure("подтверждение закрытия SSH/SFTP", exc)

    def block_reconnect(self) -> None:
        self._window_closing = True
        if self.group is not None:
            self.group.cancel_confirmation()
        if self.terminal_usability is not None:
            self.terminal_usability.cancel()
        if self.terminal_zoom is not None:
            self.terminal_zoom.dispose()
        self._update_reconnect_button()

    def stop_from_window(self) -> None:
        self.block_reconnect()
        self._begin_tab_stop()

    def _begin_tab_stop(self) -> None:
        if self._tab_stopping or self._page_removed:
            return
        self._tab_stopping = True
        self._close_confirmation_token = None
        self._close_confirmation_open = False
        if self._close_confirmation is not None:
            self._close_confirmation.cancel()
            self._close_confirmation = None
        if self.state == STATE_STARTING and self._attempt_id == 0 and self.pid is None:
            self.state = STATE_EXITED
        if self.state == STATE_EXITED and self.has_active_sftp():
            self._publish_status(STATUS_SFTP_CLOSING)
        self._close_sftp()
        self._drop_askpass_request()
        if self.state != STATE_EXITED:
            self.state = STATE_CLOSING
            self._publish_status(STATUS_CLOSING)
            if self.pid is not None and self._kill_timer is None:
                self._terminate_child(self.pid, self._attempt_id)
        self._update_reconnect_button()
        if self._finish_tab_stop():
            return

        from gi.repository import GLib

        started = GLib.get_monotonic_time()
        reported = False

        def poll():
            nonlocal reported
            if self._finish_tab_stop():
                return False
            if not reported and (GLib.get_monotonic_time() - started) / 1000 \
                    >= SFTP_WINDOW_CLOSE_TIMEOUT_MS:
                reported = True
                self._publish_status(STATUS_SFTP_CLOSE_TIMEOUT if self.has_active_sftp()
                                     else _("SSH is still stopping"))
                _LOG.warning("Tab shutdown pending: SSH=%s SFTP=%s generation=%d",
                             self.state, self.sftp.state.value, self.sftp.generation_id)
            return True

        GLib.timeout_add(20, poll)

    def _finish_tab_stop(self) -> bool:
        if self._page_removed:
            return True
        if self.state != STATE_EXITED or self.has_active_sftp() \
                or (self._auth_preflight_thread is not None
                    and self._auth_preflight_thread.is_alive()):
            return False
        self._remove_page()
        return True

    def _signal_owned_process(self, pid, sig, attempt_id=None) -> bool:
        if pid is None or self.pid != pid or self.state != STATE_CLOSING:
            return False
        if attempt_id is not None and attempt_id != self._attempt_id:
            return False
        if self._pidfd is None:
            if self.route_plan.is_direct:
                return False
            return self._signal_routed_child_verified(pid, sig, self._attempt_id)
        try:
            signal.pidfd_send_signal(self._pidfd, sig)
        except ProcessLookupError:
            return False
        except PermissionError as exc:
            log_failure("сигнал собственному SSH-процессу", exc)
            return False
        return True

    def _signal_routed_child_verified(self, pid, sig, attempt_id) -> bool:
        managed = self._route_files.get(attempt_id)
        if managed is None or self._child_starttime is None:
            return False
        identity = _read_child_proc_identity(pid)
        if identity is None:
            return False
        state_ch, ppid, starttime, cmdline = identity
        if state_ch == "Z" or ppid != os.getpid() \
                or starttime != self._child_starttime:
            return False
        if os.fsencode(managed.config_path) not in cmdline \
                or b"sshm-target" not in cmdline:
            return False
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return False
        except PermissionError as exc:
            log_failure("сигнал собственному маршрутному процессу", exc)
            return False
        return True

    def _release_pidfd(self) -> None:
        if self._pidfd is not None:
            os.close(self._pidfd)
            self._pidfd = None

    def _terminate_child(self, pid, attempt_id=None) -> None:
        if attempt_id is None:
            attempt_id = self._attempt_id
        if not self._signal_owned_process(pid, signal.SIGHUP, attempt_id):
            return
        if self._kill_timer is None:
            from gi.repository import GLib

            self._kill_timer = GLib.timeout_add(
                KILL_GRACE_MS, self._force_kill, pid, attempt_id)

    def _force_kill(self, pid, attempt_id=None) -> bool:
        if attempt_id is not None and attempt_id != self._attempt_id:
            return False
        self._kill_timer = None
        self._signal_owned_process(pid, signal.SIGKILL, attempt_id)
        return False

    def _cancel_kill_timer(self) -> None:
        if self._kill_timer is not None:
            from gi.repository import GLib

            GLib.source_remove(self._kill_timer)
            self._kill_timer = None

    def _on_child_exited(self, _terminal, status) -> None:
        if self.state == STATE_RUNNING and self._pidfd is not None:
            try:
                signal.pidfd_send_signal(self._pidfd, 0)
            except ProcessLookupError:
                pass
            except PermissionError:
                return
            else:
                return
        self._on_child_exited_for_attempt(
            self._attempt_id, status, self.pid)

    def _on_child_exited_for_attempt(self, attempt_id, status, pid) -> None:
        if attempt_id != self._attempt_id or self._page_removed:
            return
        if self.state not in (STATE_STARTING, STATE_RUNNING, STATE_CLOSING):
            return
        if pid is not None and self.pid != pid:
            return
        closing = self.state == STATE_CLOSING
        try:
            code = os.waitstatus_to_exitcode(status)
        except (TypeError, ValueError, OverflowError):
            code = None
        _LOG.log(logging.INFO if closing or code == 0 else logging.ERROR,
                 "OpenSSH exited attempt=%d exit_code=%s closing=%s elapsed_ms=%.1f",
                 attempt_id, code, closing,
                 (time.monotonic() - getattr(self, "_launch_time", time.monotonic())) * 1000)
        cancel_only = self._route_cancel_only and not self._tab_stopping \
            and not self._window_closing
        wd = self._route_watchdogs.get(attempt_id)
        had_route = not self.route_plan.is_direct \
            and (attempt_id in self._route_files or wd is not None)
        established = bool(wd is not None and wd.established)
        self._stop_route_watchdog(attempt_id)
        if not closing:
            self._forget_rejected_secrets(code)
        self._cleanup_route_files(attempt_id)
        self.state = STATE_EXITED
        if self.terminal_usability is not None:
            self.terminal_usability.cancel()
        self.exit_status = status
        self._release_pidfd()
        self.pid = None
        self._child_starttime = None
        self._cancel_kill_timer()
        if self._route_stop_status is not None:
            self._publish_status(self._route_stop_status)
        elif had_route:
            self._publish_status(format_route_exit_status(
                status, established=established))
        else:
            self._publish_status(format_child_exit_status(status))
        self._route_stop_status = None
        self._route_cancel_only = False
        self._route_connecting = False
        self._update_reconnect_button()
        if closing and not cancel_only:
            self._finish_tab_stop()

    def _remove_page(self) -> None:
        if self._page_removed:
            return
        if not self._tab_stopping:
            self._begin_tab_stop()
            return
        for aid in list(self._route_watchdogs):
            self._stop_route_watchdog(aid)
        for aid in list(self._route_files):
            self._cleanup_route_files(aid)
        self._page_removed = True
        panel = getattr(self.notebook, "sftp_panel", None)
        if panel is not None:
            panel.unbind_service(self.sftp, self.sftp_tab_state)
        if getattr(self.notebook, "sftp_panel_owner", None) is self:
            self.notebook.sftp_panel_owner = None
            layout = getattr(self.notebook, "main_layout", None)
            if layout is not None:
                layout.clear_transfer_queue()
        if self._switch_page_handler is not None:
            self.notebook.disconnect(self._switch_page_handler)
            self._switch_page_handler = None
        if self.terminal_usability is not None:
            self.terminal_usability.dispose()
        if self.terminal_zoom is not None:
            self.terminal_zoom.dispose()
        if self.terminal is not None and self.terminal.get_pty() is not None:
            self.terminal.set_pty(None)
        self._update_reconnect_button()
        if self.group is not None:
            self.group.remove(self)
        try:
            self._on_closed(self)
        except Exception:
            log_failure("завершение SSH-вкладки")


def _tab_has_active_sftp(tab) -> bool:
    check = getattr(tab, "has_active_sftp", None)
    return callable(check) and bool(check())


def _active_ssh_tabs(app) -> list:
    registry = getattr(app, "_ssh_tabs", {})
    return [tab for tab in list(registry.values())
            if not getattr(tab, "_page_removed", False) and (
                tab.state in (STATE_STARTING, STATE_RUNNING, STATE_CLOSING)
                or getattr(tab, "_tab_stopping", False) or _tab_has_active_sftp(tab))]


def request_main_window_close(app, layout, on_finish,
                              confirm_close=None) -> bool:
    if getattr(app, "_ssh_window_closing", False) \
            or getattr(app, "_ssh_window_confirmation_open", False):
        return True

    tabs = _active_ssh_tabs(app)
    loaders = getattr(app, "_ssh_session_loaders", ())
    if not tabs and not any(worker.is_alive() for worker in loaders):
        for tab in list(getattr(app, "_ssh_tabs", {}).values()):
            if isinstance(tab, SshTab):
                tab.stop_from_window()
        return False

    transfer_open = any(tab._has_pending_transfers() for tab in tabs
                        if isinstance(tab, SshTab))
    identities = {tab: tab._shutdown_identity() for tab in tabs
                  if isinstance(tab, SshTab)}
    token = app._ssh_window_confirmation_token = object()

    def confirmed(accepted) -> None:
        if getattr(app, "_ssh_window_confirmation_token", None) is not token:
            return
        app._ssh_window_confirmation_token = None
        app._ssh_window_confirmation_open = False
        if not accepted:
            return
        current = _active_ssh_tabs(app)
        if any(isinstance(tab, SshTab) and (
                identities.get(tab) != tab._shutdown_identity()
                or (not transfer_open and tab._has_pending_transfers()))
               for tab in current):
            if not request_main_window_close(app, layout, on_finish, confirm_close):
                on_finish()
            return

        from gi.repository import GLib

        app._ssh_window_closing = True
        app._ssh_generation = getattr(app, "_ssh_generation", 0) + 1
        prepare = getattr(layout, "begin_window_shutdown", None)
        if callable(prepare):
            prepare()
        for tab in list(getattr(app, "_ssh_tabs", {}).values()):
            try:
                if tab in current:
                    tab.stop_from_window()
                elif isinstance(tab, SshTab):
                    tab.block_reconnect()
                    tab._begin_tab_stop()
            except Exception:
                log_failure("остановка вкладки при закрытии окна")

        def poll() -> bool:
            if _active_ssh_tabs(app) or any(worker.is_alive() for worker in loaders):
                return True
            if not getattr(app, "_ssh_window_finished", False):
                app._ssh_window_finished = True
                on_finish()
            return False

        GLib.timeout_add(20, poll)

    if not tabs or all(getattr(tab, "_tab_stopping", False) for tab in tabs):
        confirmed(True)
    else:
        app._ssh_window_confirmation_open = True
        try:
            if confirm_close is not None:
                confirm_close(layout.window, confirmed)
            elif transfer_open:
                _confirm_active_transfer(layout.window, confirmed, window=True)
            else:
                _confirm_all_processes(layout.window, confirmed)
        except Exception as exc:
            confirmed(False)
            log_failure("закрытие главного окна", exc)
    return True


def _read_child_proc_identity(pid: int) -> tuple[str, int, int, bytes] | None:
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as fh:
            text = fh.read()
        end = text.rfind(")")
        if end < 0:
            return None
        fields = text[end + 2:].split()
        if len(fields) < 20:
            return None
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            cmdline = fh.read()
        return fields[0], int(fields[1]), int(fields[19]), cmdline
    except (OSError, ValueError, IndexError):
        return None


def _dispatch_route_timeout(self_ref, attempt_id, event) -> None:
    from gi.repository import GLib

    GLib.idle_add(_deliver_route_timeout, self_ref, attempt_id, event)


def _deliver_route_timeout(self_ref, attempt_id, event) -> bool:
    tab = self_ref()
    if tab is not None:
        tab._on_route_watchdog_timeout(attempt_id, event)
    return False


def _dispatch_route_established(self_ref, attempt_id) -> None:
    from gi.repository import GLib

    GLib.idle_add(_deliver_route_established, self_ref, attempt_id)


def _deliver_route_established(self_ref, attempt_id) -> bool:
    tab = self_ref()
    if tab is not None:
        tab._on_route_established(attempt_id)
    return False


def _dispatch_askpass(tab_ref, broker, request) -> bool:
    tab = tab_ref()
    if tab is None:
        request.respond(None)
    else:
        tab._on_askpass_request(broker, request)
    return False


def open_server_session(app, layout, node, tab_factory=SshTab) -> None:
    if node is None or node.is_folder \
            or getattr(app, "_ssh_window_closing", False):
        return
    _open_plan_session(app, layout, node.node_id, tab_factory)


def open_saved_route_session(app, layout, server_id, tab_factory=SshTab) -> None:
    if not isinstance(server_id, str) or not server_id \
            or getattr(app, "_ssh_window_closing", False):
        return
    _open_plan_session(app, layout, server_id, tab_factory)


def _open_plan_session(app, layout, server_id, tab_factory) -> None:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib

    from navskel.storage import Storage, default_database_path

    _LOG.debug("Persistent profile load started")
    generation = getattr(app, "_ssh_generation", 0)
    path = default_database_path()

    def worker() -> None:
        plan, error = None, None
        try:
            with Storage.open(path) as storage:
                plan = storage.connection_plan(server_id, include_tunnels=False)
                if plan is not None:
                    _LOG.debug("Persistent profile loaded hops=%d", len(plan.hops))
        except Exception as exc:
            error = exc
        GLib.idle_add(_create_ssh_tab, app, layout, generation,
                      plan.target if plan is not None else None,
                      error, tab_factory, "persistent", plan)

    loaders = getattr(app, "_ssh_session_loaders", set())
    app._ssh_session_loaders = {job for job in loaders if job.is_alive()}
    job = threading.Thread(target=worker, daemon=True, name="ssh-session-loader")
    app._ssh_session_loaders.add(job)
    job.start()


def open_snapshot_session(app, layout, snapshot, tab_factory=SshTab) -> None:
    if snapshot is None or getattr(app, "_ssh_window_closing", False):
        return
    generation = getattr(app, "_ssh_generation", 0)
    _LOG.debug("Temporary profile loaded")
    _create_ssh_tab(app, layout, generation, snapshot, None, tab_factory,
                    profile_kind="temporary")


def _apply_saved_terminal_font(app, terminal) -> None:
    font = getattr(getattr(app, "_ui_settings", None),
                   "terminal_font", None)
    if font is None:
        return
    from navskel.ui.terminal_font import apply_terminal_font

    apply_terminal_font(terminal, font)


def _create_ssh_tab(app, layout, generation, snapshot, error,
                    tab_factory, profile_kind="persistent",
                    route_plan=None, split_from=None) -> bool:
    if generation != getattr(app, "_ssh_generation", 0) \
            or getattr(app, "_ssh_window_closing", False) \
            or getattr(layout, "catalog_stack", None) is None:
        return False
    from navskel.models import MissingKeyError
    if isinstance(error, MissingKeyError):
        from navskel.ui.app import edit_saved_server
        from navskel.ui.error_messages import missing_key_message
        message = missing_key_message(error.server_name)
        layout.status_label.set_text(message)
        edit_saved_server(app, layout, error.server_id, key_notice=message)
        return False
    if error is not None:
        log_failure("чтение сервера для SSH", error)
        layout.status_label.set_text(STATUS_OPEN_FAILED)
        return False
    if snapshot is None:
        layout.status_label.set_text(_("Server not found"))
        return False

    registry = getattr(app, "_ssh_tabs", None)
    if registry is None:
        registry = {}
        app._ssh_tabs = registry

    shown = None

    def on_status(text):
        nonlocal shown
        # Routine progress is visible in the pane; the bottom row is for problems.
        if text in ROUTINE_STATUSES or getattr(tab, "_tab_stopping", False) \
                and text == STATUS_EXITED:
            text = ""
        shown = text
        if layout.status_label is not None:
            layout.status_label.set_text(text)

    def on_closed(tab):
        registry.pop(tab.session_id, None)
        if shown and layout.status_label is not None \
                and layout.status_label.get_text() == shown:
            layout.status_label.set_text("")

    def split(source, vertical):
        _create_ssh_tab(app, layout, getattr(app, "_ssh_generation", 0),
                        source.snapshot, None, tab_factory,
                        profile_kind=source.profile_kind,
                        route_plan=source.route_plan,
                        split_from=(source, vertical))

    tab = None
    try:
        factory_kwargs = {}
        if route_plan is not None and not route_plan.is_direct:
            params = inspect.signature(tab_factory).parameters.values()
            if any(p.name == "route_plan" or p.kind is inspect.Parameter.VAR_KEYWORD
                   for p in params):
                factory_kwargs["route_plan"] = route_plan
        tab = tab_factory(layout.notebook, snapshot, on_status, on_closed,
                          **factory_kwargs)
        if isinstance(tab, SshTab):
            tab.profile_kind = profile_kind
            tab.sftp.profile_kind = profile_kind
            tab.split_from = split_from
            tab.split_handler = split
        registry[tab.session_id] = tab
        tab.start()
        terminal = getattr(tab, "terminal", None)
        if terminal is not None:
            from navskel.ui.theme import apply_terminal_theme

            terminal_theme = getattr(
                getattr(app, "_ui_settings", None), "terminal_theme", "dark")
            apply_terminal_theme(terminal, terminal_theme=terminal_theme)
            _apply_saved_terminal_font(app, terminal)
            if split_from is not None:
                terminal.grab_focus()
    except Exception as exc:
        if tab is not None:
            registry.pop(tab.session_id, None)
        log_failure("создание SSH-вкладки", exc)
        if layout.status_label is not None:
            layout.status_label.set_text(STATUS_SPAWN_FAILED)
    return False


def install_catalog_activation(app, layout, tab_factory=SshTab) -> None:
    def on_activate(view, position):
        try:
            row = view.get_model().get_item(position)
            node = row.get_item() if row is not None else None
            if node is None or node.is_folder:
                return
            open_server_session(app, layout, node, tab_factory=tab_factory)
        except Exception:
            log_failure("активация сервера каталога")
            if layout.status_label is not None:
                layout.status_label.set_text(STATUS_OPEN_FAILED)

    layout.tree_list.connect("activate", on_activate)
