import itertools
import time
import logging
import sys
import threading
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from navskel.i18n import _, apply_native_message_locale, ngettext
from navskel.identity import APP_NAME, APPLICATION_ID
from navskel.logging_setup import timed_lock
from navskel.ui import log_failure
from navskel.ui.builders import build_main_window
from navskel.ui.error_messages import catalog_error_message
from navskel.ui.layout import DEFAULT_POLICY

_LOG = logging.getLogger(__name__)
_CATALOG_LOAD_FAILED = _("Could not load catalog")


@dataclass(frozen=True)
class CatalogSnapshot:
    entries: tuple
    seq: int

    def __iter__(self):
        return iter(self.entries)

    def __len__(self) -> int:
        return len(self.entries)


_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOT_SEQ = itertools.count(1)


def _read_snapshot(storage) -> CatalogSnapshot:
    from navskel.catalog_tree import load_catalog

    with timed_lock(_SNAPSHOT_LOCK, "CatalogSnapshot._lock"):
        with storage.transaction():
            entries = load_catalog(storage)
        _LOG.debug("Catalog snapshot loaded: entries=%d", len(entries))
        return CatalogSnapshot(entries=entries, seq=next(_SNAPSHOT_SEQ))


def _snapshot_entries(app, data):
    if not isinstance(data, CatalogSnapshot):
        return data, True
    if data.seq <= getattr(app, "_catalog_applied_seq", 0):
        return data.entries, False
    app._catalog_applied_seq = data.seq
    return data.entries, True


def _start_database_worker(app, target, name):
    workers = getattr(app, "_database_workers", ())
    app._database_workers = {worker for worker in workers if worker.is_alive()}
    worker = threading.Thread(target=target, name=name, daemon=True)
    app._database_workers.add(worker)
    worker.start()
    return worker


def _load_catalog_async(app, layout) -> None:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib

    from navskel.storage import Storage, default_database_path

    generation = getattr(app, "_catalog_generation", 0) + 1
    app._catalog_generation = generation
    path = default_database_path()

    def worker() -> None:
        data, error = None, None
        _LOG.debug("Catalog load started: generation=%d", generation)
        try:
            with Storage.open(path) as storage:
                data = _read_snapshot(storage)
        except Exception as exc:
            error = exc
            _LOG.error("Catalog load failed: generation=%d type=%s",
                       generation, type(exc).__name__)
        GLib.idle_add(_apply_catalog, app, layout, generation, data, error)
        _LOG.debug("Catalog load result queued: generation=%d", generation)

    _start_database_worker(app, worker, "catalog-loader")


_CATALOG_APPLY_FAILED = _("Could not display catalog")


def _show_catalog_error(layout) -> None:
    if layout.status_label is not None:
        layout.status_label.set_text(_CATALOG_APPLY_FAILED)
    if layout.catalog_stack is not None:
        layout.catalog_stack.set_visible_child_name("error")


def _search_query(layout) -> str:
    entry = getattr(layout, "search_entry", None)
    return entry.get_text() if entry is not None else ""


def _loaded_catalog_page(layout, n_roots: int) -> str:
    if n_roots or _search_query(layout):
        return "tree"
    return "empty"


def _render_catalog(app, layout, entries, extra_expand=()) -> None:
    from navskel.catalog_tree import (
        CatalogEntry, count_servers, search_catalog, with_favorites)
    from navskel.ui.catalog import refresh_catalog_store

    pending = getattr(app, "_restore_expanded_folders", None)
    if pending is not None:
        app._restore_expanded_folders = None
        extra_expand = tuple(pending) + tuple(extra_expand)
    query = _search_query(layout)
    if query:
        visible, count = search_catalog(entries, query)
        state = None
        expand_all = True
        layout.status_label.set_text(ngettext(
            "%(count)s server found", "%(count)s servers found", count
        ) % {"count": count})
    else:
        visible = with_favorites(entries, _("Favorites")) \
            if not entries or isinstance(entries[0], CatalogEntry) else entries
        state = getattr(app, "_pre_filter_state", None)
        expand_all = False
        app._pre_filter_state = None
    args = (layout.tree_root, layout.tree_model, layout.tree_selection, visible)
    if query or state is not None:
        refresh_catalog_store(
            *args, extra_expand=extra_expand, state=state,
            expand_all=expand_all)
    elif extra_expand:
        refresh_catalog_store(*args, extra_expand)
    else:
        refresh_catalog_store(*args)
    n_roots = layout.tree_root.get_n_items()
    layout.catalog_stack.set_visible_child_name(
        _loaded_catalog_page(layout, n_roots))
    setter = getattr(layout, "set_catalog_counts", None)
    if callable(setter):
        setter(count_servers(entries))
    search = getattr(layout, "search_entry", None)
    if search is not None:
        search.set_sensitive(True)


def _apply_catalog(app, layout, generation, data, error) -> bool:
    if generation != getattr(app, "_catalog_generation", None):
        return False
    if layout.catalog_stack is None:
        return False
    if error is not None:
        if layout.status_label is not None:
            layout.status_label.set_text(_CATALOG_LOAD_FAILED)
        layout.catalog_stack.set_visible_child_name("error")
        return False
    try:
        entries, apply = _snapshot_entries(app, data)
        if apply:
            app._catalog_entries = entries
            _render_catalog(app, layout, entries)
    except Exception:
        log_failure("отображение каталога")
        _show_catalog_error(layout)
        return False
    return False


_SAVE_FAILED = _("Could not save")
_SAVE_OK = _("Server saved")
_KEY_CHECK_FAILED = _(
    "Key file unavailable: check the path and read permissions")
_SAVE_NEUTRAL = _("Changes were not saved. Data is unchanged.")
_SETTINGS_SAVE_FAILED = _("Could not save settings")
_SETTINGS_SAVED = _("Settings saved")


def _context_folder(layout):
    node = _selected_node(layout)
    if node is None:
        return None
    return node.node_id if node.is_folder else node.parent_id


def _btn_new_folder(app, layout) -> None:
    _act_new_folder(app, layout,
                    parent_id=_context_folder(layout))


def _menu_new_folder(app, layout, node=None, *_a):
    _act_new_folder(app, layout,
                    parent_id=node.node_id
                    if (node is not None and node.is_folder) else None)


def _menu_new_root_folder(app, layout, *_a):
    _act_new_folder(app, layout, parent_id=None)


def _open_server_editor(app, layout, preset_folder_id=None) -> None:
    _open_server_form(app, layout, preset_folder_id, quick=False)


def _open_quick_connect(app, layout, preset_folder_id=None) -> None:
    _open_server_form(app, layout, preset_folder_id, quick=True)


