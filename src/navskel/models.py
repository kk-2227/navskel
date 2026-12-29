import ipaddress
from dataclasses import InitVar, dataclass, field
from enum import Enum
from unicodedata import category as _unicode_category
from uuid import uuid4

DEFAULT_PORT = 22
MAX_ROUTE_HOPS = 8
MIN_TUNNEL_RULES = 1
MAX_TUNNEL_RULES = 64
MAX_TUNNEL_PROFILES_PER_SERVER = 64


class AuthMethod(Enum):
    PASSWORD = "password"
    KEY_FILE = "key_file"
    SSH_AGENT = "ssh_agent"


class AddressFamily(Enum):
    IPV4 = "ipv4"
    IPV6 = "ipv6"


class TunnelKind(Enum):
    LOCAL = "local"
    REMOTE = "remote"
    DYNAMIC = "dynamic"


_LOOPBACK_BY_FAMILY = {
    AddressFamily.IPV4: "127.0.0.1",
    AddressFamily.IPV6: "::1",
}


class ValidationError(ValueError):
    def __init__(self, message: str, *, code: str, params: dict):
        super().__init__(message)
        self.code = code
        self.params = params


class MissingKeyError(ValidationError):
    def __init__(self, server_id: str, server_name: str):
        super().__init__("Missing SSH key", code="required", params={"field": "key_path"})
        self.server_id = server_id
        self.server_name = server_name


def _reject_nul(value, field_name):
    if value is not None and "\x00" in value:
        raise ValidationError("NUL character", code="nul_character", params={"field": field_name})
    return value


def _require_non_empty_str(value, field_name, *, user_facing=False):
    if not isinstance(value, str) or not value.strip():
        message = f"{field_name}: ожидается непустая строка"
        if user_facing:
            raise ValidationError(
                message, code="required", params={"field": field_name})
        raise ValueError(message)
    return value


def _reject_option_injection(value, field_name):
    if value.startswith("-"):
        raise ValidationError(
            f"{field_name}: значение не должно начинаться с '-' "
            f"(подстановка опций)",
            code="option_injection", params={"field": field_name})
    if any(ch.isspace() for ch in value):
        raise ValidationError(
            f"{field_name}: пробельные символы недопустимы",
            code="whitespace", params={"field": field_name})
    return value


def _validate_host(host, *, field_name="host"):
    host = _require_non_empty_str(host, field_name, user_facing=True)
    host = host.strip()
    _reject_option_injection(host, field_name)
    return _reject_nul(host, field_name)


def _validate_port(port):
    if isinstance(port, bool) or not isinstance(port, int):
        raise ValidationError(
            "port: ожидается целое число",
            code="port_type", params={"field": "port"})
    if not 1 <= port <= 65535:
        raise ValidationError(
            f"port: {port} вне диапазона 1–65535",
            code="port_out_of_range",
            params={"field": "port", "value": port,
                    "minimum": 1, "maximum": 65535})
    return port


def _validate_username(username):
    username = _require_non_empty_str(
        username, "username", user_facing=True).strip()
    if username.startswith("-"):
        raise ValidationError(
            "username: значение не должно начинаться с '-' "
            "(подстановка опций)",
            code="option_injection", params={"field": "username"})
    return _reject_nul(username, "username")


def _validate_key_path(key_path, auth_method, *, allow_missing=False):
    if auth_method is AuthMethod.KEY_FILE:
        if key_path is None and allow_missing:
            return None
        key_path = _require_non_empty_str(
            key_path, "key_path", user_facing=True)
        if key_path.startswith("-"):
            raise ValidationError(
                "key_path: значение не должно начинаться с '-' "
                "(подстановка опций)",
                code="option_injection", params={"field": "key_path"})
        return _reject_nul(key_path, "key_path")
    if key_path is not None and not isinstance(key_path, str):
        raise ValueError("key_path: ожидается строка или None")
    return _reject_nul(key_path, "key_path")


def _validate_optional_str(value, field_name):
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{field_name}: ожидается строка или None")
    return value


def _validate_sftp_path(value):
    return _reject_nul(_validate_optional_str(value, "initial_sftp_path"), "initial_sftp_path")


MAX_ENVIRONMENT_LEN = 32


def _validate_environment(value):
    value = _validate_optional_str(value, "environment")
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if len(value) > MAX_ENVIRONMENT_LEN:
        raise ValidationError(
            f"environment: длина {len(value)} превышает "
            f"{MAX_ENVIRONMENT_LEN} символов",
            code="environment_too_long",
            params={"field": "environment", "length": len(value),
                    "limit": MAX_ENVIRONMENT_LEN})
    for ch in value:
        if _unicode_category(ch) == "Cc":
            raise ValidationError(
                "environment: управляющие символы (переводы строк, "
                "табуляция) внутри метки недопустимы — метка однострочная",
                code="environment_control_characters",
                params={"field": "environment"})
    return value


