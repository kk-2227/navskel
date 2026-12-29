from dataclasses import dataclass, replace

FAVORITES_ID = "virtual:favorites"
CATALOG_SECTION = "catalog"
FAVORITES_SECTION = "favorites"


@dataclass(frozen=True)
class CatalogEntry:
    id: str
    name: str
    is_folder: bool
    children: tuple
    host: str | None = None
    username: str | None = None
    folder_id: str | None = None
    favorite: bool = False
    section: str = CATALOG_SECTION
    is_virtual: bool = False


def _sort_key(entry: CatalogEntry) -> tuple:
    return (entry.name.casefold(), entry.id)


def build_catalog_data(folders, servers) -> tuple[CatalogEntry, ...]:
    by_id: dict = {}
    for folder in folders:
        if folder.id in by_id:
            raise ValueError(f"дубликат id папки {folder.id}")
        by_id[folder.id] = folder
    children: dict = {}
    for folder in folders:
        parent = folder.parent_id if folder.parent_id in by_id else None
        children.setdefault(parent, []).append(folder)
    servers_by_folder: dict = {}
    root_servers: list = []
    for server in servers:
        if server.folder_id is not None and server.folder_id in by_id:
            servers_by_folder.setdefault(server.folder_id, []).append(server)
        else:
            root_servers.append(server)

    visiting: set = set()
    built: set = set()

    def build_folder(folder_id: str) -> CatalogEntry:
        if folder_id in visiting:
            raise ValueError(f"цикл в parent_id у папки {folder_id}")
        visiting.add(folder_id)
        items = [build_folder(c.id) for c in children.get(folder_id, ())]
        items += [CatalogEntry(
            id=s.id, name=s.name, is_folder=False, children=(),
            host=getattr(s, "host", None),
            username=getattr(s, "username", None), folder_id=s.folder_id,
            favorite=getattr(s, "favorite", False))
                  for s in servers_by_folder.get(folder_id, ())]
        visiting.discard(folder_id)
        built.add(folder_id)
        folder = by_id[folder_id]
        return CatalogEntry(id=folder_id, name=folder.name, is_folder=True,
                            children=tuple(sorted(items, key=_sort_key)))

    roots = [build_folder(f.id) for f in children.get(None, ())]
    roots += [CatalogEntry(
        id=s.id, name=s.name, is_folder=False, children=(),
        host=getattr(s, "host", None), username=getattr(s, "username", None),
        folder_id=s.folder_id, favorite=getattr(s, "favorite", False))
              for s in root_servers]
    leftover = set(by_id) - built
    if leftover:
        raise ValueError(
            f"цикл в parent_id: недостижимые папки {sorted(leftover)}")
    return tuple(sorted(roots, key=_sort_key))


def load_catalog(storage) -> tuple[CatalogEntry, ...]:
    return build_catalog_data(storage.list_folders(), storage.list_servers())


def search_catalog(data, query: str) -> tuple[tuple[CatalogEntry, ...], int]:
    if not isinstance(query, str):
        raise TypeError("query: ожидается строка")
    if not query:
        return data, count_servers(data)
    needle = query.casefold()

    def visit(entry: CatalogEntry):
        if entry.is_folder:
            count = 0
            children = []
            for child in entry.children:
                kept, child_count = visit(child)
                count += child_count
                if kept is not None:
                    children.append(kept)
            if not children:
                return None, 0
            return replace(entry, children=tuple(children)), count
        haystack = (entry.name, entry.host or "", entry.username or "")
        if any(needle in value.casefold() for value in haystack):
            return entry, 1
        return None, 0

    roots = []
    total = 0
    for root in data:
        kept, count = visit(root)
        total += count
        if kept is not None:
            roots.append(kept)
    return tuple(roots), total


def count_servers(data) -> int:
    return sum(
        1 if not entry.is_folder else count_servers(entry.children)
        for entry in data)


def with_favorites(data, label: str) -> tuple[CatalogEntry, ...]:
    favorites = {}

    def collect(entries):
        for entry in entries:
            if entry.is_folder:
                collect(entry.children)
            elif entry.favorite:
                favorites[entry.id] = entry

    collect(data)
    if not favorites:
        return data
    children = tuple(
        replace(entry, section=FAVORITES_SECTION)
        for entry in sorted(favorites.values(), key=_sort_key))
    root = CatalogEntry(
        id=FAVORITES_ID, name=label, is_folder=True,
        children=children, section=FAVORITES_SECTION, is_virtual=True)
    return (root, *data)


def folder_ancestor_ids(data, folder_id) -> tuple:
    parent_of: dict = {}
    known = set()

    def walk(entry):
        known.add(entry.id)
        for child in entry.children:
            parent_of[child.id] = entry.id
            walk(child)

    for root_entry in data:
        walk(root_entry)
    if folder_id not in known:
        return ()
    chain = []
    current = folder_id
    while current is not None:
        chain.append(current)
        current = parent_of.get(current)
    return tuple(reversed(chain))
