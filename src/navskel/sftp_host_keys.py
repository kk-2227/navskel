import base64
from dataclasses import dataclass
import hashlib
import logging
import os
import pwd
import stat

import paramiko
from paramiko.hostkeys import HostKeyEntry

from navskel.sftp import (
    SftpErrorCode,
    SftpHostKeyKind,
    SftpHostKeyRequest,
    make_host_key_error,
    make_sftp_error,
)

DEFAULT_KNOWN_HOSTS = "~/.ssh/known_hosts"
DEFAULT_SYSTEM_KNOWN_HOSTS = (
    "/etc/ssh/ssh_known_hosts",
    "/etc/ssh/ssh_known_hosts2",
)
DEFAULT_USER_KNOWN_HOSTS = (
    DEFAULT_KNOWN_HOSTS,
    "~/.ssh/known_hosts2",
)
_LOG = logging.getLogger(__name__)
_logged_source_problems = set()
MAX_SOURCE_BYTES = 10 * 1024 * 1024
MAX_LINE_BYTES = 64 * 1024
MAX_HOSTNAMES_BYTES = 4 * 1024
MAX_MARKER_HOSTNAMES_BYTES = 64 * 1024
_SUPPORTED_PLAIN_KEY_TYPES = frozenset((
    "ssh-ed25519",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "rsa-sha2-512",
    "rsa-sha2-256",
    "ssh-rsa",
))
_SUPPORTED_CERT_KEY_TYPES = frozenset((
    "ssh-rsa-cert-v01@openssh.com",
    "ssh-ed25519-cert-v01@openssh.com",
))


@dataclass(frozen=True)
class _Marker:
    kind: str
    hostnames: tuple[str, ...]
    key: paramiko.PKey | None
    # A marker outside resource limits cannot be evaluated: block any host/key.
    unbounded: bool = False
    unsupported_key: bool = False


@dataclass(frozen=True)
class _Record:
    hostnames: tuple[str, ...]
    key: paramiko.PKey


@dataclass(frozen=True)
class _Unsupported:
    hostnames: tuple[str, ...]


@dataclass(frozen=True)
class _Source:
    records: tuple[_Record, ...]
    markers: tuple[_Marker, ...]
    malformed: bool = False
    unsupported: tuple[_Unsupported, ...] = ()


class KnownHostsSources:
    def __init__(self, sources=()):
        self._sources = tuple(sources)

    def lookup(self, name):
        found = {}
        for key in self.trusted_keys(name):
            previous = found.get(key.get_name())
            if previous is None or key.asbytes() < previous.asbytes():
                found[key.get_name()] = key
        return found or None

    def check(self, name, server_key):
        if _marker_problem(self._sources, name, server_key) is not None:
            return False
        return any(_same_key(key, server_key)
                   for key in self.trusted_keys(name))

    def saved_keys(self, name, *, trusted_only=False):
        """Malformed source records can prove a conflict but cannot grant trust."""
        result = []
        for source in self._sources:
            if trusted_only and source.malformed:
                continue
            for record in source.records:
                if any(_hostname_matches(name, hostname)
                       for hostname in record.hostnames):
                    result.append(record.key)
        unique = {(key.get_name(), key.asbytes()): key for key in result}
        return tuple(sorted(unique.values(),
                            key=lambda key: (key.get_name(), key.asbytes())))

    def trusted_keys(self, name):
        return self.saved_keys(name, trusted_only=True)

    def has_unsupported(self, name):
        return any(
            _hostname_matches(name, hostname)
            for source in self._sources
            for record in source.unsupported
            for hostname in record.hostnames
        )


def known_hosts_name(host: str, port: int) -> str:
    return host if port == 22 else f"[{host}]:{port}"


def _source_error(code):
    return make_sftp_error(code)


def _log_once(path, reason, message, *args):
    identity = (os.path.realpath(path), reason)
    if identity not in _logged_source_problems:
        _logged_source_problems.add(identity)
        _LOG.warning(message, *args)


def _log_source_problem(path, reason):
    _log_once(path, reason, "Skipping %s known_hosts source", reason)


def _unsafe_permission_reason(path):
    try:
        info = os.stat(path)
    except OSError:
        return None
    mode = info.st_mode
    if mode & stat.S_IWOTH:
        return "world-writable"
    if not mode & stat.S_IWGRP:
        return None
    try:
        primary_group = pwd.getpwuid(info.st_uid).pw_gid
    except Exception:
        primary_group = None
    if primary_group != info.st_gid:
        return "group-writable"
    return None


