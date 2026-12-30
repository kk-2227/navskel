from navskel.sftp import SftpAuthAction


class SecretWaiter:
    def __init__(self, owner, kind, callback):
        self._owner = owner
        self._kind = kind
        self.callback = callback

    @property
    def dialog(self):
        return self._owner._dialogs.get(self._kind)

    def cancel(self) -> None:
        self._owner._withdraw(self._kind, self)


class TabSecrets:
    """Keeps the secrets of one tab in memory; main thread only."""

    def __init__(self, notebook):
        self._notebook = notebook
        self._values = {}
        self._waiters = {}
        self._dialogs = {}
        self._closed = False

    def request(self, request, rejected, callback) -> SecretWaiter | None:
        """Answer at once from memory, or ask one dialog on behalf of all waiters."""
        kind = request.kind
        if self._closed:
            callback(None)
            return None
        self.forget(kind, rejected)
        if kind in self._values:
            callback(self._values[kind])
            return None
        waiter = SecretWaiter(self, kind, callback)
        self._waiters.setdefault(kind, []).append(waiter)
        if kind not in self._dialogs:
            from navskel.ui.sftp_auth_dialog import show_sftp_auth_dialog

            def decided(action, secret):
                self._decided(kind, action, secret)

            try:
                self._dialogs[kind] = show_sftp_auth_dialog(
                    self._notebook.get_root(), request, decided, shared=True)
            except Exception:
                self._waiters.pop(kind, None)
                raise
        return waiter

    def _decided(self, kind, action, secret) -> None:
        self._dialogs.pop(kind, None)
        waiters = self._waiters.pop(kind, [])
        if action is not SftpAuthAction.SUBMIT:
            secret = None
        elif secret and not self._closed:
            self._values[kind] = secret
        for waiter in waiters:
            waiter.callback(secret)

    def _withdraw(self, kind, waiter) -> None:
        waiters = self._waiters.get(kind, [])
        if waiter not in waiters:
            return
        waiters.remove(waiter)
        if not waiters:
            dialog = self._dialogs.get(kind)
            if dialog is not None:
                dialog.cancel()
        waiter.callback(None)

    def forget(self, kind, secret) -> None:
        # Another pane may already have replaced the rejected value.
        if secret is not None and self._values.get(kind) == secret:
            del self._values[kind]

    def close(self) -> None:
        self._closed = True
        self._values.clear()
        for dialog in list(self._dialogs.values()):
            dialog.cancel()