def _open_server_form(app, layout, preset_folder_id=None, *, quick=False) -> None:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib

    from navskel.storage import Storage, default_database_path

    existing = getattr(app, "_editor_dialog", None)
    if existing is not None:
        try:
            if existing.get_visible():
                existing.present()
                return
        except Exception:
            app._editor_dialog = None

    generation = getattr(app, "_editor_generation", 0) + 1
    app._editor_generation = generation
    path = default_database_path()

    def worker() -> None:
        folders, saved_routes, error = [], [], None
        try:
            with Storage.open(path) as storage:
                folders = [(f.id, f.name, f.parent_id)
                           for f in storage.list_folders()]
                if quick:
                    from navskel.ui.quick_connect import collect_saved_routes
                    saved_routes = collect_saved_routes(storage.list_servers())
        except Exception as exc:
            error = exc
        GLib.idle_add(_open_editor_with_folders, app, layout,
                      generation, folders, error, preset_folder_id, quick,
                      saved_routes)

    _start_database_worker(app, worker, "editor-folders-loader")


def _open_editor_with_folders(app, layout, generation, folders, error,
                              preset_folder_id=None, quick=False,
                              saved_routes=None) -> bool:
    if generation != getattr(app, "_editor_generation", None):
        return False
    if layout.catalog_stack is None:
        return False
    if error is not None:
        layout.status_label.set_text(_CATALOG_LOAD_FAILED)
        return False
    initial = {"folder_id": preset_folder_id} \
        if preset_folder_id is not None else None
    if quick:
        from navskel.ui.quick_connect import open_quick_connect

        dialog = open_quick_connect(
            layout.window, folders,
            lambda action, data: _on_quick_result(
                app, layout, action, data),
            initial=initial, saved_routes=saved_routes)
    else:
        from navskel.ui.server_editor import open_server_editor

        dialog = open_server_editor(
            layout.window, folders,
            lambda data: _on_editor_result(app, layout, data),
            initial=initial)
    app._editor_dialog = dialog
    return False


def _close_editor_dialog(app) -> None:
    dialog = getattr(app, "_editor_dialog", None)
    app._editor_dialog = None
    if dialog is not None:
        try:
            dialog.destroy()
        except Exception:
            pass


def _on_editor_result(app, layout, data) -> None:
    if data is None:
        app._editor_dialog = None
        return
    if layout.catalog_stack is None:
        return
    from navskel.ui.server_editor import form_to_server_kwargs

    try:
        kwargs = form_to_server_kwargs(data)
    except ValueError:
        _save_failed(app, layout, None)
        return
    _save_server_async(app, layout, kwargs,
                       hop_ids=tuple(getattr(data, "hop_ids", ()) or ()))


def _on_quick_result(app, layout, action, data) -> None:
    if action is None:
        app._editor_dialog = None
        return
    if layout.catalog_stack is None:
        return
    from navskel.ui.quick_connect import (
        quick_form_to_server_kwargs,
        quick_form_to_snapshot,
    )

    if action == "save":
        try:
            kwargs = quick_form_to_server_kwargs(data, for_save=True)
        except ValueError:
            _save_failed(app, layout, getattr(app, "_editor_dialog", None))
            return
        _save_server_async(app, layout, kwargs)
        return
    if action != "connect":
        return
    app._editor_dialog = None
    route_server_id = getattr(data, "route_server_id", None)
    if route_server_id is not None:
        from navskel.ui.ssh_tab import open_saved_route_session

        open_saved_route_session(app, layout, route_server_id)
        return
    try:
        snapshot = quick_form_to_snapshot(data)
    except ValueError:
        from navskel.ui.ssh_tab import STATUS_OPEN_FAILED

        layout.status_label.set_text(STATUS_OPEN_FAILED)
        return
    from navskel.ui.ssh_tab import open_snapshot_session

    open_snapshot_session(app, layout, snapshot)


def _persist_server(path, kwargs, hop_ids=None):
    import os

    from navskel.models import AuthMethod, Server
    from navskel.storage import Storage
    from navskel.ui.server_editor import KeyFileUnavailableError

    if kwargs.get("auth_method") is AuthMethod.KEY_FILE:
        key_path = kwargs.get("key_path")
        if not key_path or not os.path.isfile(key_path) \
                or not os.access(key_path, os.R_OK):
            raise KeyFileUnavailableError(key_path)
    from navskel.catalog_ops import create_server, create_server_route

    with Storage.open(path) as storage:
        _LOG.debug("Persistent profile save write started")
        if hop_ids:
            server = create_server_route(storage, kwargs, hop_ids)
        else:
            server = create_server(storage, kwargs)
        _LOG.info("Persistent profile saved")
        return server, _read_snapshot(storage)


def _save_server_async(app, layout, kwargs, *, hop_ids=None) -> None:
    _LOG.debug("Profile save requested")
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib

    from navskel.storage import default_database_path

    if getattr(app, "_save_in_flight", False):
        return
    app._save_in_flight = True
    generation = getattr(app, "_save_generation", 0) + 1
    app._save_generation = generation
    path = default_database_path()

    def worker() -> None:
        data, error = None, None
        try:
            if hop_ids:
                data = _persist_server(path, kwargs, hop_ids)
            else:
                data = _persist_server(path, kwargs)
        except Exception as exc:
            error = exc
        GLib.idle_add(_after_save, app, layout, generation, data, error)

    _start_database_worker(app, worker, "server-saver")


def _save_failed(app, layout, dialog) -> None:
    if dialog is not None:
        try:
            dialog.set_sensitive(True)
        except Exception:
            pass
    if layout.catalog_stack is not None:
        layout.status_label.set_text(_SAVE_FAILED)


def _after_save(app, layout, generation, data, error) -> bool:
    if generation != getattr(app, "_save_generation", None):
        return False
    app._save_in_flight = False
    if layout.catalog_stack is None:
        _close_editor_dialog(app)
        return False
    dialog = getattr(app, "_editor_dialog", None)
    if error is not None:
        if dialog is not None:
            try:
                dialog.set_sensitive(True)
            except Exception:
                pass
            from navskel.ui.server_editor import (
                KeyFileUnavailableError,
                show_field_error,
            )

            if isinstance(error, KeyFileUnavailableError):
                shown = show_field_error(dialog, "key_path",
                                         _KEY_CHECK_FAILED)
            elif catalog_error_message(error) is not None:
                shown = show_field_error(dialog, "name", _NAME_TAKEN)
            else:
                from navskel.models import ValidationError as _VE
                from navskel.ui.error_messages import validation_error_message
                if isinstance(error, _VE):
                    shown = show_field_error(
                        dialog, "__all__", validation_error_message(error))
                else:
                    shown = show_field_error(dialog, "__all__", _SAVE_NEUTRAL)
            if not shown:
                layout.status_label.set_text(_SAVE_FAILED)
        else:
            layout.status_label.set_text(_SAVE_FAILED)
        return False
    _close_editor_dialog(app)
    if not data or not data[0]:
        if layout.catalog_stack is not None:
            layout.status_label.set_text(_SAVE_FAILED)
        return False
    server, catalog = data
    _apply_reload(app, layout, catalog, _SAVE_OK,
                  select_id=server.id,
                  target_folder_id=server.folder_id)
    return False


_OP_FAILED = _("Operation failed")
_NAME_TAKEN = _("A server with this name already exists")


