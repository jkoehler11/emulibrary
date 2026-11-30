"""ctypes binding for the native EmuLibrary shared library.

This is intentionally small: one JSON-in/JSON-out call boundary.  Front-end
code does not need to know C++ layouts or C ABI details.
"""
from __future__ import annotations

import ctypes
import json
import os
import platform
from pathlib import Path
from typing import Any


class NativeError(RuntimeError):
    pass


def library_filename() -> str:
    if os.name == "nt":
        return "emulibrary.dll"
    if platform.system() == "Darwin":
        return "libemulibrary.dylib"
    return "libemulibrary.so"


def find_library(start: str | os.PathLike[str] | None = None) -> Path:
    override = os.environ.get("EMULIBRARY_NATIVE_LIB") or os.environ.get("EMULIBRARY_NATIVE_PATH")
    if override:
        return Path(override).expanduser().resolve()
    root = Path(start or __file__).resolve()
    names = [library_filename(), "emulibrary"]
    bases = [root.parent, root.parent / "native", Path.cwd(), Path("/usr/local/lib"), Path("/usr/lib")]
    try:
        bases.insert(0, Path(__file__).resolve().parents[2] / "build")
    except IndexError:
        pass
    for base in bases:
        for name in names:
            candidate = base / name
            if candidate.is_file():
                return candidate
    raise NativeError("native EmuLibrary library not found; set EMULIBRARY_NATIVE_LIB")


class NativeLibrary:
    def __init__(self, path: str | os.PathLike[str] | None = None,
                 config: dict[str, Any] | None = None):
        self.path = Path(path).expanduser().resolve() if path else find_library()
        self._lib = ctypes.CDLL(str(self.path))
        self._lib.emulibrary_abi_version.restype = ctypes.c_int
        self._lib.emulibrary_version.restype = ctypes.c_char_p
        self._lib.emulibrary_create.argtypes = [ctypes.c_char_p]
        self._lib.emulibrary_create.restype = ctypes.c_void_p
        self._lib.emulibrary_destroy.argtypes = [ctypes.c_void_p]
        self._lib.emulibrary_call.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        self._lib.emulibrary_call.restype = ctypes.c_void_p
        self._lib.emulibrary_free_string.argtypes = [ctypes.c_void_p]
        self._lib.emulibrary_last_error.restype = ctypes.c_char_p
        payload = dict(config or {})
        data_dir = os.environ.get("EMULIBRARY_DATA_DIR")
        if data_dir and "data_dir" not in payload:
            payload["data_dir"] = str(Path(data_dir).expanduser().resolve())
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._handle = self._lib.emulibrary_create(raw)
        if not self._handle:
            raise NativeError(self._lib.emulibrary_last_error().decode("utf-8", "replace"))
        self.version = self._lib.emulibrary_version().decode("utf-8", "replace")

    def call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        body = json.dumps(payload or {}, separators=(",", ":")).encode("utf-8")
        pointer = self._lib.emulibrary_call(self._handle, method.encode("utf-8"), body)
        if not pointer:
            raise NativeError(self._lib.emulibrary_last_error().decode("utf-8", "replace"))
        try:
            raw = ctypes.string_at(pointer).decode("utf-8")
        finally:
            self._lib.emulibrary_free_string(pointer)
        result = json.loads(raw)
        if not result.get("ok"):
            error = result.get("error") or {}
            raise NativeError(error.get("message") or f"{method} failed")
        return result.get("data")

    def close(self) -> None:
        if getattr(self, "_handle", None):
            self._lib.emulibrary_destroy(self._handle)
            self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
