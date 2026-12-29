import re

from navskel.models import AuthMethod, SessionSnapshot

_ROUTE_ALIAS_RE = re.compile(r"^sshm-(?:target|hop-[0-7])$")
_SAFE_CONFIG_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")


def _require_safe_config_path(config_path) -> None:
    if not isinstance(config_path, str) or not _SAFE_CONFIG_PATH_RE.fullmatch(config_path):
        raise ValueError("unsafe route config path")
    if "/../" in config_path or "//" in config_path:
        raise ValueError("unsafe route config path")


def build_route_ssh_argv(config_path: str, target_alias: str) -> list[str]:
    _require_safe_config_path(config_path)
    if not isinstance(target_alias, str) or not _ROUTE_ALIAS_RE.fullmatch(target_alias):
        raise ValueError("unsafe route target alias")
    return [
        "/usr/bin/ssh",
        "-F", config_path,
        "-o", "ForwardAgent=no",
        "-o", "StrictHostKeyChecking=ask",
        "-o", "PermitLocalCommand=no",
        "-o", "ClearAllForwardings=yes",
        "--", target_alias,
    ]


def build_ssh_argv(snapshot: SessionSnapshot, *,
                   config_path: str | None = None) -> list[str]:
    argv = ["/usr/bin/ssh"]
    if config_path is not None:
        _require_safe_config_path(config_path)
        argv += ["-F", config_path]
    argv += [
        "-o", "ForwardAgent=no",
        "-o", "ConnectTimeout=10",
        "-o", "StrictHostKeyChecking=ask",
        "-o", "ProxyCommand=none",
        "-o", "ProxyJump=none",
        "-o", "PermitLocalCommand=no",
        "-o", "ClearAllForwardings=yes",
    ]
    if snapshot.auth_method is AuthMethod.KEY_FILE:
        key_path = snapshot.key_path
        if key_path is None:
            raise ValueError("key_path обязателен для KEY_FILE")
        argv += [
            "-i", key_path,
            "-o", "IdentitiesOnly=yes",
            "-o", "IdentityAgent=none",
        ]
    elif snapshot.auth_method is AuthMethod.PASSWORD:
        argv += [
            "-o", "PubkeyAuthentication=no",
            "-o", "PreferredAuthentications=password,keyboard-interactive",
            "-o", "NumberOfPasswordPrompts=3",
            "-o", "IdentityAgent=none",
        ]
    elif snapshot.auth_method is AuthMethod.SSH_AGENT:
        argv += ["-o", "IdentityFile=none"]
    argv += [
        "-p", str(snapshot.port),
        "--",
        f"{snapshot.username}@{snapshot.host}",
    ]
    return argv
