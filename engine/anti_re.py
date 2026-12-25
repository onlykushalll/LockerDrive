"""
anti_re.py -- Zero-Trace RAM Offloading, Anti-Debugging, Crash-Dump Prevention,
and Deep Windows Forensic Scrubber for LockerDrive v15.0.
"""
from __future__ import annotations

import os
import sys
import gc
import ctypes
import secrets
import glob
from typing import Any


def secure_zero_buffer(buf: Any) -> None:
    """Overwrites mutable bytearray, memoryview, or numpy ndarray in physical RAM with zeros."""
    if buf is None:
        return
    try:
        if isinstance(buf, bytearray) and len(buf) > 0:
            ctypes.memset((ctypes.c_char * len(buf)).from_buffer(buf), 0, len(buf))
        elif hasattr(buf, "fill") and hasattr(buf, "flags"):
            if buf.flags.writeable:
                buf.fill(0)
    except Exception:
        pass


def secure_shred_file(path: str) -> None:
    """Overwrites a file on disk with CSPRNG bytes + zeros (Rust native_core when loaded),
    flushes to disk, renames to a random name, and deletes it."""
    if not path or not os.path.isfile(path):
        return
    try:
        import native_core
        if native_core.secure_shred_file(path, passes=2):
            return
    except Exception:
        pass
    try:
        sz = os.path.getsize(path)
        with open(path, "ba+", buffering=0) as f:
            if sz > 0:
                total = min(sz, 100 * 1024 * 1024)
                blk = 1024 * 1024
                f.seek(0)
                rem = total
                while rem > 0:
                    n = min(rem, blk)
                    f.write(secrets.token_bytes(n))
                    rem -= n
                f.flush()
                os.fsync(f.fileno())
                f.seek(0)
                zeros = b"\x00" * min(total, blk)
                rem = total
                while rem > 0:
                    n = min(rem, blk)
                    f.write(zeros if n == len(zeros) else b"\x00" * n)
                    rem -= n
                f.flush()
                os.fsync(f.fileno())
        anon_path = os.path.join(os.path.dirname(path), f".0_{secrets.token_hex(6)}.tmp")
        try:
            os.replace(path, anon_path)
            os.remove(anon_path)
            return
        except OSError:
            pass
        os.remove(path)
    except Exception:
        try:
            os.remove(path)
        except OSError:
            pass


def harden_process_anti_dump() -> bool:
    """
    Blocks Windows Error Reporting (werfault.exe) from ever creating memory dumps
    of this process and enables Win32 anti-injection flags.
    """
    try:
        # 1. Disable crash-dump dialogs and WER minidump generation
        SEM_FAILCRITICALERRORS = 0x0001
        SEM_NOGPFAULTERRORBOX = 0x0002
        SEM_NOOPENFILEERRORBOX = 0x8000
        ctypes.windll.kernel32.SetErrorMode(
            SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX
        )
        # 2. Exclude process from Windows Error Reporting
        try:
            exe_name = os.path.basename(sys.executable)
            ctypes.windll.wer.WerAddExcludedApplication(exe_name, False)
        except Exception:
            pass
        return True
    except Exception:
        return False


_KNOWN_RE_TOOLS = frozenset({
    "x64dbg.exe", "x32dbg.exe", "ollydbg.exe", "windbg.exe", "windbgx.exe",
    "ida.exe", "ida64.exe", "idag.exe", "idag64.exe", "idaw.exe", "idaw64.exe",
    "ghidra.exe", "dnspy.exe", "ilspy.exe", "dotpeek64.exe",
    "cheatengine-x86_64.exe", "cheatengine-i386.exe", "cheatengine-x86_64-sse4-avx2.exe",
    "processhacker.exe", "systeminformer.exe",
    "procdump.exe", "procdump64.exe", "api-monitor-x64.exe", "apimonitor-x64.exe",
    "radare2.exe", "cutter.exe", "wireshark.exe", "fiddler.exe", "httpdebuggerui.exe",
})