def _exceeds(text, limit):
    if len(text) > limit:
        return True
    return len(text) * 4 > limit and len(text.encode("utf-8")) > limit


def _hostnames_field(line):
    fields = line.split(None, 2)
    offset = 1 if fields[0].startswith("@") else 0
    return fields[offset] if len(fields) > offset else ""


def _parse_entry(line):
    try:
        entry = HostKeyEntry.from_line(line)
        if entry is None:
            fields = line.split(None, 3)
            if len(fields) >= 3 and fields[1] == "ssh-ed25519-cert-v01@openssh.com":
                # Paramiko 4 dropped this key type from its generic parser.
                hosts, algorithm, encoded = fields[:3]
                key = paramiko.Ed25519Key(data=base64.b64decode(encoded, validate=True))
                if key.public_blob is not None and key.public_blob.key_type == algorithm:
                    entry = HostKeyEntry(hosts.split(","), key)
    except Exception:
        return None
    if entry is None or entry.key is None:
        return None
    for hostname in entry.hostnames:
        if hostname.startswith("|1|"):
            try:
                paramiko.HostKeys.hash_host("validation", hostname)
            except Exception:
                return None
    return entry


def _parse_unsupported(line):
    fields = line.split()
    if len(fields) < 3:
        return None
    algorithm = fields[1]
    if algorithm in _SUPPORTED_PLAIN_KEY_TYPES \
            or (algorithm == "ssh-dss" and hasattr(paramiko, "DSSKey")) \
            or algorithm in _SUPPORTED_CERT_KEY_TYPES:
        return None
    try:
        blob = base64.b64decode(fields[2], validate=True)
        inner_algorithm = paramiko.Message(blob).get_text()
    except Exception:
        return None
    if inner_algorithm != algorithm:
        return None
    hostnames = fields[0].split(",")
    if any(not hostname for hostname in hostnames):
        return None
    for hostname in hostnames:
        if hostname.startswith("|1|"):
            try:
                paramiko.HostKeys.hash_host("validation", hostname)
            except Exception:
                return None
    return tuple(hostnames)


def _read_source(path, *, strict, warn_permissions=False):
    selected = os.path.expanduser(path)
    try:
        with open(selected, "rb") as stream:
            data = stream.read(MAX_SOURCE_BYTES + 1)
    except FileNotFoundError:
        if strict:
            raise _source_error(SftpErrorCode.HOST_KEY_UNKNOWN) from None
        return None
    except Exception:
        if strict:
            raise _source_error(SftpErrorCode.INTERNAL) from None
        _log_source_problem(selected, "unreadable")
        return None
    if warn_permissions:
        reason = _unsafe_permission_reason(selected)
        if reason is not None:
            _log_once(selected, reason,
                      "known_hosts source is %s; trust unchanged", reason)
    if len(data) > MAX_SOURCE_BYTES:
        if strict:
            raise _source_error(SftpErrorCode.INTERNAL) from None
        _log_source_problem(selected, "oversized")
        return None
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        if strict:
            raise _source_error(SftpErrorCode.INTERNAL) from None
        _log_source_problem(selected, "unreadable")
        return None
    markers = []
    records = []
    unsupported_records = []
    unsupported_found = False
    malformed = False
    marker_hostnames_bytes = 0
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        is_marker = line.startswith("@")
        fields = line.split(None, 1) if is_marker else None
        if is_marker:
            marker_hostnames_bytes += len(
                _hostnames_field(line).encode("utf-8"))
        over_marker_budget = is_marker \
            and marker_hostnames_bytes > MAX_MARKER_HOSTNAMES_BYTES
        if _exceeds(line, MAX_LINE_BYTES):
            if strict:
                raise _source_error(SftpErrorCode.INTERNAL) from None
            malformed = True
            if is_marker:
                entry = _parse_entry(fields[1]) if len(fields) == 2 else None
                markers.append(_Marker(fields[0], (),
                                       entry.key if entry else None,
                                       unbounded=True))
            continue
        overlong_hostnames = _exceeds(
            _hostnames_field(line), MAX_HOSTNAMES_BYTES)
        if is_marker:
            entry = _parse_entry(fields[1]) if len(fields) == 2 else None
            if overlong_hostnames or over_marker_budget:
                if strict:
                    raise _source_error(SftpErrorCode.INTERNAL) from None
                malformed = True
                if overlong_hostnames:
                    _log_once(selected, "over-long marker pattern",
                              "Over-long known_hosts marker pattern unsupported; "
                              "failing closed")
                markers.append(_Marker(fields[0], (),
                                       entry.key if entry else None,
                                       unbounded=True))
                continue
            unsupported = None
            if entry is None and len(fields) == 2 \
                    and fields[0] in ("@revoked", "@cert-authority"):
                unsupported = _parse_unsupported(fields[1])
            if unsupported is not None:
                unsupported_found = True
                markers.append(_Marker(
                    fields[0], unsupported, None, unsupported_key=True))
                continue
            if entry is None:
                if strict:
                    raise _source_error(SftpErrorCode.INTERNAL)
                malformed = True
                _log_once(selected, "malformed marker",
                          "Skipping malformed known_hosts marker")
                continue
            markers.append(_Marker(fields[0], tuple(entry.hostnames), entry.key))
            continue
        entry = None if overlong_hostnames else _parse_entry(line)
        unsupported = None if entry is not None or overlong_hostnames \
            else _parse_unsupported(line)
        if unsupported is not None:
            unsupported_found = True
            unsupported_records.append(_Unsupported(unsupported))
            continue
        if entry is None:
            if strict:
                raise _source_error(SftpErrorCode.INTERNAL)
            malformed = True
            continue
        records.append(_Record(tuple(entry.hostnames), entry.key))
    if unsupported_found:
        _log_once(selected, "unsupported key type",
                  "Skipping unsupported known_hosts key type")
    if malformed:
        _log_source_problem(selected, "malformed")
    return _Source(tuple(records), tuple(markers), malformed,
                   tuple(unsupported_records))