def _selected_node(layout):
    row = layout.tree_selection.get_selected_item()
    return row.get_item() if row is not None else None


def _run_catalog_task(app, layout, name: str, worker_fn, on_done, *,
                      initialize: bool = True) -> None:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib

    _LOG.debug("Catalog UI operation entry: operation=%s", name)
    in_flight = getattr(app, "_catalog_ops_in_flight", set())
    if name in in_flight:
        return
    in_flight.add(name)
    app._catalog_ops_in_flight = in_flight
    generation = getattr(app, "_ops_generation", 0)
    app._ops_generation = generation

    def worker() -> None:
        result, error = None, None
        try:
            from navskel.storage import Storage

            with Storage.open(_db_path(), initialize=initialize) as storage:
                result = worker_fn(storage)
        except Exception as exc:
            error = exc
        _LOG.log(logging.ERROR if error else logging.DEBUG,
                 "Catalog operation finished operation=%s error=%s",
                  name, type(error).__name__ if error is not None else "none")
        GLib.idle_add(_finish_catalog_task, app, layout, generation,
                      name, result, error, on_done)

    _start_database_worker(app, worker, f"catalog-op-{name}")


def _finish_catalog_task(app, layout, generation, name, result, error,
                         on_done) -> bool:
    in_flight = getattr(app, "_catalog_ops_in_flight", set())
    in_flight.discard(name)
    if generation != getattr(app, "_ops_generation", None):
        return False
    if layout.catalog_stack is None:
        return False
    if error is not None:
        message = catalog_error_message(error)
        layout.status_label.set_text(
            message if message is not None else _OP_FAILED)
    if on_done is not None:
        try:
            on_done(result, error)
        except Exception:
            log_failure(f"завершение операции каталога: {name}")
            if layout.status_label is not None:
                layout.status_label.set_text(_OP_FAILED)
    return False


def _apply_reload(app, layout, data, status: str, select_id=None,
                  target_folder_id=None) -> None:
    try:
        from navskel.catalog_tree import folder_ancestor_ids
        from navskel.ui.catalog import expand_node_by_id, select_node_by_id

        entries, apply = _snapshot_entries(app, data)
        extra_expand = folder_ancestor_ids(entries, target_folder_id) \
            if target_folder_id is not None else ()
        if apply:
            app._catalog_entries = entries
            _render_catalog(app, layout, entries, extra_expand=extra_expand)
        else:
            for folder_id in extra_expand:
                expand_node_by_id(layout.tree_model, folder_id)
        if select_id is not None:
            select_node_by_id(layout.tree_model, layout.tree_selection,
                              select_id)
        layout.status_label.set_text(status)
    except Exception:
        log_failure("обновление каталога после операции")
        if layout.catalog_stack is not None:
            _show_catalog_error(layout)


def _reload_after(worker_main):
    def run(storage):
        return worker_main(storage), _read_snapshot(storage)

    return run


def _db_path():
    from navskel.storage import default_database_path

    return default_database_path()


def _focus_catalog_result(layout) -> None:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    selected = _selected_node(layout)
    if selected is None or selected.is_virtual:
        position = Gtk.INVALID_LIST_POSITION
        for i in range(layout.tree_model.get_n_items()):
            row = layout.tree_model.get_item(i)
            node = row.get_item() if row is not None else None
            if node is not None and not node.is_folder and not node.is_virtual:
                position = i
                break
        layout.tree_selection.set_selected(position)
    position = layout.tree_selection.get_selected()
    if position != Gtk.INVALID_LIST_POSITION:
        layout.tree_list.scroll_to(position, Gtk.ListScrollFlags.FOCUS)
    layout.tree_list.grab_focus()


def _on_search_changed(app, layout) -> None:
    from navskel.ui.catalog import _capture_tree_state

    query = _search_query(layout)
    previous = getattr(app, "_catalog_query", "")
    try:
        if query and not previous:
            app._pre_filter_state = _capture_tree_state(
                layout.tree_model, layout.tree_selection)
        app._catalog_query = query
        _render_catalog(app, layout, getattr(app, "_catalog_entries", ()))
        if not query:
            layout.status_label.set_text(_("Ready"))
    except Exception:
        log_failure("фильтрация каталога")
        _show_catalog_error(layout)


