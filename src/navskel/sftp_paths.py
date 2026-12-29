import posixpath

from navskel.sftp import SftpErrorCode, make_sftp_error


def validate_user_path(path: str) -> str:
    if not isinstance(path, str) or path == "":
        raise make_sftp_error(SftpErrorCode.INVALID_PATH)
    if any(ord(character) < 0x20 or ord(character) == 0x7f
           for character in path):
        raise make_sftp_error(SftpErrorCode.INVALID_PATH)
    return path


def resolve_user_path(path: str, current_path: str | None) -> str:
    path = validate_user_path(path)
    if path.startswith("/"):
        return path
    if current_path is None:
        raise make_sftp_error(SftpErrorCode.INVALID_PATH)
    return posixpath.join(validate_canonical_path(current_path), path)


def parent_path(path: str) -> str:
    path = validate_canonical_path(path)
    if path == "/":
        return "/"
    return posixpath.dirname(path.rstrip("/")) or "/"


def start_path(initial_sftp_path: str | None) -> str:
    if initial_sftp_path is None:
        return "."
    selected = initial_sftp_path.strip()
    return selected if selected else "."


def validate_canonical_path(path: str) -> str:
    try:
        validate_user_path(path)
    except Exception:
        raise make_sftp_error(SftpErrorCode.LISTING_FAILED) from None
    if not path.startswith("/"):
        raise make_sftp_error(SftpErrorCode.LISTING_FAILED)
    return path