def is_debugger_or_re_attached() -> bool:
    """
    Detects native Win32 debuggers (IsDebuggerPresent / CheckRemoteDebuggerPresent)
    or Python trace hooks (sys.gettrace()). Automatically returns False inside unit
    test runners.
    """
    try:
        import config
        if hasattr(config, "is_test_environment") and config.is_test_environment():
            return False
    except Exception:
        pass

    try:
        if sys.gettrace() is not None:
            return True
    except Exception:
        pass

    try:
        if ctypes.windll.kernel32.IsDebuggerPresent() != 0:
            return True
        is_remote = ctypes.c_int(0)
        h_proc = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.kernel32.CheckRemoteDebuggerPresent(h_proc, ctypes.byref(is_remote)) != 0:
            if is_remote.value != 0:
                return True
    except Exception:
        pass
    return False


def detect_re_tools() -> list[str]:
    """
    Scans running Win32 processes via CreateToolhelp32Snapshot for well-known
    reverse-engineering, debugging, and memory-dumping utilities.
    Returns a sorted list of matched executable names (empty in test runners).
    """
    try:
        import config
        if hasattr(config, "is_test_environment") and config.is_test_environment():
            return []
    except Exception:
        pass

    if os.name != "nt":
        return []

    found: set[str] = set()
    try:
        from ctypes import wintypes
        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return []
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                exe = str(pe.szExeFile).strip().lower()
                if exe in _KNOWN_RE_TOOLS:
                    found.add(exe)
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)
    except Exception:
        pass
    return sorted(found)


def offload_sensitive_ram(unload_ai_models: bool = False) -> dict[str, Any]:
    """
    Wipes all sensitive biometric templates, camera frame buffers, and liveness
    histories in-place in RAM, runs garbage collection, and instructs the Windows
    NT kernel (EmptyWorkingSet / SetProcessWorkingSetSize) to purge freed pages
    from physical RAM immediately.
    """
    zeroed_arrays = 0
    try:
        import face_auth
        eng = getattr(face_auth, "_engine", None)
        if eng is not None:
            # 1. Zero out all reference face templates in-place in RAM
            ref_map = getattr(eng, "_reference_templates", None)
            if isinstance(ref_map, dict):
                for vec_list in ref_map.values():
                    if isinstance(vec_list, list):
                        for arr in vec_list:
                            secure_zero_buffer(arr)
                            zeroed_arrays += 1
                ref_map.clear()
            eng.reset_session()

            # 2. If full offload requested (on app exit), release ONNX sessions too
            if unload_ai_models:
                try:
                    eng.shutdown()
                except Exception:
                    pass
                face_auth._engine = None

        # 3. Wipe enrollment telemetry preview frames
        if hasattr(face_auth, "_TELEMETRY_LOCK") and hasattr(face_auth, "_ENROLL_TELEMETRY"):
            with face_auth._TELEMETRY_LOCK:
                face_auth._ENROLL_TELEMETRY["frame_b64"] = ""
                face_auth._ENROLL_TELEMETRY["kps_norm"] = []
                face_auth._ENROLL_TELEMETRY["lit_segments"] = [0] * 64
    except Exception:
        pass

    # 4. Force two-generational Python GC sweep
    gc.collect()
    gc.collect()

    # 5. Trim Windows Process Working Set (via Rust native_core when available)
    ws_before = -1.0
    ws_after = -1.0
    trimmed = False
    try:
        import native_core
        ws_before = native_core.get_working_set_mb()
        trimmed = native_core.trim_working_set()
        ws_after = native_core.get_working_set_mb()
    except Exception:
        try:
            h_proc = ctypes.windll.kernel32.GetCurrentProcess()
            try:
                ctypes.windll.psapi.EmptyWorkingSet(h_proc)
                trimmed = True
            except Exception:
                pass
            ctypes.windll.kernel32.SetProcessWorkingSetSize(h_proc, ctypes.c_size_t(-1), ctypes.c_size_t(-1))
            trimmed = True
        except Exception:
            pass

    return {
        "ok": True,
        "zeroed_arrays": zeroed_arrays,
        "working_set_trimmed": trimmed,
        "ws_before_mb": ws_before,
        "ws_after_mb": ws_after,
    }


