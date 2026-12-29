import os
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from ipaddress import ip_address
from pathlib import Path
from threading import Event
from typing import Literal
from uuid import uuid4

from navskel.catalog_json import (
    Catalog, CatalogJsonError, _copy_name, _result, _validate_catalog,
    apply_catalog_changes, capture_import_catalog, catalog_operation, check_cancelled,
)
from navskel.catalog_json_files import read_source
from navskel.catalog_ops import _normalize_name
from navskel.models import DEFAULT_PORT, MAX_ROUTE_HOPS, AuthMethod, Server
from navskel.storage import Storage

MAX_BYTES = 1024 * 1024
MAX_LINES = 12_000
MAX_HOSTS = 1000
MAX_PATTERNS = 1024
MAX_EXACT_DECLARATIONS = 16_000
_LINE = re.compile(r'^([a-zA-Z][a-zA-Z0-9]*)(?:[ \t]*=[ \t]*|[ \t]+|$)(.*)$')
_WORD = re.compile(r'"([^"\\]*)"|([^ \t"\\]+)')
_DNS = re.compile(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,252}')
_USER = re.compile(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}')
_PATTERN = re.compile(r'!?[a-zA-Z0-9_.:*?-]{1,253}')
_HOP = re.compile(r'(?:(?P<user>[^@]+)@)?(?P<host>\[[^\[\]]+\]|[^\[\]:@]+)'
                  r'(?::(?P<port>[0-9]{1,5}))?')
_SCALARS = frozenset(("hostname", "user", "port", "proxyjump"))
# Treat unknown options as material in case OpenSSH adds routing or authentication directives.
_IGNORED = frozenset((
    "localcommand", "remotecommand", "permitlocalcommand", "forwardagent",
    "localforward", "remoteforward", "dynamicforward", "clearallforwardings",
    "serveraliveinterval", "serveralivecountmax", "tcpkeepalive",
    "connecttimeout", "connectionattempts", "compression", "loglevel",
    "controlmaster", "controlpath", "controlpersist", "requesttty",
    "forwardx11", "forwardx11trusted", "sendenv", "setenv",
    "addkeystoagent",
))


@dataclass(frozen=True)
class Notice:
    code: str
    line: int
    alias: str = field(default="", repr=False)
    detail: str = field(default="", repr=False)


KeyIssue = Literal["multiple_keys", "unsupported_key"]


@dataclass(frozen=True)
class _EffectiveHost:
    server: Server = field(repr=False)
    proxy_jump: str = field(repr=False)
    proxy_jump_line: int
    key_issue: KeyIssue | None


@dataclass(frozen=True)
class ConfigHost:
    server: Server = field(repr=False)
    hop_names: tuple[str, ...] = field(default=(), repr=False)
    generated: bool = False
    key_issue: KeyIssue | None = None


@dataclass
class _Block:
    kind: str
    line: int
    patterns: tuple[str, ...] = ()
    options: dict[str, tuple[str, int]] = field(default_factory=dict, repr=False)
    keys: dict[str, int] = field(default_factory=dict, repr=False)
    problem: Notice | None = None

    def affects(self, alias: str) -> bool:
        if self.kind in ("global", "match"):
            return True
        matches = [pattern for pattern in self.patterns
                   if fnmatchcase(alias, pattern.removeprefix("!"))]
        return bool(matches) and not any(p.startswith("!") for p in matches)


def _words(text: str) -> list[str]:
    result = []
    end = 0
    while end < len(text):
        while end < len(text) and text[end] in " \t":
            end += 1
        if end == len(text) or text[end] == "#":
            break
        match = _WORD.match(text, end)
        if match is None:
            raise ValueError("unsupported quoting")
        end = match.end()
        if end < len(text) and text[end] not in " \t":
            raise ValueError("unsupported quoting")
        result.append(match[1] if match[1] is not None else match[2])
    return result


def _address(value: str) -> str:
    if ":" in value or re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", value):
        if "%" in value:
            raise ValueError("unsupported IPv6 scope")
        return str(ip_address(value))
    if not _DNS.fullmatch(value):
        raise ValueError("invalid address")
    return value