@dataclass
class Folder:
    name: str
    id: str = field(default_factory=lambda: uuid4().hex)
    parent_id: str | None = None

    def __post_init__(self):
        self.name = _require_non_empty_str(
            self.name, "name", user_facing=True)
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id: ожидается непустая строка")
        _validate_optional_str(self.parent_id, "parent_id")


@dataclass(frozen=True)
class SessionSnapshot:
    server_id: str
    name: str
    host: str
    port: int
    username: str
    auth_method: AuthMethod
    key_path: str | None
    note: str | None
    color: str | None
    initial_sftp_path: str | None
    environment: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "server_id", _require_non_empty_str(
            self.server_id, "server_id"))
        object.__setattr__(self, "name", _require_non_empty_str(
            self.name, "name"))
        object.__setattr__(self, "host", _validate_host(self.host))
        object.__setattr__(self, "port", _validate_port(self.port))
        object.__setattr__(self, "username", _validate_username(self.username))
        if not isinstance(self.auth_method, AuthMethod):
            raise ValueError("auth_method: ожидается AuthMethod")
        object.__setattr__(self, "key_path", _validate_key_path(
            self.key_path, self.auth_method))
        for field_name in ("note", "color", "environment",
                           "initial_sftp_path"):
            if field_name == "environment":
                validated = _validate_environment(getattr(self, field_name))
            elif field_name == "initial_sftp_path":
                validated = _validate_sftp_path(self.initial_sftp_path)
            else:
                validated = _validate_optional_str(
                    getattr(self, field_name), field_name)
            object.__setattr__(self, field_name, validated)


def validate_route_graph(routes, server_ids) -> None:
    known = set(server_ids)
    normalized = {}
    for owner, hops in routes.items():
        if not isinstance(owner, str) or not owner:
            raise ValidationError(
                "route owner: ожидается непустой ID",
                code="route_missing_owner", params={})
        if isinstance(hops, (str, bytes)) or not hasattr(hops, "__iter__"):
            raise ValidationError(
                "route hops: ожидается последовательность ID",
                code="route_hops_type", params={"owner": owner})
        items = tuple(hops)
        if len(items) > MAX_ROUTE_HOPS:
            raise ValidationError(
                f"route: число hop {len(items)} превышает {MAX_ROUTE_HOPS}",
                code="route_too_many_hops",
                params={"owner": owner, "limit": MAX_ROUTE_HOPS})
        seen = set()
        for hop in items:
            if not isinstance(hop, str) or not hop or hop not in known:
                raise ValidationError(
                    f"route: hop {hop!r} не найден в каталоге",
                    code="route_missing_hop",
                    params={"owner": owner, "hop": hop})
            if hop == owner:
                raise ValidationError(
                    "route: сервер не может быть hop самого себя",
                    code="route_self", params={"owner": owner})
            if hop in seen:
                raise ValidationError(
                    f"route: hop {hop} повторяется в маршруте",
                    code="route_duplicate_hop",
                    params={"owner": owner, "hop": hop})
            seen.add(hop)
        normalized[owner] = items

    visiting = set()
    visited = set()
    for start in tuple(normalized):
        if start in visited:
            continue
        visiting.add(start)
        stack = [(start, iter(normalized.get(start, ())))]
        while stack:
            node, children = stack[-1]
            descended = False
            for nxt in children:
                if nxt in visiting:
                    raise ValidationError(
                        f"route: обнаружен цикл через {nxt}",
                        code="route_cycle", params={"node": nxt})
                if nxt not in visited:
                    visiting.add(nxt)
                    stack.append((nxt, iter(normalized.get(nxt, ()))))
                    descended = True
                    break
            if not descended:
                stack.pop()
                visiting.discard(node)
                visited.add(node)

    for owner, hops in normalized.items():
        for hop in hops:
            if normalized.get(hop):
                raise ValidationError(
                    f"route: hop {hop} сам имеет маршрут (вложенность)",
                    code="route_nested",
                    params={"owner": owner, "hop": hop})