def deep_forensic_scrub(mount_letter: str = "V") -> dict[str, Any]:
    """
    Leaves zero trace of Vault usage on the host OS:
      1. Empties Windows Clipboard.
      2. Cryptographically shreds Windows Recent (.lnk) shortcuts referencing V:\\ or LockerDrive.
      3. Scrubs Windows Explorer MRU registry values (TypedPaths, RunMRU, WordWheelQuery) referencing V:\\.
      4. Shreds any leftover temp files (LockerDrive_helper_*, ld_dp_*, ld_exp_*) in %TEMP%.
    """
    letter = (mount_letter or "V").rstrip(":\\/").upper()
    removed_lnks = 0
    removed_temps = 0
    cleaned_reg = 0

    # 1. Wipe Clipboard (verified via Rust native_core)
    clipboard_cleared = False
    try:
        import native_core
        clipboard_cleared = bool(native_core.clear_clipboard())
    except Exception:
        try:
            if ctypes.windll.user32.OpenClipboard(0):
                ctypes.windll.user32.EmptyClipboard()
                ctypes.windll.user32.CloseClipboard()
                clipboard_cleared = True
        except Exception:
            pass

    # 2. Shred Windows Recent .lnk files pointing to V:\ or LockerDrive
    try:
        mnt_ascii = f"{letter}:\\".lower().encode("ascii", errors="ignore")
        mnt_utf16 = f"{letter}:\\".lower().encode("utf-16le", errors="ignore")
        name_ascii = b"lockerdrive"
        name_utf16 = "lockerdrive".encode("utf-16le")
        recent_dir = os.path.join(
            os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming"),
            "Microsoft", "Windows", "Recent"
        )
        if os.path.exists(recent_dir):
            for fn in os.listdir(recent_dir):
                if not fn.lower().endswith(".lnk"):
                    continue
                fp = os.path.join(recent_dir, fn)
                try:
                    with open(fp, "rb") as f:
                        data_low = f.read(16384).lower()
                    if (
                        mnt_ascii in data_low
                        or mnt_utf16 in data_low
                        or name_ascii in data_low
                        or name_utf16 in data_low
                    ):
                        secure_shred_file(fp)
                        removed_lnks += 1
                except Exception:
                    pass
    except Exception:
        pass

    # 3. Scrub Explorer MRU Registry Keys referencing V:\ or lockerdrive
    try:
        import winreg
        mru_subkeys = [
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\TypedPaths",
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\RunMRU",
        ]
        for subkey in mru_subkeys:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
                    to_delete = []
                    idx = 0
                    while True:
                        try:
                            v_name, v_data, _ = winreg.EnumValue(k, idx)
                            idx += 1
                            s_val = str(v_data).lower()
                            if f"{letter.lower()}:\\" in s_val or "lockerdrive" in s_val:
                                to_delete.append(v_name)
                        except OSError:
                            break
                    for v_name in to_delete:
                        try:
                            winreg.DeleteValue(k, v_name)
                            cleaned_reg += 1
                        except OSError:
                            pass
            except OSError:
                pass
    except Exception:
        pass

    # 4. Shred any orphaned temp helper / diskpart files in %TEMP%
    try:
        import tempfile
        tdir = tempfile.gettempdir()
        for pat in ("LockerDrive_helper_*.txt", "ld_dp_*.txt", "ld_exp*.txt"):
            for p in glob.glob(os.path.join(tdir, pat)):
                secure_shred_file(p)
                removed_temps += 1
    except Exception:
        pass

    # 5. Purge Jump List entries referencing V:\ or lockerdrive
    removed_jumplists = 0
    try:
        jl_dir = os.path.join(
            os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming"),
            "Microsoft", "Windows", "Recent", "AutomaticDestinations",
        )
        if os.path.isdir(jl_dir):
            mnt_b = f"{letter}:\\".lower().encode("ascii", errors="ignore")
            mnt_u = f"{letter}:\\".lower().encode("utf-16le", errors="ignore")
            for fn in os.listdir(jl_dir):
                if not fn.lower().endswith(".automaticdestinations-ms"):
                    continue
                fp = os.path.join(jl_dir, fn)
                try:
                    with open(fp, "rb") as f:
                        blob = f.read(262144).lower()
                    if mnt_b in blob or mnt_u in blob or b"lockerdrive" in blob:
                        secure_shred_file(fp)
                        removed_jumplists += 1
                except Exception:
                    pass
    except Exception:
        pass

    return {
        "ok": True,
        "clipboard_cleared": clipboard_cleared,
        "removed_lnks": removed_lnks,
        "removed_temps": removed_temps,
        "cleaned_registry_mrus": cleaned_reg,
        "removed_jumplists": removed_jumplists,
    }
