import os
import socket
from collections.abc import Mapping

from navskel.i18n import _
from navskel.models import AuthMethod, SessionSnapshot

AGENT_UNAVAILABLE = _(
    "SSH agent unavailable: check SSH_AUTH_SOCK and the running agent")
KEY_FILE_UNAVAILABLE = _(
    "Key file unavailable: check the path and read permissions")


def unavailable_auth_hint(snapshot: SessionSnapshot, *,
                          key_file_available: bool = True,
                          agent_available: bool = True) -> str | None:
    if snapshot.auth_method is AuthMethod.KEY_FILE \
            and not key_file_available:
        return KEY_FILE_UNAVAILABLE
    if snapshot.auth_method is AuthMethod.SSH_AGENT and not agent_available:
        return AGENT_UNAVAILABLE
    return None


def check_auth_availability(snapshot: SessionSnapshot,
                            environ: Mapping[str, str] | None = None) -> str | None:
    source = os.environ if environ is None else environ
    if snapshot.auth_method is AuthMethod.KEY_FILE:
        path = os.path.expanduser(snapshot.key_path or "")
        available = bool(path) and os.path.isfile(path) \
            and os.access(path, os.R_OK)
        return unavailable_auth_hint(
            snapshot, key_file_available=available)
    if snapshot.auth_method is AuthMethod.SSH_AGENT:
        return unavailable_auth_hint(
            snapshot,
            agent_available=_agent_socket_available(
                source.get("SSH_AUTH_SOCK")))
    return None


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
