import threading
from contextlib import contextmanager
from dataclasses import dataclass

from navskel.folders import DeletePolicy, FolderService
from navskel.i18n import _
from navskel.logging_setup import timed_lock
from navskel.models import Folder, Server
from navskel.storage import Storage


class CatalogOperationError(ValueError):
    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


# All in-process catalog writers share this lock so checks and writes cannot race.
_OPS_LOCK = threading.Lock()


_IMMEDIATE_STATS = {"current": 0, "max": 0}


@contextmanager
def _immediate_transaction(storage: Storage):
    conn = storage._require_conn()
    with timed_lock(_OPS_LOCK, "CatalogOperations._lock"):
        _IMMEDIATE_STATS["current"] += 1
        if _IMMEDIATE_STATS["current"] > _IMMEDIATE_STATS["max"]:
            _IMMEDIATE_STATS["max"] = _IMMEDIATE_STATS["current"]
        try:
            if conn.in_transaction:
                yield
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
        finally:
            _IMMEDIATE_STATS["current"] -= 1


@dataclass(frozen=True)
class CascadeCount:
    folders: int
    servers: int


def edit_server_route(storage: Storage, server_id: str, kwargs: dict,
                      hop_ids) -> Server:
    with _immediate_transaction(storage):
        server = _edit_server_in_tx(storage, server_id, kwargs)
        storage.set_route(server_id, hop_ids)
    return server


def create_server_route(storage: Storage, kwargs: dict, hop_ids) -> Server:
    with _immediate_transaction(storage):
        server = _create_server_in_tx(storage, kwargs)
        if hop_ids:
            storage.set_route(server.id, hop_ids)
    return server


def _edit_server_in_tx(storage: Storage, server_id: str, kwargs: dict) -> Server:
    existing = storage.get_server(server_id)
    if existing is None:
        raise ValueError(f"Сервер не найден: {server_id}")
    merged = {**kwargs, "favorite": existing.favorite, "id": server_id,
              "hop_ids": existing.hop_ids}
    updated = Server(**merged)
    if _normalize_name(updated.name) != _normalize_name(existing.name):
        _require_unique_server_name(storage, updated.name,
                                    exclude_id=server_id)
    storage.update_server(updated)
    return updated


def _create_server_in_tx(storage: Storage, kwargs: dict) -> Server:
    server = Server(**kwargs)
    _require_unique_server_name(storage, server.name)
    storage.add_server(server)
    return server


def edit_server(storage: Storage, server_id: str, kwargs: dict) -> Server:
    with _immediate_transaction(storage):
        return _edit_server_in_tx(storage, server_id, kwargs)


def create_server(storage: Storage, kwargs: dict) -> Server:
    with _immediate_transaction(storage):
        return _create_server_in_tx(storage, kwargs)


def _normalize_name(name: str) -> str:
    return name.strip().casefold()


def _require_unique_server_name(storage: Storage, name: str,
                                exclude_id: str | None = None) -> None:
    wanted = _normalize_name(name)
    for other in storage.list_servers():
        if exclude_id is not None and other.id == exclude_id:
            continue
        if _normalize_name(other.name) == wanted:
            raise CatalogOperationError(
                "Сервер с таким именем уже существует",
                code="server_name_taken")


FOLDER_NAME_TAKEN = "Папка с таким именем уже существует в этой папке"


def _normalize_folder_name(name: str) -> str:
    return name.strip().casefold()


def _require_unique_folder_name(storage: Storage, name: str,
                                parent_id: str | None,
                                exclude_id: str | None = None) -> None:
    wanted = _normalize_folder_name(name)
    for sibling in storage.child_folders(parent_id):
        if exclude_id is not None and sibling.id == exclude_id:
            continue
        if _normalize_folder_name(sibling.name) == wanted:
            raise CatalogOperationError(
                FOLDER_NAME_TAKEN, code="folder_name_taken")


def create_folder(storage: Storage, name: str,
                  parent_id: str | None = None):
    folder = Folder(name=name, parent_id=parent_id)
    with _immediate_transaction(storage):
        if parent_id is not None and storage.get_folder(parent_id) is None:
            raise ValueError(f"Папка не найдена: {parent_id}")
        _require_unique_folder_name(storage, folder.name, parent_id)
        storage.add_folder(folder)
    return folder


def delete_folder_cascade(storage: Storage, service: FolderService,
                          folder_id: str, *,
                          delete_profiles: bool = False) -> CascadeCount:
    with _immediate_transaction(storage):
        if storage.get_folder(folder_id) is None:
            raise ValueError(f"Папка не найдена: {folder_id}")
        before_folders = {f.id for f in storage.list_folders()}
        before_servers = {s.id for s in storage.list_servers()}
        descendants = storage.descendant_folder_ids(folder_id)
        folder_ids = [folder_id, *descendants]
        subtree_server_ids = [
            server.id
            for fid in folder_ids
            for server in storage.servers_in_folder(fid)
        ]
        storage.prepare_servers_for_deletion(
            subtree_server_ids, delete_profiles=delete_profiles)
        for fid in folder_ids:
            for server in storage.servers_in_folder(fid):
                storage.delete_server(server.id)
        for fid in descendants:
            storage.delete_folder(fid)
        storage.delete_folder(folder_id)
        after_folders = {f.id for f in storage.list_folders()}
        after_servers = {s.id for s in storage.list_servers()}
    return CascadeCount(folders=len(before_folders - after_folders),
                        servers=len(before_servers - after_servers))