@dataclass(frozen=True)
class TunnelRule:
    kind: TunnelKind
    bind_port: int
    bind_address: str | None = None
    target_host: str | None = None
    target_port: int | None = None
    family: AddressFamily = AddressFamily.IPV4
    id: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self):
        if not isinstance(self.kind, TunnelKind):
            raise ValidationError(
                "kind: ожидается TunnelKind",
                code="tunnel_kind", params={"field": "kind"})
        if not isinstance(self.family, AddressFamily):
            raise ValidationError(
                "family: ожидается AddressFamily",
                code="tunnel_family", params={"field": "family"})
        object.__setattr__(self, "bind_port", _validate_port(self.bind_port))
        if self.bind_address is None:
            bind_address = _LOOPBACK_BY_FAMILY[self.family]
        else:
            if not isinstance(self.bind_address, str) \
                    or not self.bind_address.strip() \
                    or self.bind_address.strip() == "*":
                raise ValidationError(
                    "bind_address: пустой или wildcard bind недопустим",
                    code="tunnel_wildcard_bind",
                    params={"field": "bind_address"})
            _reject_nul(self.bind_address, "bind_address")
            try:
                addr = ipaddress.ip_address(self.bind_address.strip())
            except ValueError as exc:
                raise ValidationError(
                    "bind_address: ожидается IP-адрес (IPv4 или IPv6)",
                    code="tunnel_bind_address",
                    params={"field": "bind_address"}) from exc
            if addr.is_unspecified or addr.is_multicast:
                raise ValidationError(
                    "bind_address: wildcard/multicast bind недопустим",
                    code="tunnel_wildcard_bind",
                    params={"field": "bind_address"})
            expected_version = 4 if self.family is AddressFamily.IPV4 else 6
            if addr.version != expected_version:
                raise ValidationError(
                    "bind_address: семейство IP не совпадает с family",
                    code="tunnel_bind_family_mismatch",
                    params={"field": "bind_address", "family": self.family.value})
            bind_address = str(addr)
        object.__setattr__(self, "bind_address", bind_address)
        if self.kind is TunnelKind.DYNAMIC:
            if self.target_host is not None or self.target_port is not None:
                raise ValidationError(
                    "dynamic SOCKS не имеет фиксированного назначения",
                    code="tunnel_dynamic_destination",
                    params={"field": "target_host"})
        else:
            if self.target_host is None or self.target_host == "*":
                raise ValidationError(
                    "target_host: обязателен для local/remote правила",
                    code="tunnel_target_required",
                    params={"field": "target_host"})
            object.__setattr__(
                self, "target_host", _validate_host(self.target_host, field_name="target_host"))
            if self.target_port is None:
                raise ValidationError(
                    "target_port: обязателен для local/remote правила",
                    code="tunnel_target_required",
                    params={"field": "target_port"})
            object.__setattr__(
                self, "target_port", _validate_port(self.target_port))
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id: ожидается непустая строка")

    @property
    def is_loopback(self) -> bool:
        return ipaddress.ip_address(self.bind_address).is_loopback


@dataclass(frozen=True)
class TunnelProfile:
    server_id: str
    name: str
    rules: tuple[TunnelRule, ...]
    autostart: bool = False
    external_bind_approved: bool = False
    id: str = field(default_factory=lambda: uuid4().hex)
    allow_inactive_external: InitVar[bool] = False

    def __post_init__(self, allow_inactive_external):
        object.__setattr__(self, "server_id", _require_non_empty_str(
            self.server_id, "server_id"))
        object.__setattr__(self, "name", _require_non_empty_str(
            self.name, "name", user_facing=True))
        if not isinstance(self.rules, tuple):
            raise ValueError("rules: ожидается кортеж TunnelRule")
        if not MIN_TUNNEL_RULES <= len(self.rules) <= MAX_TUNNEL_RULES:
            raise ValidationError(
                f"rules: ожидается {MIN_TUNNEL_RULES}..{MAX_TUNNEL_RULES} правил",
                code="tunnel_rules_count",
                params={"count": len(self.rules), "limit": MAX_TUNNEL_RULES})
        if any(not isinstance(rule, TunnelRule) for rule in self.rules):
            raise ValueError("rules: все элементы должны быть TunnelRule")
        if len({rule.id for rule in self.rules}) != len(self.rules):
            raise ValidationError(
                "rules: ID правил в профиле должны быть уникальны",
                code="tunnel_rule_duplicate", params={"field": "rules"})
        if not isinstance(self.autostart, bool):
            raise ValueError("autostart: ожидается bool")
        if not isinstance(self.external_bind_approved, bool):
            raise ValueError("external_bind_approved: ожидается bool")
        if any(not rule.is_loopback for rule in self.rules) \
                and not self.external_bind_approved \
                and not (allow_inactive_external is True and not self.autostart):
            raise ValidationError(
                "profile: внешний bind требует явного локального согласия",
                code="tunnel_external_bind_consent",
                params={"field": "external_bind_approved"})
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id: ожидается непустая строка")


