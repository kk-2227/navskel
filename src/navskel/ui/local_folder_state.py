import os
import stat
import threading


class LastLocalFolderState:
    def __init__(self) -> None:
        self._folder: str | None = None
        self._checked_folder: str | None = None
        self._checking = False
        self._worker = None
        self._lock = threading.Lock()

    def remember_file(self, path: str | os.PathLike[str]) -> None:
        self.remember_folder(os.path.dirname(os.path.abspath(os.fspath(path))))

    def remember_folder(self, path: str | os.PathLike[str]) -> None:
        folder = os.path.abspath(os.fspath(path))
        with self._lock:
            if self._folder == folder:
                return
            self._folder = folder
            self._checked_folder = None
            if self._checking:
                return
            self._checking = True
            self._worker = threading.Thread(target=self._check_folder, name="sftp-local-folder",
                                            daemon=True)
            self._worker.start()

    @property
    def has_active_worker(self) -> bool:
        with self._lock:
            return self._worker is not None and self._worker.is_alive()

    def _check_folder(self) -> None:
        while True:
            with self._lock:
                folder = self._folder
            valid = folder if self._accessible(folder) else None
            with self._lock:
                if self._folder == folder:
                    self._folder = self._checked_folder = valid
                    self._checking = False
                    return

    def initial_folder(self) -> str | None:
        with self._lock:
            return self._checked_folder

    def get(self) -> str | None:
        with self._lock:
            folder = self._folder
        if self._accessible(folder):
            return folder
        with self._lock:
            if self._folder == folder:
                self._folder = self._checked_folder = None
        return None

    @staticmethod
    def _accessible(folder: str | None) -> bool:
        if folder is None:
            return False
        try:
            return stat.S_ISDIR(os.stat(folder).st_mode) and os.access(
                folder, os.R_OK | os.X_OK)
        except OSError:
            return False
