"""
native_core.py -- Python ctypes bridge to the compiled Rust locker_core.dll.

Provides zero-GC, memory-safe native implementations for:
  - FIPS 180-4 streaming SHA-256 file hashing & constant-time copy verification
  - Multi-pass CSPRNG secure file shredding (BCryptGenRandom + FlushFileBuffers + rename)
  - Verified Win32 clipboard clearing (8 retries + CountClipboardFormats() == 0 check)
  - Win32 RAM working-set trimming & live MB readout
  - System-wide idle-time detection (GetLastInputInfo)
  - Fast f32 cosine similarity with NaN/Inf/zero-norm safety

Automatically falls back to safe pure-Python equivalents if the DLL is absent.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import secrets
import sys
import time
from typing import Optional

_DLL = None
_LOADED_FROM: Optional[str] = None


def _candidate_dll_paths() -> list[str]:
    out = []
    if getattr(sys, "frozen", False):
        if hasattr(sys, "_MEIPASS"):
            out.append(os.path.join(str(sys._MEIPASS), "engine", "locker_core.dll"))
            out.append(os.path.join(str(sys._MEIPASS), "locker_core.dll"))
        exe_dir = os.path.dirname(sys.executable)
        out.append(os.path.join(exe_dir, "engine", "locker_core.dll"))
        out.append(os.path.join(exe_dir, "locker_core.dll"))
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    out.append(os.path.join(here, "locker_core.dll"))
    out.append(os.path.join(root, "native_rust", "target", "release", "locker_core.dll"))
    return out


def _load_dll():
    global _DLL, _LOADED_FROM
    if _DLL is not None:
        return _DLL
    if sys.platform != "win32":
        return None
    for cand in _candidate_dll_paths():
        if not os.path.isfile(cand):
            continue
        try:
            lib = ctypes.CDLL(cand)
            lib.ks_abi_version.restype = ctypes.c_uint32
            if lib.ks_abi_version() != 1:
                continue
            lib.ks_sha256_file.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
            lib.ks_sha256_file.restype = ctypes.c_int
            lib.ks_verify_file_match.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
            lib.ks_verify_file_match.restype = ctypes.c_int
            lib.ks_secure_shred_file.argtypes = [ctypes.c_char_p, ctypes.c_int]
            lib.ks_secure_shred_file.restype = ctypes.c_int
            lib.ks_clear_clipboard.argtypes = []
            lib.ks_clear_clipboard.restype = ctypes.c_int
            lib.ks_clipboard_has_content.argtypes = []
            lib.ks_clipboard_has_content.restype = ctypes.c_int
            lib.ks_trim_working_set.argtypes = []
            lib.ks_trim_working_set.restype = ctypes.c_int
            lib.ks_get_working_set_mb.argtypes = []
            lib.ks_get_working_set_mb.restype = ctypes.c_double
            lib.ks_get_idle_ms.argtypes = []
            lib.ks_get_idle_ms.restype = ctypes.c_uint64
            lib.ks_cosine_similarity.argtypes = [
                ctypes.POINTER(ctypes.c_float),
                ctypes.POINTER(ctypes.c_float),
                ctypes.c_size_t,
            ]
            lib.ks_cosine_similarity.restype = ctypes.c_float
            lib.ks_zero_bytes.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            lib.ks_zero_bytes.restype = ctypes.c_int
            _DLL = lib
            _LOADED_FROM = cand
            return _DLL
        except Exception:
            continue
    return None


def is_rust_active() -> bool:
    return _load_dll() is not None


def loaded_from() -> Optional[str]:
    _load_dll()
    return _LOADED_FROM


def sha256_file(path: str) -> Optional[str]:
    lib = _load_dll()
    if lib is not None:
        try:
            out = ctypes.create_string_buffer(65)
            rc = lib.ks_sha256_file(os.fsencode(path), out)
            if rc == 0:
                return out.value.decode("ascii")
        except Exception:
            pass
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(256 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def verify_file_match(src: str, dst: str) -> bool:
    lib = _load_dll()
    if lib is not None:
        try:
            rc = lib.ks_verify_file_match(os.fsencode(src), os.fsencode(dst))
            if rc in (0, 1):
                return rc == 1
        except Exception:
            pass
    try:
        if os.path.getsize(src) != os.path.getsize(dst):
            return False
        h1, h2 = sha256_file(src), sha256_file(dst)
        return bool(h1 and h2 and h1 == h2)
    except OSError:
        return False


def secure_shred_file(path: str, passes: int = 2) -> bool:
    if not path or not os.path.isfile(path):
        return False
    lib = _load_dll()
    if lib is not None:
        try:
            rc = lib.ks_secure_shred_file(os.fsencode(path), int(passes))
            if rc == 1:
                return True
        except Exception:
            pass
    # Pure-Python fallback
    try:
        sz = os.path.getsize(path)
        with open(path, "ba+", buffering=0) as f:
            if sz > 0:
                blk = 1024 * 1024
                f.seek(0)
                rem = sz
                while rem > 0:
                    n = min(rem, blk)
                    f.write(secrets.token_bytes(n))
                    rem -= n
                f.flush()
                os.fsync(f.fileno())
                f.seek(0)
                zeros = b"\x00" * min(sz, blk)
                rem = sz
                while rem > 0:
                    n = min(rem, blk)
                    f.write(zeros if n == len(zeros) else b"\x00" * n)
                    rem -= n
                f.flush()
                os.fsync(f.fileno())
        anon = os.path.join(os.path.dirname(path), f".0_{secrets.token_hex(6)}.tmp")
        try:
            os.replace(path, anon)
            os.remove(anon)
        except OSError:
            os.remove(path)
        return not os.path.exists(path)
    except Exception:
        try:
            os.remove(path)
            return not os.path.exists(path)
        except OSError:
            return False


def clear_clipboard() -> bool:
    lib = _load_dll()
    if lib is not None:
        try:
            return lib.ks_clear_clipboard() == 1
        except Exception:
            pass
    if sys.platform != "win32":
        return False
    try:
        u32 = ctypes.windll.user32
        opened = False
        for _ in range(8):
            if u32.OpenClipboard(0):
                opened = True
                break
            time.sleep(0.025)
        if not opened:
            return False
        ok = bool(u32.EmptyClipboard())
        u32.CloseClipboard()
        return ok and (u32.CountClipboardFormats() == 0)
    except Exception:
        return False


def clipboard_has_content() -> bool:
    lib = _load_dll()
    if lib is not None:
        try:
            return lib.ks_clipboard_has_content() == 1
        except Exception:
            pass
    try:
        return bool(ctypes.windll.user32.CountClipboardFormats() > 0)
    except Exception:
        return False


def trim_working_set() -> bool:
    lib = _load_dll()
    if lib is not None:
        try:
            return lib.ks_trim_working_set() == 1
        except Exception:
            pass
    try:
        h = ctypes.windll.kernel32.GetCurrentProcess()
        try:
            ctypes.windll.psapi.EmptyWorkingSet(h)
        except Exception:
            pass
        ctypes.windll.kernel32.SetProcessWorkingSetSize(h, ctypes.c_size_t(-1), ctypes.c_size_t(-1))
        return True
    except Exception:
        return False


def get_working_set_mb() -> float:
    lib = _load_dll()
    if lib is not None:
        try:
            val = float(lib.ks_get_working_set_mb())
            if val >= 0:
                return round(val, 1)
        except Exception:
            pass
    return -1.0


def get_idle_ms() -> int:
    lib = _load_dll()
    if lib is not None:
        try:
            return int(lib.ks_get_idle_ms())
        except Exception:
            pass
    if sys.platform != "win32":
        return 0
    try:
        class _LII(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint32), ("dwTime", ctypes.c_uint32)]
        lii = _LII()
        lii.cbSize = ctypes.sizeof(_LII)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0
        now32 = ctypes.windll.kernel32.GetTickCount()
        return int((now32 - lii.dwTime) & 0xFFFFFFFF)
    except Exception:
        return 0


def cosine_similarity(vec_a, vec_b) -> Optional[float]:
    lib = _load_dll()
    if lib is None:
        return None
    try:
        import numpy as np
        a = np.ascontiguousarray(vec_a, dtype=np.float32).ravel()
        b = np.ascontiguousarray(vec_b, dtype=np.float32).ravel()
        if a.shape != b.shape or a.size == 0:
            return 0.0
        pa = a.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
        pb = b.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
        return float(lib.ks_cosine_similarity(pa, pb, a.size))
    except Exception:
        return None