@dataclass(frozen=True)
class ConnectionPlan:
    target: SessionSnapshot
    hops: tuple[SessionSnapshot, ...] = ()
    tunnels: tuple[TunnelProfile, ...] = ()

    def __post_init__(self):
        if not isinstance(self.target, SessionSnapshot):
            raise ValueError("target: ожидается SessionSnapshot")
        if not isinstance(self.hops, tuple) \
                or any(not isinstance(h, SessionSnapshot) for h in self.hops):
            raise ValueError("hops: ожидается кортеж SessionSnapshot")
        if len(self.hops) > MAX_ROUTE_HOPS:
            raise ValidationError(
                f"hops: больше {MAX_ROUTE_HOPS} ступеней",
                code="route_too_many_hops",
                params={"limit": MAX_ROUTE_HOPS})
        hop_ids = [h.server_id for h in self.hops]
        if self.target.server_id in hop_ids:
            raise ValidationError(
                "hops: целевой сервер не может быть своим hop",
                code="route_self", params={"owner": self.target.server_id})
        if len(set(hop_ids)) != len(hop_ids):
            raise ValidationError(
                "hops: повтор ступени в маршруте",
                code="route_duplicate_hop", params={})
        if not isinstance(self.tunnels, tuple) or any(
                not isinstance(p, TunnelProfile) for p in self.tunnels):
            raise ValueError("tunnels: ожидается кортеж TunnelProfile")
        for profile in self.tunnels:
            if profile.server_id != self.target.server_id:
                raise ValidationError(
                    "tunnels: профиль привязан к другому серверу",
                    code="tunnel_server_mismatch",
                    params={"profile": profile.id})

    @property
    def is_direct(self) -> bool:
        return not self.hops

    @property
    def snapshot(self) -> SessionSnapshot:
        return self.target

    @property
    def hop_ids(self) -> tuple[str, ...]:
        return tuple(h.server_id for h in self.hops)


@dataclass
class Server:
    name: str
    host: str
    username: str
    auth_method: AuthMethod
    port: int = DEFAULT_PORT
    key_path: str | None = None
    folder_id: str | None = None
    note: str | None = None
    color: str | None = None
    initial_sftp_path: str | None = None
    environment: str | None = None
    favorite: bool = False
    id: str = field(default_factory=lambda: uuid4().hex)
    # Keep route IDs on the record so snapshot() can reject bypassing the route.
    hop_ids: tuple[str, ...] = field(default=(), compare=False, repr=False)

    def __post_init__(self):
        self.name = _require_non_empty_str(
            self.name, "name", user_facing=True)
        if not isinstance(self.auth_method, AuthMethod):
            raise ValueError("auth_method: ожидается AuthMethod")
        self.host = _validate_host(self.host)
        self.port = _validate_port(self.port)
        self.username = _validate_username(self.username)
        self.key_path = _validate_key_path(self.key_path, self.auth_method, allow_missing=True)
        _validate_optional_str(self.folder_id, "folder_id")
        self.note = _validate_optional_str(self.note, "note")
        self.color = _validate_optional_str(self.color, "color")
        self.environment = _validate_environment(self.environment)
        self.initial_sftp_path = _validate_sftp_path(self.initial_sftp_path)
        if not isinstance(self.favorite, bool):
            raise ValueError("favorite: ожидается bool")
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id: ожидается непустая строка")
        if isinstance(self.hop_ids, list):
            self.hop_ids = tuple(self.hop_ids)
        if not isinstance(self.hop_ids, tuple) or any(
                not isinstance(h, str) or not h for h in self.hop_ids):
            raise ValueError("hop_ids: ожидается кортеж непустых строк")

    @property
    def needs_key(self) -> bool:
        return self.auth_method is AuthMethod.KEY_FILE and self.key_path is None

    def snapshot(self) -> SessionSnapshot:
        if self.hop_ids:
            raise ValidationError(
                "Сервер имеет маршрут hop; прямое подключение запрещено",
                code="route_plan_required",
                params={"field": "server_id", "server_id": self.id})
        if self.needs_key:
            raise MissingKeyError(self.id, self.name)
        return SessionSnapshot(
            server_id=self.id,
            name=self.name,
            host=self.host,
            port=self.port,
            username=self.username,
            auth_method=self.auth_method,
            key_path=self.key_path,
            note=self.note,
            color=self.color,
            environment=self.environment,
            initial_sftp_path=self.initial_sftp_path,
        )