def _selected_paths(path, system_paths, user_paths):
    if path is not None:
        selected = os.fsdecode(os.fspath(path))
        if system_paths is None and user_paths is None:
            return (selected,)
        paths = list(system_paths or ()) + list(user_paths or ()) + [selected]
    else:
        system = DEFAULT_SYSTEM_KNOWN_HOSTS if system_paths is None else system_paths
        user = DEFAULT_USER_KNOWN_HOSTS if user_paths is None else user_paths
        paths = list(system) + list(user)
    result = []
    seen = set()
    for item in paths:
        expanded = os.path.expanduser(os.fsdecode(os.fspath(item)))
        identity = os.path.realpath(expanded)
        if identity not in seen:
            seen.add(identity)
            result.append(expanded)
    return tuple(result)


def _trusted_paths(path, system_paths, user_paths):
    if path is not None and system_paths is None and user_paths is None:
        return frozenset()
    system = DEFAULT_SYSTEM_KNOWN_HOSTS if system_paths is None else system_paths
    user = DEFAULT_USER_KNOWN_HOSTS if user_paths is None else user_paths
    return frozenset(os.path.expanduser(os.fsdecode(os.fspath(item)))
                     for item in list(system) + list(user))


def load_known_hosts(path=None, *, system_paths=None, user_paths=None,
                     strict=False) -> KnownHostsSources:
    sources = []
    trusted = () if strict else _trusted_paths(path, system_paths, user_paths)
    for selected in _selected_paths(path, system_paths, user_paths):
        source = _read_source(selected, strict=strict,
                              warn_permissions=selected in trusted)
        if source is not None:
            sources.append(source)
    return KnownHostsSources(sources)


def host_key_fingerprint(server_key: paramiko.PKey) -> str:
    digest = hashlib.sha256(server_key.asbytes()).digest()
    encoded = base64.b64encode(digest).decode("ascii").rstrip("=")
    return f"SHA256:{encoded}"


def saved_host_keys(known_hosts: KnownHostsSources, host: str,
                    port: int) -> tuple[paramiko.PKey, ...]:
    return known_hosts.saved_keys(known_hosts_name(host, port))


def order_host_key_types(available, saved_keys) -> tuple[str, ...]:
    available = tuple(available)
    preferred = []
    for key in saved_keys:
        if key.get_name() == "ssh-rsa":
            family = {"rsa-sha2-512", "rsa-sha2-256", "ssh-rsa"}
        else:
            family = {key.get_name()}
        preferred.extend(name for name in available if name in family)
    return tuple(dict.fromkeys(preferred)) + tuple(
        name for name in available if name not in preferred)


def prefer_saved_host_key_types(transport: paramiko.Transport, host: str,
                                port: int,
                                known_hosts: KnownHostsSources) -> None:
    saved_keys = saved_host_keys(known_hosts, host, port)
    if not saved_keys:
        return
    options = transport.get_security_options()
    options.key_types = order_host_key_types(options.key_types, saved_keys)


def host_key_algorithm(server_key: paramiko.PKey) -> str:
    if server_key.public_blob is not None:
        return server_key.public_blob.key_type
    return server_key.get_name()


