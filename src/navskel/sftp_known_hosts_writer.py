import fcntl
import os
import stat

import paramiko

from navskel.sftp import SftpError, SftpErrorCode, make_sftp_error
from navskel.sftp_host_keys import (
    DEFAULT_KNOWN_HOSTS,
    known_hosts_name,
    load_known_hosts,
    saved_host_keys,
)


def _write_failed() -> SftpError:
    return make_sftp_error(SftpErrorCode.KNOWN_HOSTS_WRITE_FAILED)


def _changed() -> SftpError:
    return make_sftp_error(SftpErrorCode.HOST_KEY_CHANGED)


def _check_owner_and_type(path: str, *, directory: bool = False) -> None:
    info = os.stat(path)
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_type(info.st_mode) or info.st_uid != os.getuid():
        raise _write_failed()


def _check_open_file(fd: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise _write_failed()


def _open_target(target: str, may_create_ssh_dir: bool) -> tuple[int, bool]:
    flags = os.O_RDWR | os.O_APPEND | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        fd = os.open(target, flags)
    except FileNotFoundError:
        fd = None
    if fd is not None:
        return fd, False

    parent = os.path.dirname(target)
    if may_create_ssh_dir and not os.path.exists(parent):
        os.mkdir(parent, 0o700)
        os.chmod(parent, 0o700)
    _check_owner_and_type(parent, directory=True)
    try:
        fd = os.open(target, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return os.open(target, flags), False
    try:
        os.fchmod(fd, 0o600)
    except Exception:
        os.close(fd)
        os.unlink(target)
        raise
    return fd, True


def _same_key(left: paramiko.PKey, right: paramiko.PKey) -> bool:
    return left.get_name() == right.get_name() \
        and left.asbytes() == right.asbytes()


def _has_only_key(path: str, host: str, port: int,
                  server_key: paramiko.PKey) -> bool:
    known_hosts = load_known_hosts(path, strict=True)
    same_family = [key for key in saved_host_keys(known_hosts, host, port)
                   if key.get_name() == server_key.get_name()]
    if not same_family:
        return False
    if any(not _same_key(existing, server_key) for existing in same_family):
        raise _changed()
    return True


def _record(host: str, port: int, server_key: paramiko.PKey) -> bytes:
    if not host or any(character.isspace() for character in host) \
            or isinstance(port, bool) or not isinstance(port, int) \
            or not 1 <= port <= 65535:
        raise _write_failed()
    line = (f"{known_hosts_name(host, port)} {server_key.get_name()} "
            f"{server_key.get_base64()}\n")
    if any(character in "\r\n" for character in line[:-1]):
        raise _write_failed()
    return line.encode("ascii")


def _remove_empty_new_file(target: str, fd: int) -> None:
    opened = os.fstat(fd)
    current = os.stat(target, follow_symlinks=False)
    if opened.st_size == 0 and current.st_size == 0 \
            and stat.S_ISREG(current.st_mode) \
            and (opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino):
        os.unlink(target)


def _append(target: str, may_create_ssh_dir: bool, host: str, port: int,
            server_key: paramiko.PKey) -> None:
    fd = None
    created = False
    write_started = False
    try:
        fd, created = _open_target(target, may_create_ssh_dir)
        fcntl.flock(fd, fcntl.LOCK_EX)
        _check_open_file(fd)
        record = _record(host, port, server_key)
        if _has_only_key(target, host, port, server_key):
            return

        size = os.fstat(fd).st_size
        prefix = b""
        if size and os.pread(fd, 1, size - 1) != b"\n":
            prefix = b"\n"
        if _has_only_key(target, host, port, server_key):
            return

        payload = prefix + record
        write_started = True
        if os.write(fd, payload) != len(payload):
            raise _write_failed()
        os.fsync(fd)
        if not _has_only_key(target, host, port, server_key):
            raise _write_failed()
    except Exception:
        if created and not write_started:
            _remove_empty_new_file(target, fd)
        raise
    finally:
        if fd is not None:
            os.close(fd)


def append_known_host(known_hosts_path, host: str, port: int,
                      server_key: paramiko.PKey) -> None:
    selected = DEFAULT_KNOWN_HOSTS if known_hosts_path is None \
        else os.fspath(known_hosts_path)
    selected = os.path.expanduser(os.fsdecode(selected))
    target = os.path.realpath(selected)
    default_parent = os.path.realpath(os.path.dirname(selected))
    may_create_ssh_dir = known_hosts_path is None \
        and os.path.dirname(target) == default_parent
    try:
        _append(target, may_create_ssh_dir, host, port, server_key)
    except SftpError as error:
        if error.code is SftpErrorCode.HOST_KEY_CHANGED:
            raise
        raise _write_failed() from None
    except Exception:
        raise _write_failed() from None