def _port(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
        raise ValueError("invalid port")
    return int(value)


def _username(value: str) -> str:
    if not _USER.fullmatch(value):
        raise ValueError("invalid user")
    return value


def _key_path(value: str, home: str) -> str | None:
    if not value or len(value) > 4096 or any(char in value for char in "$%`"):
        return None
    if value.startswith("~/") and home.startswith("/"):
        value = home.rstrip("/") + value[1:]
    return value if value.startswith("/") else None


def _read_blocks(text: str, cancel: Event | None) -> tuple[list[_Block], dict[str, tuple[str, int]], list[Notice]]:
    blocks = [_Block("global", 0)]
    aliases: dict[str, tuple[str, int]] = {}
    notices = []
    pattern_count = 0
    exact_count = 0
    for line, raw in enumerate(text.split("\n"), 1):
        check_cancelled(cancel)
        if line > MAX_LINES or len(raw) > 8192:
            raise CatalogJsonError("ssh_config_size")
        raw = raw.lstrip(" \t")
        if not raw or raw.startswith("#"):
            continue
        match = _LINE.fullmatch(raw)
        if match is None:
            raise CatalogJsonError("ssh_config_syntax", row=line)
        keyword, value = match[1].lower(), match[2]
        block = blocks[-1]
        if keyword == "host":
            try:
                words = _words(value)
                if not words or any(not _PATTERN.fullmatch(p) for p in words):
                    raise ValueError("invalid Host patterns")
            except ValueError:
                raise CatalogJsonError("ssh_config_syntax", row=line) from None
            patterns = tuple(p.lower() for p in words)
            if any(set(p) & set("*?!") for p in patterns):
                notices.append(Notice("patterns", line))
                block = _Block("pattern", line, patterns)
                pattern_count += len(patterns)
                if pattern_count > MAX_PATTERNS:
                    raise CatalogJsonError("ssh_config_size")
            else:
                exact_count += len(patterns)
                if exact_count > MAX_EXACT_DECLARATIONS:
                    raise CatalogJsonError("ssh_config_size")
                block = _Block("exact", line, patterns)
                for name in words:
                    aliases.setdefault(name.lower(), (name, line))
                if len(aliases) > MAX_HOSTS:
                    raise CatalogJsonError("ssh_config_size")
            blocks.append(block)
        elif keyword == "match":
            notices.append(Notice("match", line))
            blocks.append(_Block("match", line))
        elif keyword in _IGNORED:
            notices.append(Notice("ignored", line, detail=keyword))
        elif keyword in _SCALARS or keyword in ("identityfile", "identitiesonly"):
            try:
                (argument,) = _words(value)
                if not argument:
                    raise ValueError("empty argument")
            except ValueError:
                block.problem = Notice("invalid_value", line)
                continue
            if keyword == "identityfile":
                if len(block.keys) < 2:
                    block.keys.setdefault(argument, line)
            elif keyword not in block.options:
                block.options[keyword] = (argument, line)
            elif block.options[keyword][0] != argument:
                notices.append(Notice("first_value", line))
        else:
            code = {"include": "include", "proxycommand": "proxy_command"}.get(keyword, "unsupported")
            block.problem = block.problem or Notice(code, line)
            notices.append(Notice(code, line))
    return blocks, aliases, notices


def _effective_host(alias: str, alias_line: int, blocks: list[_Block], username: str,
                    home: str, notices: list[Notice]) -> _EffectiveHost | None:
    values: dict[str, tuple[str, int]] = {}
    keys: dict[str, int] = {}
    for block in blocks:
        if block.problem:
            notices.append(replace(block.problem, alias=alias))
            return None
        if block.kind in ("pattern", "match"):
            if block.options or block.keys:
                notices.append(Notice("conditional_values", block.line, alias))
                return None
            continue
        for value, line in block.keys.items():
            if len(keys) == 2:
                break
            keys.setdefault(value, line)
        for name, (value, line) in block.options.items():
            if name not in values:
                values[name] = (value, line)
            elif values[name][0] != value:
                notices.append(Notice("first_value", line, alias))
    try:
        value, line = values.get("hostname", (alias, alias_line))
        host = _address(value)
        value, line = values.get("user", (username, alias_line))
        user = _username(value)
        value, line = values.get("port", (str(DEFAULT_PORT), alias_line))
        port = _port(value)
    except ValueError:
        notices.append(Notice("invalid_endpoint", line, alias))
        return None

    only, line = values.get("identitiesonly", ("no", alias_line))
    only = only.lower()
    if only not in ("yes", "no") or (only == "yes" and not keys):
        notices.append(Notice("unsupported_auth", line, alias))
        return None
    key_path = None
    key_issue: KeyIssue | None = None
    if len(keys) > 1:
        key_issue = "multiple_keys"
        notices.append(Notice(key_issue, max(keys.values()), alias))
    elif keys:
        (value, line), = keys.items()
        key_path = _key_path(value, home)
        if key_path is None:
            key_issue = "unsupported_key"
            notices.append(Notice(key_issue, line, alias))
    server = Server(alias, host, user, AuthMethod.KEY_FILE if keys else AuthMethod.PASSWORD,
                    port=port, key_path=key_path)
    proxy_jump, line = values.get("proxyjump", ("none", alias_line))
    return _EffectiveHost(server, proxy_jump, line, key_issue)


def _endpoint(server: Server) -> tuple[str, int]:
    return _address(server.host).lower(), server.port


def _hop_address(token: str) -> tuple[str, str | None, int | None]:
    match = _HOP.fullmatch(token)
    if not match:
        raise ValueError("invalid jump")
    host = match["host"]
    if host.startswith("["):
        host = host[1:-1]
        if ":" not in _address(host):
            raise ValueError("invalid bracketed IPv6")
    else:
        _address(host)
    user = _username(match["user"]) if match["user"] else None
    port = _port(match["port"]) if match["port"] else None
    return host, user, port


def parse_config(data: bytes, *, username: str, home: str,
                 cancel: Event | None = None) -> tuple[tuple[ConfigHost, ...], tuple[Notice, ...]]:
    check_cancelled(cancel)
    if len(data) > MAX_BYTES:
        raise CatalogJsonError("ssh_config_size")
    try:
        text = data.decode("utf-8").replace("\r\n", "\n")
    except UnicodeError:
        raise CatalogJsonError("ssh_config_encoding") from None
    if any(ord(ch) < 32 and ch not in "\t\n" or 127 <= ord(ch) < 160 for ch in text):
        raise CatalogJsonError("ssh_config_controls")
    blocks, aliases, notices = _read_blocks(text, cancel)
    exact = defaultdict(list)
    other = []
    for index, block in enumerate(blocks):
        if block.kind == "exact":
            for pattern in dict.fromkeys(block.patterns):
                exact[pattern].append((index, block))
        elif block.options or block.keys or block.problem:
            other.append((index, block))

    def effective(name: str, line: int):
        check_cancelled(cancel)
        matching = [item for item in other if item[1].affects(name.lower())]
        matching.extend(exact.get(name.lower(), ()))
        return _effective_host(name, line, [block for _, block in sorted(matching)],
                               username, home, notices)

    candidates = {key: effective(*alias) for key, alias in aliases.items()}
    literal_candidates = {}
    variants: dict[tuple[str, str, int], ConfigHost] = {}
    result = []
    names = {_normalize_name(name) for name, _ in aliases.values()}
    suffixes = {}
    for key, candidate in candidates.items():
        check_cancelled(cancel)
        if candidate is None:
            continue
        server, route = candidate.server, candidate.proxy_jump
        if route.lower() == "none":
            result.append(ConfigHost(server, key_issue=candidate.key_issue))
            continue
        route_parts = route.split(",", MAX_ROUTE_HOPS)
        if len(route_parts) > MAX_ROUTE_HOPS:
            notices.append(Notice("too_many_hops", candidate.proxy_jump_line, server.name))
            continue
        hops = []
        new_variants = {}
        endpoints = {_endpoint(server)}
        targets = {key}
        for token in route_parts:
            address = ""
            try:
                address, user, port = _hop_address(token)
            except ValueError:
                problem = "invalid_jump"
                break
            target = address.lower()
            if target in targets:
                problem = "repeated_jump"
                break
            if target in candidates:
                gateway = candidates[target]
            else:
                try:
                    ip_address(address)
                except ValueError:
                    problem = "missing_gateway"
                    break
                if target not in literal_candidates:
                    literal_candidates[target] = effective(address, candidate.proxy_jump_line)
                gateway = literal_candidates[target]
            if gateway is None:
                problem = "unavailable_gateway"
                break
            hop = gateway.server
            if gateway.proxy_jump.lower() != "none":
                problem = "nested_jump"
                break
            hop_user, hop_port = user or hop.username, port or hop.port
            endpoint = _endpoint(hop)[0], hop_port
            if endpoint in endpoints:
                problem = "repeated_jump"
                break
            endpoints.add(endpoint)
            targets.add(target)
            if target not in candidates or (hop_user, hop_port) != (hop.username, hop.port):
                variant_key = target, hop_user, hop_port
                variant = variants.get(variant_key)
                if variant is None:
                    label = f"{hop.name} ({hop_user}:{hop_port})"
                    variant = ConfigHost(
                        Server(label, hop.host, hop_user, hop.auth_method,
                               port=hop_port, key_path=hop.key_path),
                        generated=True, key_issue=gateway.key_issue)
                    new_variants[variant_key] = variant
                hop = variant.server
            hops.append(hop)
        else:
            for variant in new_variants.values():
                variant.server.name = _copy_name(variant.server.name, names, set(), suffixes)
            variants.update(new_variants)
            if len(variants) + len(candidates) > MAX_HOSTS:
                raise CatalogJsonError("ssh_config_size")
            result.append(ConfigHost(replace(server, hop_ids=tuple(h.id for h in hops)),
                                     tuple(h.name for h in hops), key_issue=candidate.key_issue))
            continue
        notices.append(Notice(problem, candidate.proxy_jump_line, server.name, address))
    result.extend(variants.values())
    return tuple(result), tuple(notices)


@dataclass(frozen=True)
class ConfigImport:
    source: Path = field(repr=False)
    source_stamp: tuple = field(repr=False)
    database_identity: tuple[int, int] = field(repr=False)
    database_stamp: bytes = field(repr=False)
    catalog: Catalog = field(repr=False)
    hosts: tuple[ConfigHost, ...]
    notices: tuple[Notice, ...]


@dataclass(frozen=True)
class HostConflict:
    alias: str
    code: str
    other_name: str = ""


@dataclass(frozen=True)
class GatewayDecision:
    gateway: Server = field(repr=False)
    owners: tuple[str, ...] = field(repr=False)
    can_add: bool
    existing: Server | None = field(repr=False)
    key_issue: KeyIssue | None


@dataclass(frozen=True)
class GatewayReuse:
    gateway: Server = field(repr=False)
    owners: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True)