def _same_key(left, right):
    return left.get_name() == right.get_name() \
        and left.asbytes() == right.asbytes()


def _hostname_matches(name, hostname):
    if hostname == name:
        return True
    return hostname.startswith("|1|") and not name.startswith("|1|") \
        and paramiko.HostKeys.hash_host(name, hostname) == hostname


def _glob_match(pattern, value):
    previous = [False] * (len(value) + 1)
    previous[0] = True
    for character in pattern:
        current = [False] * (len(value) + 1)
        if character == "*":
            current[0] = previous[0]
            for index in range(1, len(value) + 1):
                current[index] = previous[index] or current[index - 1]
        elif character == "?":
            for index in range(1, len(value) + 1):
                current[index] = previous[index - 1]
        else:
            for index in range(1, len(value) + 1):
                current[index] = previous[index - 1] \
                    and value[index - 1] == character
        previous = current
    return previous[-1]


def _marker_single_match(name, hostname):
    if _hostname_matches(name, hostname):
        return True
    if "*" in hostname or "?" in hostname:
        return _glob_match(hostname, name)
    return False


def _marker_hostnames_match(name, hostnames):
    positive = False
    negated = False
    for hostname in hostnames:
        if hostname.startswith("!"):
            negated = True
        elif _marker_single_match(name, hostname):
            positive = True
    if positive and negated:
        _LOG.warning("Negated known_hosts marker pattern unsupported; failing closed")
        return True
    return positive


def _marker_problem(sources, name, server_key):
    fingerprints = set()
    blocked = False
    for source in sources:
        for marker in source.markers:
            if marker.unbounded:
                revoked_presented = True
            elif not _marker_hostnames_match(name, marker.hostnames):
                continue
            elif marker.unsupported_key:
                revoked_presented = True
            else:
                revoked_presented = marker.key is not None \
                    and _same_key(marker.key, server_key)
            if marker.kind == "@revoked" and not revoked_presented:
                continue
            blocked = True
            if marker.key is not None:
                fingerprints.add(host_key_fingerprint(marker.key))
    return tuple(sorted(fingerprints)) if blocked else None


def _host_key_problem(
        server_key: paramiko.PKey, host: str, port: int,
        known_hosts: KnownHostsSources
) -> tuple[SftpHostKeyKind, tuple[str, ...]] | None:
    name = known_hosts_name(host, port)
    marker_fingerprints = _marker_problem(
        known_hosts._sources, name, server_key)
    saved_keys = saved_host_keys(known_hosts, host, port)
    fingerprints = tuple(sorted({host_key_fingerprint(key) for key in saved_keys}))
    if marker_fingerprints is not None:
        return SftpHostKeyKind.BLOCKED, tuple(sorted(
            set(fingerprints) | set(marker_fingerprints)))
    same_family = [key for key in saved_keys
                   if key.get_name() == server_key.get_name()]
    if any(not _same_key(key, server_key) for key in same_family):
        return SftpHostKeyKind.CHANGED, fingerprints
    if any(_same_key(key, server_key)
           for key in known_hosts.trusted_keys(name)):
        return None
    if known_hosts.has_unsupported(name):
        return SftpHostKeyKind.UNSUPPORTED, fingerprints
    if not saved_keys:
        return SftpHostKeyKind.UNKNOWN, ()
    return SftpHostKeyKind.UNKNOWN, fingerprints


def make_host_key_request(server_key: paramiko.PKey, host: str, port: int,
                          known_hosts: KnownHostsSources, *,
                          session_id: str, generation_id: int,
                          request_id: str) -> SftpHostKeyRequest | None:
    problem = _host_key_problem(server_key, host, port, known_hosts)
    if problem is None:
        return None
    kind, saved_fingerprints = problem
    return SftpHostKeyRequest(
        session_id=session_id,
        generation_id=generation_id,
        request_id=request_id,
        kind=kind,
        host=host,
        port=port,
        algorithm=host_key_algorithm(server_key),
        fingerprint=host_key_fingerprint(server_key),
        saved_fingerprints=saved_fingerprints,
    )


def verify_host_key(server_key: paramiko.PKey, host: str, port: int,
                    known_hosts: KnownHostsSources) -> None:
    problem = _host_key_problem(server_key, host, port, known_hosts)
    if problem is None:
        return
    kind = problem[0]
    raise make_host_key_error(kind)


def verify_known_host(server_key: paramiko.PKey, host: str, port: int,
                      known_hosts_path=None) -> None:
    known_hosts = load_known_hosts(known_hosts_path)
    verify_host_key(server_key, host, port, known_hosts)
