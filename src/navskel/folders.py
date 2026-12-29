from dataclasses import dataclass
from enum import Enum

from navskel.models import Folder
from navskel.storage import Storage, StorageError


class DeletePolicy(Enum):
    MOVE_CONTENTS_TO_PARENT = "move_contents_to_parent"
    DELETE_SUBTREE = "delete_subtree"


@dataclass(frozen=True)
class DeletePlan:
    folder_id: str
    direct_child_folders: int
    descendant_folders: int
    direct_servers: int
    servers_in_subtree: int


class FolderService:
    def __init__(self, storage: Storage):
        if not isinstance(storage, Storage):
            raise TypeError("storage: ожидается Storage")
        self._storage = storage

    def create_folder(self, name: str, parent_id: str | None = None) -> Folder:
        folder = Folder(name=name, parent_id=parent_id)
        with self._storage.transaction():
            if parent_id is not None:
                self._require_folder(parent_id)
            self._storage.add_folder(folder)
        return folder

    def move_folder(self, folder_id: str, new_parent_id: str | None) -> None:
        with self._storage.transaction():
            self._require_folder(folder_id)
            if new_parent_id is not None:
                self._require_folder(new_parent_id)
                if new_parent_id == folder_id:
                    raise ValueError(
                        "Нельзя переместить папку в саму себя.")
                if self._is_descendant(folder_id, new_parent_id):
                    raise ValueError(
                        "Нельзя переместить папку в её собственного "
                        "потомка (цикл запрещён).")
            self._storage.update_folder_parent(folder_id, new_parent_id)

    def plan_delete(self, folder_id: str) -> DeletePlan:
        self._require_folder(folder_id)
        direct_children = self._storage.child_folders(folder_id)
        descendants = self._storage.descendant_folder_ids(folder_id)
        direct_servers = self._storage.servers_in_folder(folder_id)
        subtree_servers = list(direct_servers)
        for sub_id in descendants:
            subtree_servers.extend(self._storage.servers_in_folder(sub_id))
        return DeletePlan(
            folder_id=folder_id,
            direct_child_folders=len(direct_children),
            descendant_folders=len(descendants),
            direct_servers=len(direct_servers),
            servers_in_subtree=len(subtree_servers),
        )

    def delete_folder(self, folder_id: str,
                      policy: DeletePolicy | None = None, *,
                      delete_profiles: bool = False) -> None:
        if policy is not None and not isinstance(policy, DeletePolicy):
            raise TypeError(
                f"policy: ожидается DeletePolicy или None, "
                f"получено {type(policy).__name__}")
        with self._storage.transaction():
            folder = self._require_folder(folder_id)
            children = self._storage.child_folders(folder_id)
            direct_servers = self._storage.servers_in_folder(folder_id)
            if children or direct_servers:
                if policy is None:
                    raise ValueError(
                        "Папка непустая: выберите политику удаления "
                        "(DeletePolicy) или отмените операцию.")
                if policy is DeletePolicy.MOVE_CONTENTS_TO_PARENT:
                    self._move_contents_to_parent(
                        folder_id, folder.parent_id)
                    self._storage.delete_folder(folder_id)
                else:
                    self._delete_subtree(
                        folder_id, delete_profiles=delete_profiles)
            else:
                self._storage.delete_folder(folder_id)

    def _require_folder(self, folder_id: str) -> Folder:
        folder = self._storage.get_folder(folder_id)
        if folder is None:
            raise ValueError(f"Папка не найдена: {folder_id}")
        return folder

    def _is_descendant(self, ancestor_id: str, folder_id: str) -> bool:
        return folder_id in self._storage.descendant_folder_ids(ancestor_id)

    def _move_contents_to_parent(self, folder_id: str,
                                 parent_id: str | None) -> None:
        for child in self._storage.child_folders(folder_id):
            self._storage.update_folder_parent(child.id, parent_id)
        self._storage.move_servers_to_folder(folder_id, parent_id)

    def _delete_subtree(self, folder_id: str, *,
                        delete_profiles: bool = False) -> None:
        # Delete children before parents to satisfy the self-referencing foreign key.
        descendants = self._storage.descendant_folder_ids(folder_id)
        folder_ids = [folder_id, *descendants]
        subtree_server_ids = [
            server.id
            for fid in folder_ids
            for server in self._storage.servers_in_folder(fid)
        ]
        self._storage.prepare_servers_for_deletion(
            subtree_server_ids, delete_profiles=delete_profiles)
        for sub_id in descendants:
            for server in self._storage.servers_in_folder(sub_id):
                self._storage.delete_server(server.id)
        for server in self._storage.servers_in_folder(folder_id):
            self._storage.delete_server(server.id)
        for sub_id in descendants:
            self._storage.delete_folder(sub_id)
        self._storage.delete_folder(folder_id)