class HostAddition:
    server: Server = field(repr=False)
    hop_names: tuple[str, ...] = field(repr=False)
    key_issue: KeyIssue | None


@dataclass(frozen=True)
class ConfigPreview:
    source: ConfigImport = field(repr=False)
    changes: Catalog = field(repr=False)
    conflicts: tuple[HostConflict, ...] = field(repr=False)
    dependencies: tuple[GatewayDecision, ...] = field(repr=False)
    reused: tuple[GatewayReuse, ...] = field(repr=False)
    additions: tuple[HostAddition, ...] = field(repr=False)
    skipped_hosts: tuple[str, ...] = field(repr=False)

    @property
    def skipped(self) -> int:
        return len(self.skipped_hosts)

    @property
    def deferred(self) -> int:
        return sum(item.server.needs_key for item in self.additions)


def read_config_import(storage: Storage, source: Path, cancel: Event | None = None, *,
                       username: str | None = None, home: str | None = None) -> ConfigImport:
    if username is None:
        username = os.environ.get("LOGNAME") or os.environ.get("USER", "")
    if home is None:
        home = os.environ.get("HOME", "")
    try:
        data, stamp = read_source(source, cancel, max_bytes=MAX_BYTES)
    except FileNotFoundError:
        raise CatalogJsonError("ssh_config_missing") from None
    except OSError:
        raise CatalogJsonError("ssh_config_unreadable") from None
    except CatalogJsonError as error:
        if error.code == "source_type":
            raise CatalogJsonError("ssh_config_type") from None
        if error.code == "size":
            raise CatalogJsonError("ssh_config_size") from None
        raise
    hosts, notices = parse_config(data, username=username, home=home, cancel=cancel)
    catalog, identity, db_stamp = capture_import_catalog(storage)
    check_cancelled(cancel)
    return ConfigImport(source, stamp, identity, db_stamp, catalog, hosts, notices)


