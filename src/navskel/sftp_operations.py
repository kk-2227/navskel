import posixpath

from navskel.sftp import (
    SftpError,
    SftpErrorCode,
    SftpOperationKind,
    SftpOperationRequest,
    SftpOperationResult,
    SftpOperationStatus,
    make_sftp_error,
)

MAX_REMOTE_NAME_BYTES = 255


def validate_remote_name(name: str) -> str:
    if not isinstance(name, str):
        raise make_sftp_error(SftpErrorCode.INVALID_NAME)
    try:
        encoded = name.encode("utf-8")
    except UnicodeEncodeError:
        raise make_sftp_error(SftpErrorCode.INVALID_NAME) from None
    validate_remote_component(encoded)
    return name


def validate_remote_component(name: bytes) -> bytes:
    if not isinstance(name, bytes) or not name or len(name) > MAX_REMOTE_NAME_BYTES:
        raise make_sftp_error(SftpErrorCode.INVALID_NAME)
    if name in (b".", b"..") or b"/" in name or b"\x00" in name:
        raise make_sftp_error(SftpErrorCode.INVALID_NAME)
    if any(byte < 0x20 or byte == 0x7f for byte in name):
        raise make_sftp_error(SftpErrorCode.INVALID_NAME)
    return name


def _validate_utf8_component(name: bytes) -> None:
    validate_remote_component(name)
    try:
        name.decode("utf-8")
    except UnicodeDecodeError:
        raise make_sftp_error(SftpErrorCode.INVALID_NAME) from None


def validate_operation_parent(path: str) -> str:
    if not isinstance(path, str) or not path.startswith("/"):
        raise make_sftp_error(SftpErrorCode.INVALID_PATH)
    if any(ord(character) < 0x20 or ord(character) == 0x7f
           for character in path):
        raise make_sftp_error(SftpErrorCode.INVALID_PATH)
    if posixpath.normpath(path) != path:
        raise make_sftp_error(SftpErrorCode.INVALID_PATH)
    return path


def validate_operation_request(request: SftpOperationRequest) -> SftpOperationRequest:
    if not isinstance(request, SftpOperationRequest):
        raise make_sftp_error(SftpErrorCode.OPERATION_FAILED)
    if not isinstance(request.kind, SftpOperationKind):
        raise make_sftp_error(SftpErrorCode.OPERATION_FAILED)
    for value in (request.session_id, request.operation_id, request.owner_id):
        if not isinstance(value, str) or not value:
            raise make_sftp_error(SftpErrorCode.OPERATION_FAILED)
    for value in (request.generation_id, request.navigation_generation):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise make_sftp_error(SftpErrorCode.OPERATION_FAILED)
    validate_operation_parent(request.parent_path)
    if not isinstance(request.names, tuple) or not request.names:
        raise make_sftp_error(SftpErrorCode.INVALID_NAME)
    for name in request.names:
        validate_remote_component(name)
    if len(set(request.names)) != len(request.names):
        raise make_sftp_error(SftpErrorCode.INVALID_NAME)
    if request.kind in (SftpOperationKind.MKDIR, SftpOperationKind.RENAME):
        if len(request.names) != 1:
            raise make_sftp_error(SftpErrorCode.INVALID_NAME)
    if request.kind is SftpOperationKind.MKDIR:
        if request.new_name is not None:
            raise make_sftp_error(SftpErrorCode.INVALID_NAME)
        _validate_utf8_component(request.names[0])
    elif request.kind is SftpOperationKind.RENAME:
        if request.new_name is None:
            raise make_sftp_error(SftpErrorCode.INVALID_NAME)
        _validate_utf8_component(request.new_name)
    elif request.new_name is not None:
        raise make_sftp_error(SftpErrorCode.INVALID_NAME)
    return request


def remote_child_path(parent_path: str, name: bytes) -> bytes:
    validate_operation_parent(parent_path)
    validate_remote_component(name)
    parent = parent_path.encode("utf-8")
    return parent.rstrip(b"/") + b"/" + name


def operation_error_result(
        request: SftpOperationRequest, error: SftpError) -> SftpOperationResult:
    names = request.names if isinstance(request.names, tuple) else ()
    return SftpOperationResult(
        session_id=request.session_id,
        generation_id=request.generation_id,
        operation_id=request.operation_id,
        owner_id=request.owner_id,
        navigation_generation=request.navigation_generation,
        parent_path=request.parent_path,
        kind=request.kind,
        status=SftpOperationStatus.ERROR,
        error_count=len(names),
        remaining_names=names,
        error=error,
    )


class SftpOperationCounter:
    def __init__(self, request: SftpOperationRequest) -> None:
        self.request = request
        self.success_count = 0
        self.error_count = 0
        self.changed_count = 0
        self.remaining_names: list[bytes] = []
        self.first_error: SftpError | None = None

    def record_change(self) -> None:
        self.changed_count += 1

    def record_success(self) -> None:
        self.success_count += 1

    def record_error(self, name: bytes, error: SftpError) -> None:
        self.error_count += 1
        self.remaining_names.append(name)
        if self.first_error is None:
            self.first_error = error

    def finish(self) -> SftpOperationResult:
        if self.error_count == 0:
            status = SftpOperationStatus.SUCCESS
            error = None
        elif self.changed_count or self.success_count:
            status = SftpOperationStatus.PARTIAL
            error = make_sftp_error(SftpErrorCode.OPERATION_PARTIAL)
        else:
            status = SftpOperationStatus.ERROR
            error = self.first_error or make_sftp_error(
                SftpErrorCode.OPERATION_FAILED)
        request = self.request
        selected_raw = None
        if status is SftpOperationStatus.SUCCESS:
            if request.kind is SftpOperationKind.MKDIR:
                selected_raw = request.names[0]
            elif request.kind is SftpOperationKind.RENAME:
                selected_raw = request.new_name
        return SftpOperationResult(
            session_id=request.session_id,
            generation_id=request.generation_id,
            operation_id=request.operation_id,
            owner_id=request.owner_id,
            navigation_generation=request.navigation_generation,
            parent_path=request.parent_path,
            kind=request.kind,
            status=status,
            success_count=self.success_count,
            error_count=self.error_count,
            changed_count=self.changed_count,
            remaining_names=tuple(self.remaining_names),
            selected_raw=selected_raw,
            error=error,
        )