def count_cascade(storage: Storage, folder_id: str) -> CascadeCount:
    descendant_ids = storage.descendant_folder_ids(folder_id)
    folder_ids = [folder_id, *descendant_ids]
    servers = sum(len(storage.servers_in_folder(fid)) for fid in folder_ids)
    return CascadeCount(folders=len(folder_ids), servers=servers)


def delete_server(storage: Storage, server_id: str, *,
                  delete_profiles: bool = False) -> None:
    from navskel.storage import StorageError

    try:
        with _immediate_transaction(storage):
            storage.delete_server(
                server_id, delete_profiles=delete_profiles)
    except StorageError as exc:
        raise ValueError(str(exc)) from exc


def set_server_route(storage: Storage, server_id: str,
                     hop_ids) -> None:
    from navskel.storage import StorageError

    try:
        with _immediate_transaction(storage):
            storage.set_route(server_id, hop_ids)
    except StorageError as exc:
        raise ValueError(str(exc)) from exc


def set_server_routes(storage: Storage, updates: dict) -> None:
    from navskel.storage import StorageError

    try:
        with _immediate_transaction(storage):
            storage.set_routes(updates)
    except StorageError as exc:
        raise ValueError(str(exc)) from exc


def move_server(storage: Storage, server_id: str,
                folder_id: str | None) -> bool:
    with _immediate_transaction(storage):
        server = storage.get_server(server_id)
        if server is None:
            raise ValueError(f"Сервер не найден: {server_id}")
        if folder_id == server.folder_id:
            return False
        if folder_id is not None and storage.get_folder(folder_id) is None:
            raise ValueError(f"Папка не найдена: {folder_id}")
        storage._require_conn().execute(
            "UPDATE servers SET folder_id = ? WHERE id = ?",
            (folder_id, server_id))
        return True


def move_folder(storage: Storage, folder_id: str,
                new_parent_id: str | None) -> bool:
    with _immediate_transaction(storage):
        folder = storage.get_folder(folder_id)
        if folder is None:
            raise ValueError(f"Папка не найдена: {folder_id}")
        if new_parent_id == folder.parent_id:
            return False
        if new_parent_id == folder_id:
            raise ValueError("Нельзя переместить папку в саму себя.")
        descendants = storage.descendant_folder_ids(folder_id)
        if new_parent_id in descendants:
            raise ValueError(
                "Нельзя переместить папку в её собственного потомка "
                "(цикл запрещён).")
        if new_parent_id is not None \
                and storage.get_folder(new_parent_id) is None:
            raise ValueError(f"Папка не найдена: {new_parent_id}")
        _require_unique_folder_name(storage, folder.name,
                                    new_parent_id,
                                    exclude_id=folder_id)
        storage.update_folder_parent(folder_id, new_parent_id)
        return True


def rename_folder(storage: Storage, folder_id: str, name: str) -> None:
    from navskel.storage import StorageError

    cleaned = Folder(name=name).name
    try:
        with _immediate_transaction(storage):
            current = storage.get_folder(folder_id)
            if current is None:
                raise ValueError(f"Папка не найдена: {folder_id}")
            if _normalize_folder_name(cleaned) != \
                    _normalize_folder_name(current.name):
                _require_unique_folder_name(storage, cleaned,
                                            current.parent_id,
                                            exclude_id=folder_id)
            storage.update_folder_name(folder_id, cleaned)
    except StorageError as exc:
        raise ValueError(str(exc)) from exc


def plural_form(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n)) % 100
    if 10 < n < 20:
        return many
    n %= 10
    if n == 1:
        return one
    if n in (2, 3, 4):
        return few
    return many


def format_cascade_count(count: CascadeCount) -> str:
    folders = plural_form(count.folders, "папка", "папки", "папок")
    servers = plural_form(count.servers, "сервер", "сервера", "серверов")
    return f"{count.folders} {folders}, {count.servers} {servers}"


def _copy_name(storage: Storage, base: str) -> str:
    candidate = _("{name} (copy)").format(name=base)
    n = 2
    while True:
        taken = any(_normalize_name(s.name) == _normalize_name(candidate)
                    for s in storage.list_servers())
        if not taken:
            return candidate
        candidate = _("{name} (copy {number})").format(name=base, number=n)
        n += 1


def duplicate_server(storage: Storage, server_id: str) -> Server:
    with _immediate_transaction(storage):
        source = storage.get_server(server_id)
        if source is None:
            raise ValueError(f"Сервер не найден: {server_id}")
        hop_ids = storage.get_route_hop_ids(source.id)
        copy = Server(
            name=_copy_name(storage, source.name),
            host=source.host, port=source.port, username=source.username,
            auth_method=source.auth_method, key_path=source.key_path,
            folder_id=source.folder_id, note=source.note,
            color=source.color, environment=source.environment,
            initial_sftp_path=source.initial_sftp_path, favorite=False)
        storage.add_server(copy)
        if hop_ids:
            storage.set_route(copy.id, hop_ids)
        copy.hop_ids = hop_ids
    return copy


def set_favorite(storage: Storage, server_id: str, favorite: bool) -> Server:
    if not isinstance(favorite, bool):
        raise TypeError("favorite: ожидается bool")
    with _immediate_transaction(storage):
        server = storage.get_server(server_id)
        if server is None:
            raise ValueError(f"Сервер не найден: {server_id}")
        server.favorite = favorite
        storage.update_server(server)
    return server