def _catalog_endpoint(server: Server) -> tuple[str, int]:
    try:
        return _endpoint(server)
    except ValueError:
        return server.host.lower(), server.port


def _configuration(server: Server) -> tuple:
    return _catalog_endpoint(server), server.username, server.auth_method, server.key_path


def plan_config_import(source: ConfigImport, selected: frozenset[str], *,
                       folder_id: str | None = None, policy: Literal["skip", "copy"] = "skip",
                       use_keys: bool = False, reuse: frozenset[str] = frozenset(),
                       cancel: Event | None = None) -> ConfigPreview:
    check_cancelled(cancel)
    if policy not in ("skip", "copy"):
        raise ValueError("Invalid SSH config import policy")
    catalog = source.catalog
    if folder_id is not None and not any(f.id == folder_id for f in catalog.folders):
        raise CatalogJsonError("stale_database")
    incoming = {item.server.id: replace(item.server, folder_id=folder_id,
                                       key_path=item.server.key_path if use_keys else None)
                for item in source.hosts}
    if not selected <= incoming.keys() or not reuse <= incoming.keys():
        raise ValueError("Invalid SSH config selection")

    by_name = defaultdict(list)
    by_endpoint = {}
    occupied = {folder.id for folder in catalog.folders}
    for server in catalog.servers:
        check_cancelled(cancel)
        by_name[_normalize_name(server.name)].append(server)
        by_endpoint.setdefault(_catalog_endpoint(server), server)
        occupied.add(server.id)

    def matches(server):
        return by_name.get(_normalize_name(server.name), ())

    compatible = {}
    for server in incoming.values():
        local = matches(server)
        if (len(local) == 1 and not local[0].hop_ids and not server.hop_ids
                and not server.needs_key and _configuration(local[0]) == _configuration(server)):
            compatible[server.id] = local[0]

    names = set(by_name)
    reserved_names = {_normalize_name(s.name) for s in incoming.values()}
    suffixes = {}
    changes = {}
    skipped = []
    conflicts = []
    for server_id, server in incoming.items():
        check_cancelled(cancel)
        if server_id not in selected:
            continue
        local = matches(server)
        if local:
            if len(local) > 1:
                code = "ambiguous_local"
            else:
                old = local[0]
                expected_hops = tuple(compatible[h].id if h in compatible else None
                                      for h in server.hop_ids)
                if _catalog_endpoint(old)[0] != _catalog_endpoint(server)[0]:
                    code = "changed_address"
                elif old.port != server.port:
                    code = "changed_port"
                elif old.username != server.username:
                    code = "changed_user"
                elif (old.auth_method, old.key_path) != (server.auth_method, server.key_path):
                    code = "changed_auth"
                elif old.hop_ids != expected_hops:
                    code = "changed_route"
                elif server.needs_key:
                    code = "deferred_match"
                else:
                    code = "equivalent"
            conflicts.append(HostConflict(server.name, code))
            if policy == "skip":
                skipped.append(server.name)
                continue
        elif (same_endpoint := by_endpoint.get(_catalog_endpoint(server))) is not None:
            conflicts.append(HostConflict(server.name, "other_alias", same_endpoint.name))
        name = _copy_name(server.name, names, reserved_names, suffixes)
        if name != server.name:
            conflicts.append(HostConflict(server.name, "copy_name", name))
        while server.id in occupied:
            server = replace(server, id=uuid4().hex)
        occupied.add(server.id)
        changes[server_id] = replace(server, name=name)

    key_issues = {item.server.id: item.key_issue for item in source.hosts}
    pending_owners = defaultdict(list)
    reused_owners = defaultdict(list)
    additions = []
    for server_id, server in changes.items():
        check_cancelled(cancel)
        mapped_hops = []
        hop_names = []
        for hop_id in server.hop_ids:
            if hop_id in changes:
                hop = changes[hop_id]
            elif hop_id in reuse and hop_id in compatible:
                hop = compatible[hop_id]
                reused_owners[hop_id].append(server.name)
            else:
                hop = incoming[hop_id]
                pending_owners[hop_id].append(server.name)
            mapped_hops.append(hop.id)
            hop_names.append(hop.name)
        server = replace(server, hop_ids=tuple(mapped_hops))
        changes[server_id] = server
        additions.append(HostAddition(server, tuple(hop_names), key_issues[server_id]))

    dependencies = tuple(GatewayDecision(
        incoming[hop_id], tuple(owners), policy == "copy" or not matches(incoming[hop_id]),
        compatible.get(hop_id), key_issues[hop_id])
        for hop_id, owners in pending_owners.items())
    reused = tuple(GatewayReuse(compatible[hop_id], tuple(owners))
                   for hop_id, owners in reused_owners.items())
    plan = Catalog((), tuple(changes.values()) if not dependencies else (), ())
    if plan.servers:
        _validate_catalog(_result(catalog, plan))
    import logging
    logging.getLogger(__name__).debug(
        "OpenSSH import preview policy=%s selected=%d skipped=%d conflicts=%d",
        policy, len(additions), len(skipped), len(conflicts))
    return ConfigPreview(source, plan, tuple(conflicts), dependencies, reused,
                         tuple(additions), tuple(skipped))


@catalog_operation("OpenSSH import")
def apply_config_import(storage: Storage, preview: ConfigPreview, *,
                        cancel: Event | None = None) -> Path | None:
    if preview.dependencies:
        raise CatalogJsonError("ssh_config_dependencies")
    source = preview.source
    return apply_catalog_changes(
        storage, preview.changes, source=source.source, source_stamp=source.source_stamp,
        database_identity=source.database_identity, database_stamp=source.database_stamp,
        max_bytes=MAX_BYTES, cancel=cancel)
