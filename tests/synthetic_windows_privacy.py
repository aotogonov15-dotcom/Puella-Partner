"""Native SID/ACLを使わない、exact test root専用のprivacy substitute。"""

import ctypes
from contextlib import contextmanager
from ctypes import wintypes
import os
from pathlib import Path
from threading import Lock

from app.services.conversation_store import _reject_reparse_components
from app.services.emergency_files import _native_path


SYNTHETIC_SID = "S-1-5-21-100-200-300-1001"


def privacy_for_root(root):
    root = Path(os.path.abspath(root))
    identities, lock = {}, Lock()

    class SyntheticWindowsPrivacy:
        def __init__(self, *, strict_release=False):
            # Deliberately no inheritance/super/original WindowsPrivacy call.
            self.sid = SYNTHETIC_SID
            self.k = ctypes.WinDLL("kernel32", use_last_error=True)
            self.k.CloseHandle.argtypes = [wintypes.HANDLE]

        def _path(self, path):
            text = str(path)
            if text.startswith("\\\\?\\"):
                text = text[4:]
            path = Path(os.path.abspath(text))
            if not path.is_relative_to(root) or any(":" in part for part in path.parts[1:]):
                raise OSError("outside synthetic privacy root")
            _reject_reparse_components(Path(_native_path(path)))
            return path

        def check(self, path, *, directory=False):
            path = self._path(path)
            native = Path(_native_path(path))
            info = native.stat(follow_symlinks=False)
            if info.st_nlink != 1 or directory != native.is_dir():
                raise OSError("ambiguous synthetic object")
            identity = info.st_dev, info.st_ino
            with lock:
                previous = identities.setdefault(path, identity)
                if identity != previous:
                    raise OSError("synthetic object identity changed")

        def directory(self, path):
            path = self._path(path)
            Path(_native_path(path)).mkdir(exist_ok=True)
            self.check(path, directory=True)

        @contextmanager
        def fresh_directory(self, path):
            # Model exclusive creation/identity only, never claim Windows DACL
            # equivalence or native ancestor locks from this substitute.
            path = self._path(path)
            Path(_native_path(path)).mkdir()  # Existing/concurrent object refuses.
            self.check(path, directory=True)
            try:
                yield path
            finally:
                self.check(path, directory=True)

    return SyntheticWindowsPrivacy
