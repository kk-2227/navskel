import hashlib
import logging
import time
from functools import wraps
import json
import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field, replace
from itertools import chain, islice
from pathlib import Path
from threading import Event
from typing import Literal
from uuid import uuid4

from navskel.catalog_ops import _normalize_name
from navskel.catalog_tree import build_catalog_data
from navskel.models import (
    MAX_TUNNEL_PROFILES_PER_SERVER, AddressFamily, AuthMethod, ConnectionPlan,
    Folder, Server, TunnelKind, TunnelProfile, TunnelRule, ValidationError,
    validate_route_graph,
)
from navskel.storage import Storage

FORMAT_VERSION = 1
MAX_BYTES = 16 * 1024 * 1024
MAX_DEPTH = 32
MAX_CONTAINERS = 250_000

_FOLDER = ("id", "name", "parent_id")
_SERVER = ("id", "name", "host", "port", "username", "auth_method")
_SERVER_OPTIONAL = ("folder_id", "note", "color", "initial_sftp_path", "environment",
                    "favorite", "hop_ids", "key_path")
_PROFILE = ("id", "server_id", "name", "rules")
_RULE = ("kind", "family", "bind_address", "bind_port")
_RULE_OPTIONAL = ("id", "target_host", "target_port")
_ROOT = ("version", "folders", "servers", "tunnel_profiles")
_JSON_TOKENS = re.compile(r'[^"\\\[\]{}]+|\\[\s\S]|["\[\]{}\\]')
_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,39}")
ExternalPolicy = Literal["keep_disabled", "skip"]
ConflictPolicy = Literal["skip", "copy", "replace"]


class CatalogJsonError(ValueError):
    def __init__(self, code: str, section: str = "", row: int = 0, *, field_name: str = "", records: tuple[str, ...] = ()):
        super().__init__(code)
        self.code = code
        self.section = section
        self.row = row
        self.field_name = field_name
        self.records = records