def _install_catalog_search(app, layout) -> None:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, Gtk

    search = layout.search_entry
    search.connect(
        "search-changed", lambda _entry: _on_search_changed(app, layout))
    search.connect("stop-search", lambda entry: entry.set_text(""))
    keys = Gtk.EventControllerKey()
    keys.set_name("catalog-search-keys")
    keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

    def on_key_pressed(_controller, keyval, _keycode, _state):
        if keyval not in (Gdk.KEY_Down, Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            return False
        _focus_catalog_result(layout)
        return True

    keys.connect("key-pressed", on_key_pressed)
    search.add_controller(keys)


def _folder_service(storage):
    from navskel.folders import FolderService

    return FolderService(storage)


def _node_kind(node) -> str:
    if node is None:
        return "empty"
    if getattr(node, "is_virtual", False):
        return "favorites"
    return "folder" if node.is_folder else "server"


def _act_open(app, layout, node=None, *_a):
    from navskel.ui.ssh_tab import open_server_session

    open_server_session(app, layout, node)


def _act_new_server(app, layout, folder_id=None, *_a):
    _open_server_editor(app, layout, preset_folder_id=folder_id)


def _menu_new_server(app, layout, node=None, *_a):
    _act_new_server(app, layout,
                    folder_id=node.node_id
                    if (node is not None and node.is_folder) else None)


def _act_new_folder(app, layout, parent_id=None, *_a):
    from navskel.ui.catalog_menu import rename_folder_dialog
    from navskel.ui.server_editor import show_field_error

    def on_name(name, dlg):
        if name is None:
            dlg.destroy()
            return
        def work(storage):
            from navskel.catalog_ops import create_folder
            return create_folder(storage, name, parent_id)
        def done(res, err):
            if res is None:
                message = catalog_error_message(err)
                shown = show_field_error(
                    dlg, "rename",
                    message if message is not None else _OP_FAILED)
                if not shown and layout.catalog_stack is not None:
                    layout.status_label.set_text(_OP_FAILED)
                return
            dlg.destroy()
            _apply_reload(app, layout, res[1], _("Folder created"),
                          select_id=res[0].id,
                          target_folder_id=res[0].parent_id)
        _run_catalog_task(app, layout, "new-folder",
                          _reload_after(work), done)

    rename_folder_dialog(layout.window, "", on_name, title=_("New folder"))


def _act_rename(app, layout, node, *_a):
    from navskel.ui.catalog_menu import rename_folder_dialog
    from navskel.ui.server_editor import show_field_error

    def on_name(name, dlg):
        if name is None:
            dlg.destroy()
            return
        def work(storage):
            from navskel.catalog_ops import rename_folder
            rename_folder(storage, node.node_id, name)
            return None
        def done(res, err):
            if res is None:
                message = catalog_error_message(err)
                shown = show_field_error(
                    dlg, "rename",
                    message if message is not None else _OP_FAILED)
                if not shown and layout.catalog_stack is not None:
                    layout.status_label.set_text(_OP_FAILED)
                return
            dlg.destroy()
            _apply_reload(app, layout, res[1], _("Folder renamed"))
        _run_catalog_task(app, layout, "rename",
                          _reload_after(work), done)

    rename_folder_dialog(layout.window, node.name, on_name)


def _act_delete(app, layout, node, *_a):
    from navskel.ui.catalog_menu import confirm_delete

    def do_delete(_ignored):
        def work(storage):
            from navskel.catalog_ops import delete_folder_cascade, delete_server
            if node.is_folder:
                count = delete_folder_cascade(
                    storage, _folder_service(storage), node.node_id)
                return ("folder", count)
            delete_server(storage, node.node_id)
            return ("server", None)
        def done(res, err):
            if res is None:
                return
            (kind, payload), data = res
            if kind == "folder":
                from navskel.ui.catalog_menu import format_cascade_count
                status = _("Deleted: %(items)s") % {
                    "items": format_cascade_count(payload),
                }
            else:
                status = _("Server “%(name)s” deleted") % {"name": node.name}
            _apply_reload(app, layout, data, status)
        _run_catalog_task(app, layout, "delete", _reload_after(work),
                          done)

    if node.is_folder:
        def with_count(count):
            if count is None:
                if layout.catalog_stack is not None:
                    layout.status_label.set_text(_OP_FAILED)
                return
            from navskel.ui.catalog_menu import format_cascade_count
            text = _(
                "Will be deleted: %(items)s. This action cannot be undone."
            ) % {"items": format_cascade_count(count)}
            confirm_delete(layout.window, text,
                           lambda ok: do_delete(None) if ok else None)
        def count_work(storage):
            from navskel.catalog_ops import count_cascade
            return count_cascade(storage, node.node_id)
        _run_catalog_task(app, layout, "count", count_work,
                          lambda res, err: with_count(res))
        return
    confirm_delete(
        layout.window,
        _("Delete server “%(name)s”? This action cannot be undone.") % {
            "name": node.name,
        },
        lambda ok: do_delete(None) if ok else None)


def _move_catalog_node(app, layout, node_id: str, is_folder: bool,
                       target_id: str | None) -> None:
    def work(storage):
        from navskel.catalog_ops import move_folder, move_server

        if is_folder:
            return move_folder(storage, node_id, target_id)
        return move_server(storage, node_id, target_id)

    def done(res, err):
        if res is None:
            if err is None and layout.catalog_stack is not None:
                layout.status_label.set_text(_OP_FAILED)
            return
        moved, data = res
        if not moved:
            return
        _apply_reload(app, layout, data, _("Moved"), select_id=node_id,
                      target_folder_id=target_id)

    _run_catalog_task(app, layout, "move", _reload_after(work), done)


def _install_catalog_dnd(app, layout) -> None:
    from navskel.ui.catalog_dnd import install_catalog_dnd

    app._catalog_dnd = install_catalog_dnd(
        layout.tree_list,
        lambda: bool(_search_query(layout)),
        lambda node_id, is_folder, target_id: _move_catalog_node(
            app, layout, node_id, is_folder, target_id))


def _act_move(app, layout, node, *_a):
    def with_folders(payload):
        if payload is None:
            return
        folders, forbidden = payload
        from navskel.ui.catalog_menu import move_folder_dialog
        from navskel.ui.catalog_menu import move_targets
        from navskel.ui.server_editor import folder_display_paths

        paths = folder_display_paths(folders)
        targets = move_targets(paths, node.node_id, forbidden)

        def on_target(accepted, target_id):
            if not accepted:
                return
            if node.is_folder and target_id in forbidden:
                layout.status_label.set_text(_OP_FAILED)
                return
            _move_catalog_node(app, layout, node.node_id, node.is_folder,
                               target_id)

        move_folder_dialog(layout.window, targets, on_target)

    def folders_work(storage):
        folders = [(f.id, f.name, f.parent_id)
                   for f in storage.list_folders()]
        forbidden = set()
        if node.is_folder:
            forbidden.add(node.node_id)
            forbidden |= set(storage.descendant_folder_ids(node.node_id))
        return folders, forbidden
    _run_catalog_task(app, layout, "move-folders", folders_work,
                      lambda res, err: with_folders(res))


def _act_favorite(app, layout, node, *_a):
    if node is None or node.is_folder:
        return

    favorite = not node.favorite

    def work(storage):
        from navskel.catalog_ops import set_favorite
        return set_favorite(storage, node.node_id, favorite)

    def done(res, err):
        if res is None:
            return
        _server, data = res
        status = _("Added to favorites") if favorite else _(
            "Removed from favorites")
        _apply_reload(app, layout, data, status, select_id=node.node_id)

    _run_catalog_task(app, layout, "favorite", _reload_after(work), done)


def _act_duplicate(app, layout, node, *_a):
    if node is None or node.is_folder:
        return

    def work(storage):
        from navskel.catalog_ops import duplicate_server
        return duplicate_server(storage, node.node_id)

    def done(res, err):
        if res is None:
            return
        copy, data = res
        _apply_reload(app, layout, data, _("Server duplicated"),
                      select_id=copy.id,
                      target_folder_id=copy.folder_id)

    _run_catalog_task(app, layout, "duplicate", _reload_after(work),
                      done)


def _act_edit(app, layout, node, *_a):
    edit_saved_server(app, layout, node.node_id)


def edit_saved_server(app, layout, server_id, *, key_notice=None):
    existing = getattr(app, "_editor_dialog", None)
    if existing is not None:
        try:
            if existing.get_visible():
                existing.present()
                return
        except Exception:
            app._editor_dialog = None

    def with_data(payload):
        if payload is None:
            if layout.catalog_stack is not None:
                layout.status_label.set_text(_OP_FAILED)
            return
        kwargs, folders, route_candidates = payload
        from navskel.ui.server_editor import open_server_editor

        def on_result(data):
            if data is None:
                app._editor_dialog = None
                return
            _save_server_edit_async(app, layout, server_id, data)
        dialog = open_server_editor(layout.window, folders, on_result,
                                    initial=kwargs,
                                    route_candidates=route_candidates,
                                    self_id=server_id)
        app._editor_dialog = dialog
        if key_notice is not None:
            from navskel.ui.server_editor import show_field_error
            show_field_error(dialog, "key_path", key_notice)

    def work(storage):
        server = storage.get_server(server_id)
        if server is None:
            raise ValueError("Сервер не найден")
        kwargs = dict(name=server.name, host=server.host, port=server.port,
                      username=server.username, auth_method=server.auth_method,
                      key_path=server.key_path, folder_id=server.folder_id,
                      note=server.note, color=server.color,
                      environment=server.environment,
                      initial_sftp_path=server.initial_sftp_path,
                      hop_ids=tuple(server.hop_ids))
        folders = [(f.id, f.name, f.parent_id)
                   for f in storage.list_folders()]
        route_candidates = [
            (s.id, f"{s.name} ({s.username}@{s.host}:{s.port})", bool(s.hop_ids))
            for s in storage.list_servers()
        ]
        return kwargs, folders, route_candidates
    _run_catalog_task(app, layout, "edit-load", work,
                      lambda res, err: with_data(res))


def _save_server_edit_async(app, layout, server_id, form_data) -> None:
    from navskel.ui.server_editor import (
        KeyFileUnavailableError,
        form_to_server_kwargs,
    )

    if form_data is None:
        app._editor_dialog = None
        return
    try:
        kwargs = form_to_server_kwargs(form_data, allow_missing_key=True)
    except ValueError:
        layout.status_label.set_text(_SAVE_FAILED)
        return

    def work(storage):
        import os

        if kwargs.get("auth_method") is not None and \
                kwargs["auth_method"].value == "key_file":
            key_path = kwargs.get("key_path")
            if key_path is None:
                saved = storage.get_server(server_id)
                if saved is None or not saved.needs_key:
                    raise KeyFileUnavailableError(key_path)
            elif not os.path.isfile(key_path) or not os.access(key_path, os.R_OK):
                raise KeyFileUnavailableError(key_path)
        from navskel.catalog_ops import edit_server_route
        hop_ids = tuple(getattr(form_data, "hop_ids", ()) or ())
        server = edit_server_route(storage, server_id, kwargs, hop_ids)
        _LOG.info("Persistent profile saved")
        return server

    def done(res, err):
        dialog = getattr(app, "_editor_dialog", None)
        if err is not None:
            if dialog is not None:
                try:
                    dialog.set_sensitive(True)
                except Exception:
                    pass
                from navskel.ui.server_editor import show_field_error
                if isinstance(err, KeyFileUnavailableError):
                    show_field_error(dialog, "key_path",
                                     _KEY_CHECK_FAILED)
                elif catalog_error_message(err) is not None:
                    show_field_error(dialog, "name", _NAME_TAKEN)
                else:
                    from navskel.models import ValidationError as _VE
                    from navskel.ui.error_messages import (
                        validation_error_message)
                    if isinstance(err, _VE):
                        show_field_error(dialog, "hop_ids",
                                         validation_error_message(err))
                    else:
                        show_field_error(dialog, "__all__", _SAVE_NEUTRAL)
            if layout.catalog_stack is not None:
                layout.status_label.set_text(_SAVE_FAILED)
            return
        _close_editor_dialog(app)
        if not res or not res[0]:
            if layout.catalog_stack is not None:
                layout.status_label.set_text(_SAVE_FAILED)
            return
        server, data = res
        _apply_reload(app, layout, data, _SAVE_OK,
                      select_id=server.id,
                      target_folder_id=server.folder_id)

    _run_catalog_task(app, layout, "edit-save", _reload_after(work),
                      done)


def _apply_current_theme(app, system_scheme=None) -> None:
    from navskel.ui import builders
    from navskel.ui.catalog_icons import invalidate
    from navskel.ui.theme import apply_terminal_theme, apply_theme

    if system_scheme is None and app._ui_settings.theme == "system":
        tracker = getattr(app, "_scheme_tracker", None)
        if tracker is not None:
            system_scheme = tracker.effective()[0]
    apply_theme(app._ui_settings.theme, system_scheme=system_scheme)
    builders.refresh_app_css(app._ui_settings.terminal_theme)
    invalidate()
    _rebind_catalog_rows(app)
    _refresh_sftp_row_icons(app)
    for tab in getattr(app, "_ssh_tabs", {}).values():
        terminal = getattr(tab, "terminal", None)
        if terminal is not None:
            apply_terminal_theme(
                terminal,
                terminal_theme=app._ui_settings.terminal_theme)


def _refresh_sftp_row_icons(app) -> None:
    layout = getattr(app, "_main_layout", None)
    panel = getattr(layout, "sftp_panel", None)
    if panel is None:
        return
    try:
        panel.refresh_row_icons()
    except Exception:
        from navskel.ui import log_failure

        log_failure("обновление значков таблицы SFTP после смены темы")


def _rebind_catalog_rows(app) -> None:
    layout = getattr(app, "_main_layout", None)
    view = getattr(layout, "tree_list", None)
    selection = getattr(layout, "tree_selection", None)
    if view is None or selection is None:
        return
    try:
        view.set_model(None)
        view.set_model(selection)
    except Exception:
        from navskel.ui import log_failure

        log_failure("пересоздание строк каталога после смены темы")


def _apply_current_scale(app) -> None:
    layout = getattr(app, "_main_layout", None)
    if layout is None:
        return
    try:
        layout.set_ui_scale(getattr(app._ui_settings, "ui_scale", None))
    except Exception:
        from navskel.ui import log_failure

        log_failure("масштаб интерфейса")
    _rebind_catalog_rows(app)
    _refresh_sftp_row_icons(app)


def _watch_system_scheme(app) -> None:
    tracker = getattr(app, "_scheme_tracker", None)
    if tracker is None:
        from navskel.ui.theme import SystemScheme

        tracker = SystemScheme()
        app._scheme_tracker = tracker

        def on_scheme(scheme, _source) -> None:
            if getattr(app._ui_settings, "theme", "system") != "system":
                return
            _apply_current_theme(app, system_scheme=scheme)

        tracker.on_change(on_scheme)
        try:
            tracker.subscribe()
        except Exception:
            from navskel.ui import log_failure

            log_failure("подписка на цветовую схему ОС")
        _install_scheme_focus_refresh(app, tracker)


def _install_scheme_focus_refresh(app, tracker) -> None:
    import time

    layout = getattr(app, "_main_layout", None)
    window = getattr(layout, "window", None)
    if window is None:
        return
    state = {"last": 0.0}

    def on_active(widget, _pspec):
        try:
            if not widget.is_active():
                return
            now = time.monotonic()
            if now - state["last"] < 2.0:
                return
            state["last"] = now
            if getattr(app._ui_settings, "theme", "system") != "system":
                return
            tracker.refresh_portal()
        except Exception:
            from navskel.ui import log_failure

            log_failure("пере-чтение цветовой схемы при фокусе")

    try:
        window.connect("notify::is-active", on_active)
    except Exception:
        from navskel.ui import log_failure

        log_failure("подписка на фокус окна для цветовой схемы")


def _apply_current_font(app) -> None:
    from navskel.ui.terminal_font import apply_terminal_font

    font = getattr(app._ui_settings, "terminal_font", None)
    for tab in getattr(app, "_ssh_tabs", {}).values():
        terminal = getattr(tab, "terminal", None)
        if terminal is not None:
            apply_terminal_font(terminal, font)


def _open_preferences(app, layout) -> None:
    existing = getattr(app, "_preferences_dialog", None)
    if existing is not None:
        try:
            if existing.get_visible():
                existing.present()
                return
        except Exception:
            app._preferences_dialog = None
    from navskel.ui.preferences import open_preferences

    dialog = open_preferences(
        layout.window, app._ui_settings,
        lambda settings: _on_preferences_result(app, layout, settings),
        getattr(app, "_logging_runtime", None))
    app._preferences_dialog = dialog


def _close_preferences_dialog(app) -> None:
    dialog = getattr(app, "_preferences_dialog", None)
    app._preferences_dialog = None
    if dialog is not None:
        dialog.destroy()


def _on_preferences_result(app, layout, settings) -> None:
    if settings is None:
        app._preferences_dialog = None
        return
    _save_preferences_async(app, layout, settings)


def _save_preferences_async(app, layout, settings) -> None:
    _LOG.debug("Preferences save requested")
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib

    from navskel.storage import Storage, default_database_path

    if (getattr(app, "_settings_save_in_flight", False)
            or getattr(layout, "_final_settings_started", False)):
        return
    started = time.monotonic()
    previous = app._ui_settings
    dialog = getattr(app, "_preferences_dialog", None)
    request = getattr(dialog, "logging_request", None)
    edits = getattr(dialog, "logging_edits", frozenset())
    app._settings_save_in_flight = True
    generation = getattr(app, "_settings_generation", 0) + 1
    app._settings_generation = generation
    path = default_database_path()

    def worker() -> None:
        error = None
        try:
            from navskel.settings import save_ui_changes

            if request is not None:
                from navskel.logging_setup import apply_logging
                apply_logging(app._logging_runtime, *request)
            with Storage.open(path) as storage:
                with storage.transaction():
                    save_ui_changes(storage, settings, previous, logging_edits=edits)
        except Exception as exc:
            error = exc
        _LOG.log(logging.ERROR if error else logging.INFO,
                 "Preferences save result=%s elapsed_ms=%.1f",
                 type(error).__name__ if error else "committed",
                 (time.monotonic() - started) * 1000)
        GLib.idle_add(_after_preferences_save, app, layout, generation,
                      settings, error)

    _start_database_worker(app, worker, "settings-saver")


def _after_preferences_save(app, layout, generation, settings, error) -> bool:
    if generation != getattr(app, "_settings_generation", None):
        return False
    app._settings_save_in_flight = False
    if layout.catalog_stack is None:
        app._preferences_dialog = None
        return False
    dialog = getattr(app, "_preferences_dialog", None)
    if error is not None:
        from navskel.ui.preferences import show_preferences_error

        log_failure("сохранение настроек", error)
        from navskel.logging_setup import LoggingError
        message = _SETTINGS_SAVE_FAILED
        if isinstance(error, LoggingError):
            message = _("Could not initialize the application log. Check the state directory.")
        if getattr(dialog, "refresh_logging", None):
            dialog.refresh_logging()
        show_preferences_error(dialog, message)
        layout.status_label.set_text(message)
        return False
    app._ui_settings = settings
    _apply_current_theme(app)
    _apply_current_scale(app)
    _apply_current_font(app)
    _close_preferences_dialog(app)
    layout.status_label.set_text(_SETTINGS_SAVED)
    return False


_ACTIONS = {
    "cat.open": _act_open,
    "cat.edit": _act_edit,
    "cat.delete": _act_delete,
    "cat.move": _act_move,
    "cat.rename": _act_rename,
    "cat.duplicate": _act_duplicate,
    "cat.favorite": _act_favorite,
    "cat.new-server": _menu_new_server,
    "cat.new-folder": _menu_new_folder,
    "cat.new-root-folder": _menu_new_root_folder,
}


def _dispatch_menu_action(app, layout, action_name: str, node) -> None:
    handler = _ACTIONS.get(action_name)
    if handler is None:
        return
    try:
        handler(app, layout, node)
    except Exception:
        log_failure(f"действие каталога: {action_name}")
        if layout.catalog_stack is not None:
            layout.status_label.set_text(_OP_FAILED)


_NOTHING_SELECTED = _("Select a catalog item")
_KEYBOARD_MENU_POINT = (40, 40)


def _graphene_point(x, y):
    import gi

    gi.require_version("Graphene", "1.0")
    from gi.repository import Graphene

    point = Graphene.Point()
    point.x, point.y = float(x), float(y)
    return point


def _menu_point(widget, target, x, y, make_point=_graphene_point):
    ok, out = widget.compute_point(target, make_point(x, y))
    if not ok:
        return None
    return out.x, out.y


def _show_row_menu(app, layout, node, row_widget, x, y) -> None:
    from navskel.ui import catalog

    catalog.select_node_by_id(
        layout.tree_model, layout.tree_selection, node.node_id,
        getattr(node, "section", "catalog"))
    point = _menu_point(row_widget, layout.tree_list, x, y)
    if point is None:
        log_failure("меню строки: координаты строки недоступны")
        layout.status_label.set_text(_OP_FAILED)
        return
    _popup_menu(app, layout, _node_kind(node), point[0], point[1], node)


def _show_empty_menu(app, layout, picked, x, y, is_row) -> bool:
    from navskel.ui.catalog import is_empty_area

    if not is_empty_area(picked, layout.tree_list, is_row):
        return False
    _popup_menu(app, layout, "empty", x, y, None)
    return True


def _handle_shortcut(app, layout, action: str) -> None:
    node = _selected_node(layout)
    if action == "menu":
        x, y = _KEYBOARD_MENU_POINT
        _popup_menu(app, layout, _node_kind(node), x, y, node)
        return
    if node is None or getattr(node, "is_virtual", False):
        layout.status_label.set_text(_NOTHING_SELECTED)
        return
    if action == "rename" and not node.is_folder:
        _dispatch_menu_action(app, layout, "cat.edit", node)
        return
    name = {"rename": "cat.rename", "delete": "cat.delete"}[action]
    _dispatch_menu_action(app, layout, name, node)


def _install_catalog_menu(app, layout) -> None:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    from navskel.ui import catalog

    def row_menu_handler(node, row_widget, x, y) -> None:
        try:
            _show_row_menu(app, layout, node, row_widget, x, y)
        except Exception:
            log_failure("меню строки каталога")
            if layout.catalog_stack is not None:
                layout.status_label.set_text(_OP_FAILED)

    catalog.set_row_menu_handler(row_menu_handler)

    empty_gesture = Gtk.GestureClick(button=3)
    empty_gesture.set_name("gesture-empty-menu")

    def on_empty_pressed(g, n_press, x, y):
        try:
            picked = layout.catalog_stack.pick(x, y, Gtk.PickFlags.DEFAULT)
            if _show_empty_menu(app, layout, picked, x, y,
                                catalog.is_row_widget):
                g.set_state(Gtk.EventSequenceState.CLAIMED)
        except Exception:
            log_failure("меню пустого места каталога")
            if layout.catalog_stack is not None:
                layout.status_label.set_text(_OP_FAILED)

    empty_gesture.connect("pressed", on_empty_pressed)
    layout.catalog_stack.add_controller(empty_gesture)

    def shortcut_error() -> None:
        if layout.catalog_stack is not None:
            layout.status_label.set_text(_OP_FAILED)

    catalog.install_tree_shortcuts(
        layout.tree_list, lambda action: _handle_shortcut(app, layout, action),
        on_error=shortcut_error)


def _menu_action_handlers(app, layout, kind: str, node) -> list:
    from navskel.ui.catalog_menu import menu_spec

    def make(action_name):
        return lambda *_a: _dispatch_menu_action(app, layout, action_name,
                                                 node)

    return [(action_name, enabled, make(action_name))
            for action_name, _label, enabled in menu_spec(
                kind, open_enabled=True,
                favorite=getattr(node, "favorite", False))]


def _popup_menu(app, layout, kind: str, x, y, node) -> None:
    if kind == "favorites":
        return
    if kind == "empty" and layout.catalog_stack.get_visible_child_name() \
            not in ("tree", "empty"):
        return
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio

    from navskel.ui.catalog_menu import show_context_menu

    group = Gio.SimpleActionGroup()
    for action_name, enabled, callback in _menu_action_handlers(
            app, layout, kind, node):
        action = Gio.SimpleAction.new(action_name, None)
        action.set_enabled(enabled)
        action.connect("activate", callback)
        group.add_action(action)
    menu_parent = getattr(layout, "catalog_stack", None) or layout.tree_list
    if getattr(node, "favorite", False):
        show_context_menu(menu_parent, kind, x, y, group, favorite=True)
    else:
        show_context_menu(menu_parent, kind, x, y, group)


def _capture_expanded_folders(app, layout) -> tuple:
    from navskel.settings import MAX_EXPANDED_FOLDERS

    pending = getattr(app, "_restore_expanded_folders", None)
    if pending is not None:
        return pending
    if _search_query(layout):
        state = getattr(app, "_pre_filter_state", None)
        if state is not None:
            keys = state[1]
            ids = sorted({
                key[1] for key in keys
                if isinstance(key, tuple) and len(key) == 2
                and key[0] == "catalog"})
            return tuple(ids[:MAX_EXPANDED_FOLDERS])
        return app._ui_settings.expanded_folders
    tree_model = getattr(layout, "tree_model", None)
    if tree_model is None:
        return app._ui_settings.expanded_folders
    from navskel.ui.catalog import expanded_folder_ids

    return expanded_folder_ids(tree_model)[:MAX_EXPANDED_FOLDERS]


def _capture_ui_settings(app, layout):
    from dataclasses import replace

    current = app._ui_settings
    width, height = current.window_width, current.window_height
    if not layout.window.is_maximized():
        measured_width = layout.window.get_width()
        measured_height = layout.window.get_height()
        if 1 <= measured_width <= 16384 and 1 <= measured_height <= 16384:
            width, height = measured_width, measured_height
    visible = layout.is_sftp_visible()
    return replace(
        current,
        window_width=width,
        window_height=height,
        hpane_position=layout.hpane.get_position(),
        vpane_position=(layout.vpane.get_position() if visible
                        else layout._saved_vpane_position),
        bottom_position=(layout.bottom_group.get_position() if visible
                         else current.bottom_position),
        sftp_visible=visible,
        expanded_folders=_capture_expanded_folders(app, layout))


def _save_final_settings(app, layout, settings) -> None:
    _LOG.debug("Layout save requested")
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib

    if settings._source == "fallback":
        _LOG.warning("Skipping layout persistence after settings read failure")
        GLib.idle_add(_after_final_settings_save, app, layout, None)
        return

    from navskel.storage import Storage, default_database_path

    path = default_database_path()

    def worker() -> None:
        error = None
        try:
            from navskel.settings import save_ui_changes

            with Storage.open(path) as storage:
                with storage.transaction():
                    save_ui_changes(storage, settings, None)
        except Exception as exc:
            error = exc
        _LOG.log(logging.ERROR if error else logging.DEBUG, "Layout save error=%s",
                  type(error).__name__ if error is not None else "none")
        GLib.idle_add(_after_final_settings_save, app, layout, error)

    _start_database_worker(app, worker, "final-settings-saver")


def _after_final_settings_save(app, layout, error) -> bool:
    if layout.catalog_stack is None:
        return False
    if error is not None:
        log_failure("финальное сохранение настроек", error)
    _close_preferences_dialog(app)
    tunnels = getattr(app, "_tunnels", None)
    if tunnels is not None:
        tunnels.close()
        app._tunnels = None
    _invalidate_on_window_close(app, layout)
    # Release catalog factory callbacks on the GTK thread before finalization.
    layout.tree_list.set_factory(None)
    layout.window.destroy()
    app._ssh_window_closing = False
    app._ssh_window_finished = False
    return False


def _invalidate_on_window_close(app, layout) -> None:
    for name in ("_catalog_generation", "_editor_generation",
                 "_save_generation", "_ops_generation", "_ssh_generation",
                 "_settings_generation"):
        setattr(app, name, getattr(app, name, 0) + 1)
    app._save_in_flight = False
    app._settings_save_in_flight = False
    app._catalog_ops_in_flight = set()
    app._catalog_query = ""
    app._pre_filter_state = None
    app._restore_expanded_folders = None
    try:
        layout.search_entry = None
        layout.catalog_stack = None
        layout.tree_root = None
        layout.tree_model = None
        layout.tree_selection = None
        layout.status_label = None
    except Exception:
        pass


def _on_main_window_close(app, layout):
    from navskel.ui.ssh_tab import request_main_window_close

    if getattr(layout, "_final_settings_started", False):
        tunnels = getattr(app, "_tunnels", None)
        if tunnels is not None:
            tunnels.lifecycle.begin_shutdown()
        return True

    def finish():
        from gi.repository import GLib

        app._ssh_window_closing = True
        layout._final_settings_started = True
        transfer = getattr(app, "_catalog_transfer", None)
        if transfer is not None:
            transfer.close()
            app._catalog_transfer = None
        settings = _capture_ui_settings(app, layout)
        app._ui_settings = settings
        layout.begin_window_shutdown()
        layout.sftp_panel.close()
        tunnels = getattr(app, "_tunnels", None)
        if tunnels is not None:
            tunnels.lifecycle.begin_shutdown()
        started = GLib.get_monotonic_time()
        reported = False

        def finalize():
            nonlocal reported
            workers = tuple(worker.name for worker in getattr(app, "_database_workers", ())
                            if worker.is_alive())
            panel_busy = layout.sftp_panel.has_active_worker
            if tunnels is not None and not tunnels.lifecycle.shutdown_complete:
                cleanup_incomplete = any(
                    attempt.problem == "cleanup"
                    for attempt in tunnels.lifecycle.attempts.values())
                message = (
                    _("Tunnel cleanup incomplete. Close the window again to retry.")
                    if cleanup_incomplete else _("Stopping SSH tunnels…"))
                if layout.status_label.get_text() != message:
                    layout.status_label.set_text(message)
                return GLib.SOURCE_CONTINUE
            if workers or panel_busy:
                if not reported and GLib.get_monotonic_time() - started >= 5_000_000:
                    reported = True
                    layout.status_label.set_text(_("Finishing background work…"))
                    _LOG.warning("Window shutdown pending: database=%s SFTP panel=%s",
                                 workers, panel_busy)
                return GLib.SOURCE_CONTINUE
            _save_final_settings(app, layout, settings)
            return GLib.SOURCE_REMOVE

        if finalize():
            GLib.timeout_add(20, finalize)

    if request_main_window_close(app, layout, finish):
        return True
    finish()
    return True


def _show_startup_error(message: str) -> None:
    print(message, file=sys.stderr)
    try:
        import gi

        gi.require_version("Gdk", "4.0")
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gdk, GLib, Gtk
    except (ImportError, ValueError):
        return

    # A repeated GTK init_check can report success even if PyGObject never opened a display.
    if Gdk.Display.get_default() is None:
        return

    loop = GLib.MainLoop()
    dialog = Gtk.AlertDialog(message=message)
    dialog.set_buttons([_("Close")])
    dialog.set_default_button(0)
    dialog.set_cancel_button(0)
    dialog.choose(None, None, lambda _dialog, _result: loop.quit())
    loop.run()


def main(argv=None, ui_settings=None) -> int:
    from navskel.logging_setup import (
        configure_logging,
        install_glib_logging,
        log_startup_context,
        mark_unclean_exit,
        shutdown_logging,
    )

    try:
        runtime = configure_logging(sys.argv if argv is None else argv, ui_settings=ui_settings)
    except OSError:
        _show_startup_error(_("Could not initialize the application log. Check the state directory."))
        shutdown_logging(clean=False)
        return 1
    try:
        if runtime.startup_failed:
            _show_startup_error(_("Could not initialize the application log. Check the state directory."))
        try:
            from navskel.environment import (
                MIN_PARAMIKO_VERSION, VersionCheck, check_paramiko_version,
            )
        except ModuleNotFoundError as exc:
            if exc.name not in ("packaging", "packaging.version"):
                raise
            _LOG.critical("Required Debian package python3-packaging is missing")
            _show_startup_error(_(
                "Install python3-packaging with apt to start Navskel."
            ))
            return 1

        try:
            paramiko_version = metadata.version("paramiko") or ""
        except metadata.PackageNotFoundError:
            paramiko_version = ""

        version_check = check_paramiko_version(paramiko_version)
        if version_check is VersionCheck.INVALID:
            _LOG.critical("Cannot determine Paramiko version from package metadata")
            _show_startup_error(_(
                "Could not determine the installed Paramiko version. "
                "Check the python3-paramiko package."
            ))
            return 1
        if version_check is VersionCheck.TOO_OLD:
            _LOG.critical("Incompatible Paramiko version: requires %s or later",
                       MIN_PARAMIKO_VERSION)
            _show_startup_error(_(
                "The installed Paramiko version is too old. "
                "Update python3-paramiko to version {minimum} or later."
            ).format(minimum=MIN_PARAMIKO_VERSION))
            return 1

        from navskel.ui.about import install_about, read_os_release

        distribution = read_os_release()
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import GLib, Gtk

        from navskel.settings import UiSettings

        apply_native_message_locale()
        GLib.set_application_name(APP_NAME)
        install_glib_logging()
        log_startup_context(runtime)
        _LOG.info("Application start")
        if ui_settings is not None:
            _LOG.log(logging.WARNING if ui_settings._source == "fallback" else logging.DEBUG,
                     "Settings load source=%s", ui_settings._source)
        app = Gtk.Application(application_id=APPLICATION_ID)
        app._logging_runtime = runtime
        app._ui_settings = ui_settings or UiSettings()

        def on_activate(app):
            existing = app.get_active_window()
            if existing is not None:
                existing.present()
                return
            from gi.repository import Gdk

            icons = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
            if not icons.has_icon(APPLICATION_ID):
                icons.add_search_path(str(Path(__file__).parents[3] / "data" / "icons"))
            Gtk.Window.set_default_icon_name(APPLICATION_ID)
            _LOG.debug("Application activation started")
            layout = build_main_window(
                app, DEFAULT_POLICY, ui_settings=app._ui_settings)
            app._main_layout = layout

            def log_failed():
                if not runtime.handler and not getattr(layout, "_final_settings_started", False):
                    message = _("Logging stopped because the log file could not be written.")
                    layout.status_label.set_text(message)
                    dialog = getattr(app, "_preferences_dialog", None)
                    if dialog:
                        dialog.refresh_logging()
                return False

            runtime.on_failure = lambda: GLib.idle_add(log_failed)
            app._catalog_entries = ()
            app._catalog_query = ""
            app._restore_expanded_folders = tuple(
                app._ui_settings.expanded_folders)
            _install_catalog_dnd(app, layout)
            _apply_current_theme(app)
            _watch_system_scheme(app)
            layout.window.present()
            from navskel.ui.builders import restore_layout_geometry

            GLib.idle_add(restore_layout_geometry, layout)
            _install_catalog_search(app, layout)
            _load_catalog_async(app, layout)
            layout.btn_connect.connect(
                "clicked",
                lambda _b: _open_server_editor(app, layout,
                                               preset_folder_id=_context_folder(layout)))
            layout.btn_quick_connect.connect(
                "clicked",
                lambda _b: _open_quick_connect(app, layout,
                                               preset_folder_id=_context_folder(layout)))
            layout.btn_folder.connect(
                "clicked",
                lambda _b: _btn_new_folder(app, layout))
            layout.btn_settings.connect(
                "clicked", lambda _b: _open_preferences(app, layout))
            install_about(layout.window, layout.btn_help, distribution, paramiko_version)
            from navskel.ui.catalog_transfer import CatalogTransfer
            app._catalog_transfer = CatalogTransfer(
                layout,
                lambda name, work, done: _run_catalog_task(
                    app, layout, name, work, done, initialize=False),
                lambda: _load_catalog_async(app, layout))
            _install_catalog_menu(app, layout)
            from navskel.ui.tunnels import TunnelWindow
            app._tunnels = TunnelWindow(
                app, layout, _db_path(),
                lambda name, work, done: _run_catalog_task(app, layout, name, work, done))
            from navskel.ui.ssh_tab import install_catalog_activation
            install_catalog_activation(app, layout)
            from navskel.ui.terminal_panes import install_tab_shortcuts
            install_tab_shortcuts(
                layout.window, layout.notebook,
                lambda: getattr(app, "_ssh_tabs", {}).values())
            layout.window.connect(
                "close-request",
                lambda _w: _on_main_window_close(app, layout))
            _LOG.debug("Application activation finished")

        app.connect("activate", on_activate)
        application_argv = sys.argv[:1] if argv is None else runtime.argv
        result = app.run(application_argv)
        _LOG.info("Application exit: code=%s", result)
        return result
    except BaseException:
        mark_unclean_exit()
        raise
    finally:
        shutdown_logging(clean=True)
