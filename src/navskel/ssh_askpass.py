import logging
import os
import re
import shlex
import socket
import struct
import sys
import threading

from navskel.sftp import SftpAuthKind

_LOG = logging.getLogger(__name__)
_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_askpass_helper.py")
_MAX_PROMPT_BYTES = 65536
_READ_TIMEOUT_S = 5.0

# Keyboard-interactive text comes from the server, but OpenSSH always prefixes it with "(user@host) ".
_PASSWORD_RE = re.compile(r"(?:[^(].*'s password|\([^\n]*\) password): ?", re.IGNORECASE)
_PASSPHRASE_RE = re.compile(r"Enter passphrase for key '.*': ?")


def classify_prompt(prompt: str) -> SftpAuthKind | None:
    """Return the reusable secret kind, or None when the terminal must ask."""
    if _PASSPHRASE_RE.fullmatch(prompt):
        return SftpAuthKind.PASSPHRASE
    if _PASSWORD_RE.fullmatch(prompt):
        return SftpAuthKind.PASSWORD
    return None


def _parent_pid(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", "rb") as stat:
            return int(stat.read().rpartition(b")")[2].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def _is_own_helper(connection) -> bool:
    pid, uid, _gid = struct.unpack("3i", connection.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    if uid != os.geteuid():
        return False
    ssh_pid = _parent_pid(pid)
    return ssh_pid is not None and _parent_pid(ssh_pid) == os.getpid()


class AskpassRequest:
    def __init__(self, kind: SftpAuthKind, connection):
        self.kind = kind
        self._connection = connection

    def respond(self, secret: str | None) -> None:
        connection, self._connection = self._connection, None
        if connection is None:
            return
        with connection:
            if secret is not None:
                try:
                    connection.sendall(b"S" + secret.encode("utf-8"))
                except OSError:
                    _LOG.debug("Askpass helper is gone")


class AskpassBroker:
    """Answers askpass prompts of one ssh process over a private socket."""

    def __init__(self, work_dir: str, on_request):
        self._script = os.path.join(work_dir, "askpass")
        self._socket_path = os.path.join(work_dir, "askpass.sock")
        self._on_request = on_request
        self._closed = False
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._listener.bind(self._socket_path)
            os.chmod(self._socket_path, 0o600)
            self._listener.listen(4)
            command = shlex.join(
                [sys.executable, "-I", "-S", _HELPER, self._socket_path])
            fd = os.open(self._script,
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
            with os.fdopen(fd, "w", encoding="utf-8") as script:
                script.write(f'#!/bin/sh\nexec {command} "$1"\n')
            if not os.access(self._script, os.X_OK):
                raise PermissionError("askpass directory does not allow execution")
            threading.Thread(target=self._serve, daemon=True, name="ssh-askpass").start()
        except Exception:
            self.close()
            raise

    def environment(self, envv: list[str]) -> list[str]:
        kept = [item for item in envv
                if item.partition("=")[0] not in ("SSH_ASKPASS", "SSH_ASKPASS_REQUIRE")]
        return [*kept, f"SSH_ASKPASS={self._script}", "SSH_ASKPASS_REQUIRE=force"]

    def _serve(self) -> None:
        while not self._closed:
            try:
                connection, _address = self._listener.accept()
            except OSError:
                return
            try:
                self._handle(connection)
            except Exception as exc:
                connection.close()
                _LOG.error("Askpass request failed: %s", type(exc).__name__)

    def _handle(self, connection) -> None:
        if not _is_own_helper(connection):
            connection.close()
            _LOG.warning("Askpass request from a foreign process rejected")
            return
        connection.settimeout(_READ_TIMEOUT_S)
        data = b""
        while chunk := connection.recv(4096):
            data += chunk
            if len(data) > _MAX_PROMPT_BYTES:
                raise ValueError("askpass prompt is too long")
        kind = classify_prompt(os.fsdecode(data))
        if kind is None:
            with connection:
                connection.sendall(b"T")
            return
        self._on_request(AskpassRequest(kind, connection))

    def close(self) -> None:
        self._closed = True
        try:
            self._listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._listener.close()
        for path in (self._script, self._socket_path):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                _LOG.error("Askpass cleanup failed: errno=%s", exc.errno)