def check_cancelled(cancel: Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise CatalogJsonError("cancelled")


@dataclass(frozen=True)
class Catalog:
    folders: tuple[Folder, ...]
    servers: tuple[Server, ...]
    profiles: tuple[TunnelProfile, ...]


@dataclass(frozen=True)
class Conflict:
    section: str
    source_id: str
    destination_id: str
    source_name: str
    destination_name: str


@dataclass(frozen=True)
class KeyPath:
    server_id: str
    label: str
    supplied_path: str | None = field(repr=False)


@dataclass(frozen=True)
class PreviewCount:
    section: str
    found: int
    added: int
    skipped: int
    updated: int
    conflicts: int = 0


@dataclass(frozen=True)
class ImportPreview:
    source: Path = field(repr=False)
    source_stamp: tuple = field(repr=False)
    database_stamp: bytes = field(repr=False)
    database_identity: tuple[int, int] = field(repr=False)
    payload: bytes = field(repr=False)
    folder_count: int
    server_count: int
    route_count: int
    profile_count: int
    rule_count: int
    record_examples: tuple[tuple[str, str], ...]
    conflicts: tuple[Conflict, ...]
    unknown_fields: tuple[tuple[str, int], ...]
    unknown_names: tuple[tuple[str, tuple[str, ...]], ...]
    key_paths: tuple[KeyPath, ...]
    external_profiles: tuple[str, ...]
    counts: tuple[PreviewCount, ...]
    replacements: tuple[tuple[str, str], ...]
    removed_route_names: tuple[str, ...]
    update_ids: tuple[frozenset[str], frozenset[str], frozenset[str]]
    missing_keys: int
    policy: ConflictPolicy
    external_policy: ExternalPolicy | None
    blocked: CatalogJsonError | None = None


def _encode(document: dict, *, pretty: bool = False) -> bytes:
    try:
        result = json.dumps(document, ensure_ascii=False,
                            indent=2 if pretty else None, allow_nan=False)
        return (result + "\n").encode("utf-8")
    except (UnicodeError, ValueError):
        raise CatalogJsonError("encoding") from None


def _pairs(pairs: list) -> dict:
    value = {}
    for key, item in pairs:
        if key in value:
            raise CatalogJsonError("duplicate_key")
        value[key] = item
    return value


def _reject_constant(_value: str):
    raise CatalogJsonError("malformed")


def _check_json_budget(value: str) -> None:
    depth = containers = 0
    in_string = False
    for match in _JSON_TOKENS.finditer(value):
        if match.end() - match.start() != 1:
            continue
        token = value[match.start()]
        if token == '"':
            in_string = not in_string
        elif not in_string:
            if token in "[{":
                depth += 1
                containers += 1
                if depth > MAX_DEPTH or containers > MAX_CONTAINERS:
                    raise CatalogJsonError("complexity")
            elif token in "]}":
                depth -= 1
                if depth < 0:
                    raise CatalogJsonError("malformed")


def _load(data: bytes):
    if len(data) > MAX_BYTES:
        raise CatalogJsonError("size")
    try:
        string = data.decode("utf-8")
        _check_json_budget(string)
        return json.loads(string, object_pairs_hook=_pairs, parse_constant=_reject_constant)
    except CatalogJsonError:
        raise
    except UnicodeError:
        raise CatalogJsonError("encoding") from None
    except (ValueError, RecursionError):
        raise CatalogJsonError("malformed") from None


def _fields(value, required: tuple, optional: tuple, unknown: Counter, names: dict,
            section: str, row: int = 0) -> dict:
    if not isinstance(value, dict) or any(key not in value for key in required):
        raise CatalogJsonError("fields", section, row)
    keys = (*required, *optional)
    count = len(value) - sum(key in value for key in keys)
    if count:
        unknown[section] += count
        known = set(keys)
        examples = names.setdefault(section, set())
        for key in value:
            if len(examples) >= 12:
                break
            if key not in known and _FIELD_NAME.fullmatch(key):
                examples.add(key)
    return {key: value[key] for key in keys if key in value}


def _array(value) -> list:
    if not isinstance(value, list):
        raise ValueError("Expected array")
    return value


def _id(value) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("Invalid catalog identifier")
    return value


def _unique(values, section: str) -> dict:
    indexed = {}
    for row, value in enumerate(values, 1):
        if "\x00" in value.id:
            raise CatalogJsonError("invalid_value", section, row)
        if value.id in indexed:
            raise CatalogJsonError("duplicate_id", section, row)
        indexed[value.id] = value
    return indexed


def _folder_order(folders: dict[str, Folder]) -> tuple[Folder, ...]:
    children = defaultdict(list)
    for row, folder in enumerate(folders.values(), 1):
        if folder.parent_id is not None and folder.parent_id not in folders:
            raise CatalogJsonError("missing_reference", "folders", row)
        children[folder.parent_id].append(folder)
    ready = deque(children[None])
    result = []
    while ready:
        folder = ready.popleft()
        result.append(folder)
        ready.extend(children[folder.id])
    if len(result) != len(folders):
        reached = {folder.id for folder in result}
        row = next(index for index, folder_id in enumerate(folders, 1)
                   if folder_id not in reached)
        raise CatalogJsonError("folder_cycle", "folders", row)
    return tuple(result)


def _validate_catalog(catalog: Catalog) -> tuple[Folder, ...]:
    folders = _unique(catalog.folders, "folders")
    order = _folder_order(folders)
    servers = _unique(catalog.servers, "servers")
    _unique(catalog.profiles, "tunnel_profiles")
    _unique((r for p in catalog.profiles for r in p.rules), "rules")
    routes = {server.id: server.hop_ids for server in catalog.servers}
    try:
        validate_route_graph(routes, servers)
    except ValidationError as error:
        server_id = error.params.get("owner", error.params.get("node"))
        row = next((index for index, server in enumerate(catalog.servers, 1)
                    if server.id == server_id), 0)
        raise CatalogJsonError(error.code, "servers", row) from None
    profiles = defaultdict(list)
    for row, profile in enumerate(catalog.profiles, 1):
        if profile.server_id not in servers:
            raise CatalogJsonError("missing_reference", "tunnel_profiles", row)
        profiles[profile.server_id].append(profile)
        if len(profiles[profile.server_id]) > MAX_TUNNEL_PROFILES_PER_SERVER:
            raise CatalogJsonError("profile_limit", "tunnel_profiles", row)
    snapshots = {}
    for row, server in enumerate(catalog.servers, 1):
        if server.folder_id is not None and server.folder_id not in folders:
            raise CatalogJsonError("missing_reference", "servers", row)
        if not server.needs_key:
            snapshots[server.id] = replace(server, hop_ids=()).snapshot()
    for server in catalog.servers:
        if server.id not in snapshots or any(hop not in snapshots for hop in server.hop_ids):
            continue
        ConnectionPlan(
            target=snapshots[server.id],
            hops=tuple(snapshots[hop] for hop in routes[server.id]),
            tunnels=tuple(profiles[server.id]))
    return order


def _parse(document) -> tuple[Catalog, Counter, dict, dict]:
    unknown = Counter()
    names = {}
    if isinstance(document, dict) and "version" in document and (
            type(document["version"]) is not int or document["version"] != FORMAT_VERSION):
        raise CatalogJsonError("version")
    root = _fields(document, _ROOT, (), unknown, names, "root")
    folders, servers, profiles = [], [], []
    supplied_paths = {}
    for section, required, optional in (
        ("folders", _FOLDER[:2], _FOLDER[2:]),
        ("servers", _SERVER, _SERVER_OPTIONAL),
        ("tunnel_profiles", _PROFILE, ()),
    ):
        if not isinstance(root[section], list):
            raise CatalogJsonError("fields", section)
        for row, record in enumerate(root[section], 1):
            values = _fields(record, required, optional, unknown, names, section, row)
            try:
                _id(values["id"])
                if section == "folders":
                    if values.get("parent_id") is not None:
                        _id(values["parent_id"])
                    folders.append(Folder(**values))
                elif section == "servers":
                    if values.get("folder_id") is not None:
                        _id(values["folder_id"])
                    values["hop_ids"] = tuple(_id(h) for h in _array(values.get("hop_ids", [])))
                    values["auth_method"] = AuthMethod(values["auth_method"])
                    supplied = values.pop("key_path", None)
                    if supplied is not None and not isinstance(supplied, str):
                        raise ValueError("Invalid key path")
                    if values["auth_method"] is AuthMethod.KEY_FILE:
                        if supplied is not None:
                            supplied.encode("utf-8")
                        supplied_paths[values["id"]] = supplied
                        values["key_path"] = supplied
                    servers.append(Server(**values))
                else:
                    _id(values["server_id"])
                    rules = []
                    for rule in _array(values.pop("rules")):
                        rule_values = _fields(rule, _RULE, _RULE_OPTIONAL, unknown, names, "rules", row)
                        if "id" in rule_values:
                            _id(rule_values["id"])
                        rule_values["kind"] = TunnelKind(rule_values["kind"])
                        rule_values["family"] = AddressFamily(rule_values["family"])
                        rules.append(TunnelRule(**rule_values))
                    profile = TunnelProfile(**values, rules=tuple(rules),
                                            allow_inactive_external=True)
                    profiles.append(profile)
            except CatalogJsonError:
                raise
            except ValidationError as error:
                if error.code == "nul_character":
                    raise CatalogJsonError(error.code, section, row,
                                           field_name=error.params["field"]) from None
                raise CatalogJsonError("invalid_value", section, row) from None
            except (TypeError, ValueError):
                raise CatalogJsonError("invalid_value", section, row) from None
    return Catalog(tuple(folders), tuple(servers), tuple(profiles)), unknown, names, supplied_paths


def _has_external_bind(profile: TunnelProfile) -> bool:
    return any(not rule.is_loopback for rule in profile.rules)


def _document(catalog: Catalog, *, include_key_paths: bool = False,
              local_flags: bool = False) -> dict:
    servers = []
    for server in catalog.servers:
        row = {key: getattr(server, key) for key in (*_SERVER, *_SERVER_OPTIONAL)
               if key != "key_path"}
        row["auth_method"] = server.auth_method.value
        if include_key_paths and server.auth_method is AuthMethod.KEY_FILE:
            row["key_path"] = server.key_path
        servers.append(row)
    profiles = []
    for profile in catalog.profiles:
        row = {key: getattr(profile, key) for key in _PROFILE if key != "rules"}
        row["rules"] = []
        for rule in profile.rules:
            item = {key: getattr(rule, key) for key in (*_RULE, *_RULE_OPTIONAL)}
            item.update(kind=rule.kind.value, family=rule.family.value)
            row["rules"].append(item)
        if local_flags:
            row.update(autostart=profile.autostart, external_bind_approved=profile.external_bind_approved)
        profiles.append(row)
    return {
        "version": FORMAT_VERSION,
        "folders": [{key: getattr(folder, key) for key in _FOLDER} for folder in catalog.folders],
        "servers": servers,
        "tunnel_profiles": profiles,
    }


def _snapshot(storage: Storage) -> Catalog:
    folders, servers, profiles = storage.catalog_snapshot()
    return Catalog(tuple(folders), tuple(servers), tuple(profiles))


def _database_stamp(catalog: Catalog) -> bytes:
    return hashlib.sha256(_encode(_document(catalog, include_key_paths=True,
                                           local_flags=True))).digest()


_LOG = logging.getLogger(__name__)


def catalog_operation(operation: str):
    """Report only the fixed operation name and outcome, never the document."""
    def decorate(function):
        @wraps(function)
        def run(*args, **kwargs):
            started = time.monotonic()
            _LOG.debug("Catalog %s started", operation)
            try:
                result = function(*args, **kwargs)
            except Exception as exc:
                cancelled = isinstance(exc, CatalogJsonError) and exc.code == "cancelled"
                _LOG.log(logging.INFO if cancelled else logging.ERROR,
                         "Catalog %s result=%s elapsed_ms=%.1f", operation,
                         "cancelled" if cancelled else type(exc).__name__,
                         (time.monotonic() - started) * 1000)
                raise
            _LOG.log(logging.WARNING if result is False else logging.INFO,
                     "Catalog %s result=%s elapsed_ms=%.1f", operation,
                     "published_with_warning" if result is False else "completed",
                     (time.monotonic() - started) * 1000)
            return result
        return run
    return decorate


@catalog_operation("JSON serialization")
def export_catalog(storage: Storage, *, include_key_paths: bool = False) -> bytes:
    catalog = _snapshot(storage)
    _validate_catalog(catalog)
    data = _encode(_document(catalog, include_key_paths=include_key_paths), pretty=True)
    if len(data) > MAX_BYTES:
        raise CatalogJsonError("size")
    _check_json_budget(data.decode("utf-8"))
    _LOG.debug("JSON export folders=%d servers=%d profiles=%d bytes=%d",
               len(catalog.folders), len(catalog.servers), len(catalog.profiles), len(data))
    return data


def _id_remap(incoming, occupied: set[str], section: str, conflicts: list[Conflict],
              *, reserve=(), fixed=None) -> dict[str, str]:
    reserved = occupied | {value.id for value in incoming} | set(reserve)
    result = {}
    for value in incoming:
        replacement_id = value.id
        if value.id in occupied:
            replacement_id = (fixed or {}).get((section, value.id), uuid4().hex)
            while replacement_id in reserved:
                replacement_id = uuid4().hex
            reserved.add(replacement_id)
            name = getattr(value, "name", "")
            conflicts.append(Conflict(section, value.id, replacement_id, name, name))
        result[value.id] = replacement_id
    return result


def _copy_name(name: str, occupied: set[str], reserved: set[str], suffixes: dict) -> str:
    candidate = name
    normalized = _normalize_name(name)
    if normalized in occupied:
        suffix = suffixes.get(normalized, 2)
        candidate = f"{name} ({suffix})"
        while _normalize_name(candidate) in occupied or _normalize_name(candidate) in reserved:
            suffix += 1
            candidate = f"{name} ({suffix})"
        suffixes[normalized] = suffix + 1
    occupied.add(_normalize_name(candidate))
    return candidate


def _merge_plan(incoming: Catalog, existing: Catalog,
                folder_order: tuple[Folder, ...], fixed=None) -> tuple[Catalog, tuple[Conflict, ...], dict]:
    conflicts = []
    occupied = {value.id for value in (*existing.folders, *existing.servers)}
    folder_ids = _id_remap(incoming.folders, occupied, "folders", conflicts,
                           reserve=(s.id for s in incoming.servers), fixed=fixed)
    server_ids = _id_remap(incoming.servers, occupied | set(folder_ids.values()),
                           "servers", conflicts, fixed=fixed)
    profile_ids = _id_remap(incoming.profiles, {p.id for p in existing.profiles},
                            "tunnel_profiles", conflicts, fixed=fixed)
    rule_ids = _id_remap(
        tuple(r for p in incoming.profiles for r in p.rules),
        {r.id for p in existing.profiles for r in p.rules}, "rules", conflicts, fixed=fixed)
    folder_names, reserved_folders = defaultdict(set), defaultdict(set)
    folder_suffixes = defaultdict(dict)
    for folder in existing.folders:
        folder_names[folder.parent_id].add(_normalize_name(folder.name))
    for folder in incoming.folders:
        reserved_folders[folder.parent_id].add(_normalize_name(folder.name))
    folders = []
    for folder in folder_order:
        parent = folder_ids.get(folder.parent_id)
        name = _copy_name(folder.name, folder_names[parent], reserved_folders[folder.parent_id],
                          folder_suffixes[parent])
        if name != folder.name:
            conflicts.append(Conflict("folders", folder.id, folder_ids[folder.id], folder.name, name))
        folders.append(replace(folder, id=folder_ids[folder.id], name=name, parent_id=parent))
    server_names = {_normalize_name(s.name) for s in existing.servers}
    reserved_servers = {_normalize_name(s.name) for s in incoming.servers}
    server_suffixes = {}
    servers = []
    for server in incoming.servers:
        name = _copy_name(server.name, server_names, reserved_servers, server_suffixes)
        if name != server.name:
            conflicts.append(Conflict("servers", server.id, server_ids[server.id], server.name, name))
        servers.append(replace(server, id=server_ids[server.id], name=name,
                               folder_id=folder_ids.get(server.folder_id),
                               hop_ids=tuple(server_ids[hop] for hop in server.hop_ids)))
    profiles = tuple(replace(p, id=profile_ids[p.id], server_id=server_ids[p.server_id],
                             allow_inactive_external=True,
                             rules=tuple(replace(r, id=rule_ids[r.id]) for r in p.rules))
                     for p in incoming.profiles)
    unique = {(entry.section, entry.source_id): entry for entry in conflicts}
    return Catalog(tuple(folders), tuple(servers), profiles), tuple(unique.values()), server_ids


def _database_identity(storage: Storage) -> tuple[int, int]:
    try:
        info = storage.path.stat()
    except OSError:
        raise CatalogJsonError("stale_database") from None
    return info.st_dev, info.st_ino


def _scope(server: Server) -> tuple:
    return server.host, server.port, server.username, server.auth_method, server.hop_ids


def _result(existing: Catalog, changes: Catalog) -> Catalog:
    def combine(local, imported):
        return tuple(({r.id: r for r in local} | {r.id: r for r in imported}).values())
    return Catalog(combine(existing.folders, changes.folders),
                   combine(existing.servers, changes.servers),
                   combine(existing.profiles, changes.profiles))


def _plan_matches(incoming: Catalog, existing: Catalog, policy: ConflictPolicy,
                  order: tuple[Folder, ...], cancel: Event | None) -> Catalog:
    old_folders = {f.id: f for f in existing.folders}
    old_servers = {s.id: s for s in existing.servers}
    old_profiles = {p.id: p for p in existing.profiles}
    old_rule_owners = {r.id: p.id for p in existing.profiles for r in p.rules}
    folder_names = {(f.parent_id, _normalize_name(f.name)): f.id for f in existing.folders}
    server_names = {_normalize_name(s.name): s.id for s in existing.servers}
    profile_names = {(p.server_id, _normalize_name(p.name)): p.id for p in existing.profiles}
    folders, servers, profiles = [], [], []
    safe_folders, safe_servers = set(), set()
    updating = policy == "replace"

    def can_apply(value, old, name_owner, wrong_kind=False):
        if wrong_kind or name_owner not in (None, value.id):
            if updating:
                raise CatalogJsonError("ambiguous_match", records=(value.name,))
            return False
        return old is None or updating

    def require(reference, safe, record, code):
        if reference is not None and reference not in safe:
            raise CatalogJsonError(code, records=(record.name,))

    for folder in order:
        check_cancelled(cancel)
        old = old_folders.get(folder.id)
        key = folder.parent_id, _normalize_name(folder.name)
        if can_apply(folder, old, folder_names.get(key), folder.id in old_servers):
            require(folder.parent_id, safe_folders, folder, "ambiguous_folder")
            folders.append(folder)
            folder_names[key] = folder.id
            safe_folders.add(folder.id)
        elif old is not None and old.parent_id == folder.parent_id and (
                folder.parent_id is None or folder.parent_id in safe_folders):
            safe_folders.add(folder.id)

    source_folder_ids = {folder.id for folder in incoming.folders}
    if source_folder_ids.intersection(server.id for server in incoming.servers):
        raise CatalogJsonError("ambiguous_identifier", records=tuple(
            server.name for server in incoming.servers if server.id in source_folder_ids))
    position = {server.id: i for i, server in enumerate(incoming.servers)}
    for server in sorted(incoming.servers, key=lambda row: bool(row.hop_ids)):
        check_cancelled(cancel)
        old = old_servers.get(server.id)
        key = _normalize_name(server.name)
        if can_apply(server, old, server_names.get(key), server.id in old_folders):
            require(server.folder_id, safe_folders, server, "ambiguous_folder")
            for hop in server.hop_ids:
                require(hop, safe_servers, server, "ambiguous_gateway")
            servers.append(server)
            server_names[key] = server.id
            safe_servers.add(server.id)
        elif old is not None and _scope(old) == _scope(server) and (
                all(hop in safe_servers for hop in server.hop_ids)):
            safe_servers.add(server.id)
    servers.sort(key=lambda server: position[server.id])

    for profile in incoming.profiles:
        check_cancelled(cancel)
        old = old_profiles.get(profile.id)
        key = profile.server_id, _normalize_name(profile.name)
        if not can_apply(profile, old, profile_names.get(key)):
            continue
        require(profile.server_id, safe_servers, profile, "ambiguous_server")
        if old is not None and old.server_id != profile.server_id:
            raise CatalogJsonError("ambiguous_match", records=(profile.name,))
        rules = tuple(replace(rule, id=uuid4().hex)
                      if old_rule_owners.get(rule.id) not in (None, profile.id) else rule
                      for rule in profile.rules)
        profiles.append(replace(profile, rules=rules, allow_inactive_external=True))
        profile_names[key] = profile.id

    return Catalog(tuple(folders), tuple(servers), tuple(profiles))


def _validate_replacement(existing: Catalog, plan: Catalog) -> None:
    by_id = {server.id: server for server in existing.servers}
    changed = {server.id for server in plan.servers if server.id in by_id
               and _scope(server) != _scope(by_id[server.id])}
    dependents = tuple(server.name for server in existing.servers
                       if changed.intersection(server.hop_ids))
    if dependents:
        raise CatalogJsonError("gateway_in_use", records=dependents)
    updated_profiles = {profile.id for profile in plan.profiles}
    affected = tuple(profile.name for profile in existing.profiles
                     if profile.server_id in changed and profile.id not in updated_profiles)
    if affected:
        raise CatalogJsonError("server_has_local_profiles", records=affected)


def capture_import_catalog(storage: Storage) -> tuple[Catalog, tuple[int, int], bytes]:
    identity = _database_identity(storage)
    existing = _snapshot(storage)
    stamp = _database_stamp(existing)
    if _database_identity(storage) != identity:
        raise CatalogJsonError("stale_database")
    return existing, identity, stamp


def preview_import(storage: Storage, source: Path, cancel: Event | None = None, *,
                   policy: ConflictPolicy = "skip", accept_key_paths: bool = False,
                   local_key_paths: dict[str, str] | None = None,
                   external_policy: ExternalPolicy | None = None,
                   previous: ImportPreview | None = None) -> ImportPreview:
    from navskel.catalog_json_files import read_source

    if policy not in ("skip", "copy", "replace"):
        raise ValueError("Invalid import conflict policy")
    if external_policy not in (None, "keep_disabled", "skip"):
        raise ValueError("Invalid external bind policy")
    data, stamp = read_source(source, cancel)
    if previous is not None and stamp != previous.source_stamp:
        raise CatalogJsonError("stale_source")
    incoming, unknown, unknown_names, supplied = _parse(_load(data))
    folder_order = _validate_catalog(incoming)
    try:
        build_catalog_data(incoming.folders, incoming.servers)
    except RecursionError:
        raise CatalogJsonError("folder_depth", "folders") from None
    check_cancelled(cancel)
    existing, identity, database_stamp = capture_import_catalog(storage)
    if previous is not None and (previous.database_identity != identity
                                 or previous.database_stamp != database_stamp):
        raise CatalogJsonError("stale_database")

    if previous is not None and policy == previous.policy == "copy" and previous.conflicts:
        fixed = {(c.section, c.source_id): c.destination_id for c in previous.conflicts}
    else:
        fixed = {}
    copied, conflicts, server_ids = _merge_plan(incoming, existing, folder_order, fixed)
    local_profile_ids = {p.id for p in existing.profiles}
    local_profile_names = {(p.server_id, _normalize_name(p.name)) for p in existing.profiles}
    conflicts += tuple(Conflict("tunnel_profiles", p.id, p.id, p.name, p.name)
                       for p in incoming.profiles if p.id not in local_profile_ids
                       and (p.server_id, _normalize_name(p.name)) in local_profile_names)
    if policy != "copy":
        conflicts = tuple(replace(c, destination_id=c.source_id, destination_name=c.source_name)
                          for c in conflicts)
        server_ids = {server.id: server.id for server in incoming.servers}
    source_ids = {destination: original for original, destination in server_ids.items()}
    old_servers = {server.id: server for server in existing.servers}
    blocked = None
    paths = []
    external_profiles = ()
    try:
        plan = (copied if policy == "copy" else
                _plan_matches(incoming, existing, policy, folder_order, cancel))
        changed_servers = []
        for server in plan.servers:
            old = old_servers.get(server.id)
            source_id = source_ids[server.id]
            if server.auth_method is AuthMethod.KEY_FILE:
                incoming_path = supplied.get(source_id)
                paths.append(KeyPath(source_id, server.name, incoming_path))
                path = (local_key_paths or {}).get(source_id)
                if path is None and accept_key_paths:
                    path = incoming_path
                if path is None and policy == "replace" and old and _scope(old) == _scope(server):
                    path = old.key_path
                server = replace(server, key_path=path)
            changed_servers.append(server)
        external_profiles = tuple(profile.name for profile in plan.profiles if _has_external_bind(profile))
        plan = replace(plan, servers=tuple(changed_servers),
                       profiles=tuple(profile for profile in plan.profiles
                                      if external_policy != "skip" or not _has_external_bind(profile)))
        if policy == "replace":
            _validate_replacement(existing, plan)
        _validate_catalog(_result(existing, plan))
    except CatalogJsonError as error:
        if error.code == "cancelled":
            raise
        blocked = error
        plan = Catalog((), (), ())
    check_cancelled(cancel)

    update_ids = tuple(frozenset(r.id for r in changed) & {v.id for v in local}
                       for local, changed in ((existing.folders, plan.folders),
                                              (existing.servers, plan.servers),
                                              (existing.profiles, plan.profiles)))
    counts = tuple(PreviewCount(section, len(original), len(changed) - len(updates),
                                len(original) - len(changed), len(updates))
                   for section, original, changed, updates in zip(
                       ("folders", "servers", "tunnel_profiles"),
                       (incoming.folders, incoming.servers, incoming.profiles),
                       (plan.folders, plan.servers, plan.profiles), update_ids))
    conflict_counts = Counter(section for section, _sid in {
        (conflict.section, conflict.source_id) for conflict in conflicts})
    counts = tuple(replace(count, conflicts=conflict_counts[count.section]) for count in counts)
    previous_routes = {s.id for s in existing.servers if s.hop_ids}
    changed_routes = [s for s in plan.servers if s.hop_ids or
                      (s.id in update_ids[1] and s.id in previous_routes)]
    removed_routes = {s.id for s in changed_routes if not s.hop_ids}
    found_routes = sum(bool(server.hop_ids) for server in incoming.servers)
    route_updates = sum(s.id in update_ids[1] for s in changed_routes)
    route_adds = len(changed_routes) - route_updates
    conflict_servers = {conflict.source_id for conflict in conflicts if conflict.section == "servers"}
    counts = (*counts, PreviewCount("routes", found_routes, route_adds,
                                    max(0, found_routes - len(changed_routes)), route_updates,
                                    sum(s.id in conflict_servers and bool(s.hop_ids)
                                        for s in incoming.servers)))
    replacements = []
    removed_route_names = []
    for section, local, rows, ids in zip(("folders", "servers", "tunnel_profiles"),
                                         (existing.folders, existing.servers, existing.profiles),
                                         (plan.folders, plan.servers, plan.profiles), update_ids):
        names = {row.id: row.name for row in local if row.id in ids}
        for row in rows:
            if row.id in names:
                name = names[row.id]
                label = name if name == row.name else f"{name} → {row.name}"
                replacements.append((section, label))
                if section == "servers" and row.id in removed_routes:
                    removed_route_names.append(label)
    return ImportPreview(
        source=source, source_stamp=stamp, database_stamp=database_stamp,
        database_identity=identity, payload=_encode(_document(plan, include_key_paths=True)),
        folder_count=len(incoming.folders), server_count=len(incoming.servers),
        route_count=found_routes, profile_count=len(incoming.profiles),
        rule_count=sum(len(p.rules) for p in incoming.profiles),
        record_examples=tuple(islice(chain(
            (("folders", folder.name) for folder in plan.folders),
            (("servers", server.name) for server in plan.servers),
            (("tunnel_profiles", profile.name) for profile in plan.profiles),
        ), 24)),
        conflicts=conflicts, unknown_fields=tuple(unknown.items()),
        unknown_names=tuple((section, tuple(sorted(names))) for section, names in unknown_names.items()),
        key_paths=tuple(paths), external_profiles=external_profiles, counts=counts,
        replacements=tuple(replacements), removed_route_names=tuple(removed_route_names),
        update_ids=update_ids,
        missing_keys=sum(server.needs_key for server in plan.servers), policy=policy,
        external_policy=external_policy, blocked=blocked)


@catalog_operation("JSON import")
def apply_import(storage: Storage, preview: ImportPreview, *,
                 replace_confirmed: bool = False, cancel: Event | None = None) -> Path | None:
    _LOG.info("JSON import policy=%s selected=%d skipped=%d conflicts=%d",
              preview.policy if preview.policy in ("skip", "copy", "replace") else "invalid",
              sum(c.added + c.updated for c in preview.counts),
              sum(c.skipped for c in preview.counts), len(preview.conflicts))
    if preview.blocked is not None:
        raise preview.blocked
    if preview.external_profiles and preview.external_policy is None:
        raise CatalogJsonError("external_decision")
    if preview.replacements and not replace_confirmed:
        raise CatalogJsonError("replace_confirmation")

    plan, _, _, _ = _parse(json.loads(preview.payload))
    return apply_catalog_changes(
        storage, plan, source=preview.source, source_stamp=preview.source_stamp,
        database_identity=preview.database_identity, database_stamp=preview.database_stamp,
        update_ids=preview.update_ids, cancel=cancel)


def apply_catalog_changes(storage: Storage, plan: Catalog, *, source: Path,
                          source_stamp: tuple, database_identity: tuple[int, int],
                          database_stamp: bytes, update_ids=(frozenset(),) * 3,
                          max_bytes: int = MAX_BYTES, cancel: Event | None = None) -> Path | None:
    from navskel.catalog_json_files import read_source

    folder_updates, server_updates, profile_updates = update_ids
    with storage.transaction(immediate=True):
        check_cancelled(cancel)
        if (_database_identity(storage) != database_identity
                or _database_stamp(_snapshot(storage)) != database_stamp):
            raise CatalogJsonError("stale_database")

        def verify_source() -> None:
            try:
                _, stamp = read_source(source, cancel, max_bytes=max_bytes)
            except CatalogJsonError as error:
                if error.code == "cancelled":
                    raise
                raise CatalogJsonError("stale_source") from None
            except OSError:
                raise CatalogJsonError("stale_source") from None
            if stamp != source_stamp:
                raise CatalogJsonError("stale_source")

        verify_source()
        if not (plan.folders or plan.servers or plan.profiles):
            return None
        try:
            backup = storage.backup_before_catalog_import(lambda: check_cancelled(cancel))
        except CatalogJsonError:
            raise
        except Exception:
            raise CatalogJsonError("backup") from None
        verify_source()
        if _database_identity(storage) != database_identity:
            raise CatalogJsonError("stale_database")
        for folder in plan.folders:
            check_cancelled(cancel)
            if folder.id in folder_updates:
                storage.update_folder_parent(folder.id, folder.parent_id)
                storage.update_folder_name(folder.id, folder.name)
            else:
                storage.add_folder(folder)
        for server in plan.servers:
            check_cancelled(cancel)
            if server.id in server_updates:
                storage.update_server(server)
            else:
                storage.add_server(server)
        storage.set_routes({s.id: s.hop_ids for s in plan.servers
                            if s.hop_ids or s.id in server_updates})
        for profile in plan.profiles:
            check_cancelled(cancel)
            if profile.id in profile_updates:
                storage.update_tunnel_profile(profile)
            else:
                storage.add_tunnel_profile(profile)
        _validate_catalog(_snapshot(storage))
        storage.check_catalog_import_integrity()
        verify_source()
        if _database_identity(storage) != database_identity:
            raise CatalogJsonError("stale_database")
        check_cancelled(cancel)
    return backup
