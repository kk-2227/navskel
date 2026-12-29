from datetime import datetime

from navskel.i18n import _, ngettext
from navskel.sftp import SftpState
from navskel.sftp_listing import safe_display_name
from navskel.sftp_service import OrphanContext


class _SftpPanelOrphans:
    def _can_scan_orphans(self) -> bool:
        return (self._can_mutate() and self._orphan_dialog is None
                and self._orphan_pending is None
                and getattr(self._service, "orphan_cleanup_available", False))

    def _open_orphan_cleanup(self) -> None:
        if not self._can_scan_orphans():
            return
        service, state, generation, navigation = self._transfer_context()
        context = OrphanContext(service.session_id, generation, navigation, state.canonical_path)
        self._submit_orphan_cleanup(service, state, context)

    def _submit_orphan_cleanup(self, service, state, context, candidates=None) -> None:
        token = self._orphan_pending = object()
        self._orphan_message = None

        def completed(result, error):
            if self._orphan_pending is not token:
                return
            self._orphan_pending = None
            if (self._closed or self._state is not state or self._service is not service
                    or state.closed or service.generation_id != context.generation
                    or service.navigation_generation != context.navigation):
                self._update_operation_ui()
                return
            if candidates is None:
                if error is not None:
                    self._orphan_message = error.message
                elif not result.candidates:
                    message = (
                        _("No eligible temporary files found in the inspected records.")
                        if result.limited else _("No temporary files can be safely cleaned up in this folder."))
                    self._orphan_message = " ".join((message, *self._orphan_exclusions(result)))
                else:
                    self._select_orphans(service, state, context, result)
            else:
                if result is not None and result.removed and service.state is SftpState.CONNECTED:
                    self._navigate(lambda current: current.refresh())
                if result is not None:
                    self._orphan_message = _(
                        "Removed %(removed)d · Skipped %(skipped)d · "
                        "Failed %(failed)d · Unconfirmed %(uncertain)d"
                    ) % vars(result)
                    if result.skipped:
                        self._orphan_message += " " + _(
                            "Skipped files were missing, active or no longer matched the registry.")
                if error is not None:
                    self._orphan_message = " · ".join(filter(None, (self._orphan_message, error.message)))
            self._update_operation_ui()

        if not service.submit_orphan_cleanup(context, completed, candidates=candidates):
            self._orphan_pending = None
            self._orphan_message = _("Temporary file cleanup is unavailable for this folder.")
        self._update_operation_ui()

    @staticmethod
    def _orphan_exclusions(listing) -> list[str]:
        messages = []
        if listing.unverified:
            messages.append(_("Some registered files could not be safely verified."))
        if listing.active:
            messages.append(_("Some registered files are still in use."))
        return messages

    def _select_orphans(self, service, state, context, listing) -> None:
        from gi.repository import GLib, Gtk

        parent = self.widget.get_root()
        if not isinstance(parent, Gtk.Window):
            return
        dialog = Gtk.Dialog(
            title=_("Abandoned upload files"), transient_for=parent, modal=True,
            destroy_with_parent=True, default_width=520)
        dialog.set_name("sftp-orphan-cleanup")
        dialog.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
        remove_button = dialog.add_button(_("Delete selected files"), Gtk.ResponseType.ACCEPT)
        remove_button.add_css_class("destructive-action")
        remove_button.set_sensitive(False)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        area = dialog.get_content_area()
        area.set_spacing(8)
        area.set_margin_top(12)
        area.set_margin_bottom(12)
        area.set_margin_start(12)
        area.set_margin_end(12)
        text = [_("Select the temporary files to delete permanently from this folder.")]
        if listing.limited:
            text.append(_("Only part of the registry could be shown."))
        text.extend(self._orphan_exclusions(listing))
        area.append(Gtk.Label(label="\n".join(text), xalign=0, wrap=True))
        scrolled = Gtk.ScrolledWindow(min_content_height=160, max_content_height=400,
                                      propagate_natural_height=True)
        choices = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        scrolled.set_child(choices)
        area.append(scrolled)
        selection = set()
        count = Gtk.Label(xalign=0)
        area.append(count)

        def update_selection():
            size = len(selection)
            remove_button.set_sensitive(bool(size))
            count.set_text(ngettext(
                "%(count)d file selected", "%(count)d files selected", size) % {"count": size})

        def toggled(button, candidate):
            if button.get_active():
                selection.add(candidate)
            else:
                selection.discard(candidate)
            update_selection()

        for candidate in listing.candidates:
            row = Gtk.CheckButton()
            name = Gtk.Label(label=safe_display_name(candidate.name), xalign=0, wrap=True)
            size = GLib.format_size(candidate.size)
            modified = datetime.fromtimestamp(candidate.modified).strftime("%x %X")
            details = Gtk.Label(label=f"{size} · {modified}", xalign=0)
            details.add_css_class("dim-label")
            labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            labels.append(name)
            labels.append(details)
            row.set_child(labels)
            row.connect("toggled", toggled, candidate)
            choices.append(row)

        def response(source, response_id):
            if self._orphan_dialog is not source:
                return
            self._orphan_dialog = None
            source.destroy()
            if response_id == Gtk.ResponseType.ACCEPT and selection and self._can_scan_orphans():
                candidates = tuple(item for item in listing.candidates if item in selection)
                self._submit_orphan_cleanup(service, state, context, candidates)
            else:
                self._update_operation_ui()

        dialog.connect("response", response)
        self._orphan_dialog = dialog
        update_selection()
        dialog.present()

    def _dismiss_orphan_cleanup(self) -> None:
        dialog, self._orphan_dialog = self._orphan_dialog, None
        self._orphan_pending = self._orphan_message = None
        if dialog is not None:
            dialog.destroy()
