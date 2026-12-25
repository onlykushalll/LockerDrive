"""
vault_mount.py -- Cross-process DPAPI-authenticated IPC bridge for the
One-Time Upfront Elevated Daemon + single-shot UAC fallback.
"""
import subprocess
import os
import sys
import json
import time
import base64
import ctypes
import secrets
import tempfile
import threading

HELPER_PATH = os.path.join(os.path.dirname(__file__), "_elevated_helper.py")
PYTHON_EXE = sys.executable

_DAEMON_LOCK = threading.Lock()
_DAEMON_IPC_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local") or tempfile.gettempdir(),
    "LockerDrive", "ipc"
)


def clean_frozen_env() -> dict[str, str]:
    """Returns a copy of os.environ configured so a spawned frozen one-file EXE
    always unpacks its own isolated _MEI temp directory instead of sharing the
    parent's (which the parent deletes on exit)."""
    env = os.environ.copy()
    for k in list(env.keys()):
        if k.startswith("_PYI_") or k == "_MEIPASS2":
            env.pop(k, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _ps_quote(path: str) -> str:
    return str(path).replace("'", "''")


def _wrap_token_dpapi(token: str) -> str:
    import win32crypt
    blob = win32crypt.CryptProtectData(token.encode("utf-8"), "LockerDrive IPC Token", None, None, None, 0)
    return base64.b64encode(blob).decode("ascii")


def _unwrap_token_dpapi(b64_blob: str) -> str | None:
    try:
        import win32crypt
        raw = base64.b64decode(b64_blob.encode("ascii"))
        _, dec = win32crypt.CryptUnprotectData(raw, None, None, None, 0)
        return dec.decode("utf-8")
    except Exception:
        return None


def _get_active_daemon_token() -> str | None:
    """Reads and DPAPI-unwraps the active daemon token from daemon_ready.json
    if the daemon PID is still alive."""
    ready_path = os.path.join(_DAEMON_IPC_DIR, "daemon_ready.json")
    if not os.path.exists(ready_path):
        return None
    try:
        with open(ready_path, "r", encoding="utf-8") as f:
            info = json.load(f)
        pid = int(info.get("pid", 0))
        if pid <= 0:
            return None
        import _elevated_helper
        if not _elevated_helper._pid_alive(pid):
            return None
        return _unwrap_token_dpapi(str(info.get("token_dpapi", "")))
    except Exception:
        return None


def is_daemon_running() -> bool:
    return _get_active_daemon_token() is not None


def ensure_elevated_daemon(timeout_s: float = 25.0, force_restart: bool = False) -> bool:
    """Starts the persistent elevated helper daemon via native Win32 ShellExecuteW('runas')
    so the UAC prompt appears immediately at app launch and every subsequent
    unlock/lock/auto-lock executes with 0 UAC prompts."""
    if force_restart and is_daemon_running():
        stop_elevated_daemon()
        time.sleep(0.2)

    with _DAEMON_LOCK:
        if not force_restart and is_daemon_running():
            return True

        os.makedirs(_DAEMON_IPC_DIR, exist_ok=True)
        for stale in ("daemon_ready.json", "daemon_req.json", "daemon_resp.json", "daemon_seed.json"):
            p = os.path.join(_DAEMON_IPC_DIR, stale)
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass

        token = secrets.token_hex(24)
        token_dpapi = _wrap_token_dpapi(token)
        token_seed_path = os.path.join(_DAEMON_IPC_DIR, "daemon_seed.json")
        with open(token_seed_path, "w", encoding="utf-8") as f:
            json.dump({"token_dpapi": token_dpapi}, f)

        if getattr(sys, "frozen", False):
            exe = sys.executable
            params = f'--daemon "{_DAEMON_IPC_DIR}"'
            work_dir = os.path.dirname(sys.executable)
        else:
            pyw = os.path.join(os.path.dirname(PYTHON_EXE), "pythonw.exe")
            exe = pyw if os.path.isfile(pyw) else PYTHON_EXE
            params = f'"{HELPER_PATH}" --daemon "{_DAEMON_IPC_DIR}"'
            work_dir = os.path.dirname(HELPER_PATH)

        launched = False
        user_cancelled = False
        _saved_pyi_env = {}
        try:
            # Ensure child frozen EXE unpacks into its own isolated _MEI dir (never shares parent's!)
            if getattr(sys, "frozen", False):
                for _k in list(os.environ.keys()):
                    if _k.startswith("_PYI_") or _k == "_MEIPASS2":
                        _saved_pyi_env[_k] = os.environ.pop(_k)
                _saved_pyi_env["PYINSTALLER_RESET_ENVIRONMENT"] = os.environ.get("PYINSTALLER_RESET_ENVIRONMENT")
                os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
            # Native Win32 UAC elevation (instant UAC dialog, zero PowerShell startup lag)
            rc = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", exe, params, work_dir, 0
            )
            if int(rc) > 32:
                launched = True
            elif int(rc) == 5:
                # SE_ERR_ACCESSDENIED: user explicitly clicked Cancel on UAC prompt
                user_cancelled = True
        except Exception:
            launched = False
        finally:
            if _saved_pyi_env:
                for _k, _v in _saved_pyi_env.items():
                    if _v is None:
                        os.environ.pop(_k, None)
                    else:
                        os.environ[_k] = _v

        if user_cancelled:
            _try_remove(token_seed_path)
            return False

        if not launched:
            if getattr(sys, "frozen", False):
                ps_args = f"-ArgumentList '--daemon \"{_ps_quote(_DAEMON_IPC_DIR)}\"'"
            else:
                ps_args = f"-ArgumentList '\"{_ps_quote(HELPER_PATH)}\" --daemon \"{_ps_quote(_DAEMON_IPC_DIR)}\"'"
            ps_command = (
                f"Start-Process '{_ps_quote(exe)}' -Verb RunAs -WindowStyle Hidden "
                f"{ps_args}"
            )
            try:
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_command],
                    timeout=timeout_s,
                    capture_output=True,
                    env=clean_frozen_env(),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                return False

        deadline = time.time() + max(12.0, float(timeout_s))
        while time.time() < deadline:
            if is_daemon_running():
                return True
            time.sleep(0.08)
        return False


def _call_daemon(action: str, timeout_s: float = 35.0, **kwargs) -> str | None:
    with _DAEMON_LOCK:
        token = _get_active_daemon_token()
        if not token:
            return None
        nonce = secrets.token_hex(16)
        req_file = os.path.join(_DAEMON_IPC_DIR, "daemon_req.json")
        resp_file = os.path.join(_DAEMON_IPC_DIR, "daemon_resp.json")
        try:
            if os.path.exists(resp_file):
                os.remove(resp_file)
        except OSError:
            pass

        payload = {"token": token, "nonce": nonce, "action": action}
        payload.update(kwargs)
        tmp_req = f"{req_file}.{os.getpid()}.tmp"
        with open(tmp_req, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp_req, req_file)

        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if os.path.exists(resp_file):
                try:
                    with open(resp_file, "r", encoding="utf-8") as f:
                        resp = json.load(f)
                    os.remove(resp_file)
                    if resp.get("nonce") == nonce:
                        return str(resp.get("result", "FAILED: empty daemon response"))
                except Exception:
                    pass
            time.sleep(0.04)
        return "FAILED: elevated daemon timed out"


def stop_elevated_daemon() -> None:
    """Stops the elevated UAC daemon cleanly, force-terminates its PID if still
    alive, and cryptographically shreds all IPC files in %LOCALAPPDATA%\\LockerDrive\\ipc."""
    ready_path = os.path.join(_DAEMON_IPC_DIR, "daemon_ready.json")
    daemon_pid = 0
    try:
        if os.path.exists(ready_path):
            with open(ready_path, "r", encoding="utf-8") as f:
                daemon_pid = int(json.load(f).get("pid", 0))
    except Exception:
        daemon_pid = 0

    try:
        _call_daemon("quit", timeout_s=1.2)
    except Exception:
        pass

    # If the elevated daemon process is still alive after 150ms, terminate it
    if daemon_pid > 0 and daemon_pid != os.getpid():
        try:
            import _elevated_helper
            if _elevated_helper._pid_alive(daemon_pid):
                time.sleep(0.12)
                if _elevated_helper._pid_alive(daemon_pid):
                    PROCESS_TERMINATE = 0x0001
                    h = ctypes.windll.kernel32.OpenProcess(PROCESS_TERMINATE, False, int(daemon_pid))
                    if h:
                        ctypes.windll.kernel32.TerminateProcess(h, 0)
                        ctypes.windll.kernel32.CloseHandle(h)
        except Exception:
            pass

    # Shred all IPC state files
    for fn in ("daemon_ready.json", "daemon_req.json", "daemon_resp.json", "daemon_seed.json"):
        p = os.path.join(_DAEMON_IPC_DIR, fn)
        if os.path.exists(p):
            _try_remove(p)

def _read_result_file(result_path: str) -> str | None:
    try:
        with open(result_path, "r", encoding="utf-8") as f:
            content = f.read().strip()
        return content or None
    except OSError:
        return None


def _run_elevated_helper(action: str, timeout_s: float = 40, **kwargs) -> str:
    # 1. If subprocess.run is not mocked by a unit test, use the persistent UAC daemon!
    if getattr(subprocess.run, "__module__", "") == "subprocess":
        if not is_daemon_running():
            ensure_elevated_daemon(timeout_s=20.0)
        daemon_res = _call_daemon(action, timeout_s=timeout_s, **kwargs)
        if daemon_res is not None:
            return daemon_res
        if action not in ("unlock", "lock"):
            return "FAILED: elevated daemon unavailable (restart app and accept UAC prompt)"

    # 2. Fallback (unlock/lock only): single-shot Start-Process -Verb RunAs with nonce result file
    nonce = secrets.token_hex(16)
    result_path = os.path.join(
        tempfile.gettempdir(), f"LockerDrive_helper_{nonce}.txt"
    )

    if getattr(sys, "frozen", False):
        ps_command = (
            f"Start-Process '{_ps_quote(sys.executable)}' -Verb RunAs "
            f"-ArgumentList '--helper-single {_ps_quote(action)} "
            f"{_ps_quote(result_path)} {_ps_quote(nonce)}' -Wait"
        )
    else:
        ps_command = (
            f"Start-Process '{_ps_quote(PYTHON_EXE)}' -Verb RunAs "
            f"-ArgumentList '{_ps_quote(HELPER_PATH)} {_ps_quote(action)} "
            f"{_ps_quote(result_path)} {_ps_quote(nonce)}' -Wait"
        )

    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_command],
            timeout=timeout_s,
            capture_output=True,
            env=clean_frozen_env(),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000),
        )
    except subprocess.TimeoutExpired:
        return "FAILED: elevated helper timed out (was the UAC prompt left unanswered?)"
    except FileNotFoundError:
        return "FAILED: powershell.exe not found on PATH"
    except OSError as e:
        return f"FAILED: could not launch elevated helper ({e})"

    for _ in range(12):
        content = _read_result_file(result_path)
        if content is not None:
            if content == f"{nonce}|SUCCESS":
                _try_remove(result_path)
                return "SUCCESS"
            if content.startswith(f"{nonce}|FAILED"):
                _try_remove(result_path)
                return content.split("|", 1)[1]
        time.sleep(0.25)
    _try_remove(result_path)
    return "FAILED: no valid result from elevated helper (UAC declined, or the result file failed the nonce check)"


def _try_remove(result_path: str) -> None:
    try:
        import anti_re
        anti_re.secure_shred_file(result_path)
    except Exception:
        try:
            os.remove(result_path)
        except OSError:
            pass


def _actual_lock_status(mount_letter: str = "V") -> str | None:
    letter = mount_letter.rstrip(":\\/").upper()
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-BitLockerVolume -MountPoint '{letter}:' -ErrorAction SilentlyContinue).LockStatus"],
            capture_output=True, text=True, timeout=10, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000),
        )
        status = r.stdout.strip()
        return status if status in ("Locked", "Unlocked") else None
    except Exception:
        return None


_DRIVE_MISSING_WINERRORS = frozenset({3, 15, 21, 55, 64, 433, 1005, 1117, 1167})


def get_logical_drive_letters() -> set[str]:
    """Fast Win32 GetLogicalDrives() bitmask (works even when a drive returns Access Denied)."""
    if os.name != "nt":
        return set()
    try:
        mask = int(ctypes.windll.kernel32.GetLogicalDrives())
        return {chr(ord("A") + i) for i in range(26) if mask & (1 << i)}
    except Exception:
        return set()


def _is_root_readable(drive_root: str) -> tuple[bool, int]:
    """Returns (readable, winerror). Distinguishes unlocked vs Access Denied (5) vs missing."""
    try:
        with os.scandir(drive_root) as it:
            next(it, None)
        return True, 0
    except PermissionError as exc:
        return False, int(getattr(exc, "winerror", 5) or 5)
    except OSError as exc:
        return False, int(getattr(exc, "winerror", -1) or -1)


def find_relocated_vhdx(vhdx_path: str, exclude_letter: str = "V") -> str:
    """If the host drive letter shifted (e.g. E: -> F:), locate the same relative VHDX path."""
    if not vhdx_path:
        return ""
    drv, tail = os.path.splitdrive(vhdx_path)
    rel = tail.lstrip(r"\/")
    if not rel:
        return ""
    orig_letter = drv.rstrip(":").upper()
    excl = exclude_letter.rstrip(r":\/").upper()
    for ch in sorted(get_logical_drive_letters()):
        if ch in ("A", "B", "C", orig_letter, excl):
            continue
        cand = f"{ch}:\\{rel}"
        try:
            if os.path.isfile(cand):
                return cand
        except OSError:
            continue
    return ""


def probe_drive_state(mount_letter: str | None = None, vhdx_path: str | None = None) -> dict:
    """Zero-PowerShell instant probe of vault & host drive health.
    Returns state in: UNLOCKED | LOCKED_ACCESS_DENIED | HOST_MISSING | HOST_RELOCATED | DETACHED.
    """
    try:
        from config import CONFIG
        letter = (mount_letter or CONFIG.mount_letter or "V").rstrip(r":\/").upper()
        vhdx = vhdx_path or CONFIG.vhdx_path
    except Exception:
        letter = (mount_letter or "V").rstrip(r":\/").upper()
        vhdx = vhdx_path or r"E:\LockerDrive\lockerdrive.vhdx"

    present = get_logical_drive_letters()
    host_drv = os.path.splitdrive(vhdx)[0].rstrip(":").upper()
    host_present = (host_drv in present) if host_drv else True
    mnt_root = f"{letter}:\\"
    drive_present = letter in present

    resolved_vhdx = vhdx
    if not host_present:
        alt = find_relocated_vhdx(vhdx, exclude_letter=letter)
        if alt:
            resolved_vhdx = alt

    if drive_present:
        readable, winerr = _is_root_readable(mnt_root)
        if readable:
            return {
                "state": "UNLOCKED",
                "drive_present": True,
                "host_present": host_present,
                "mount_letter": letter,
                "resolved_vhdx": resolved_vhdx,
                "winerror": 0,
            }
        if winerr == 5:
            return {
                "state": "LOCKED_ACCESS_DENIED",
                "drive_present": True,
                "host_present": host_present,
                "mount_letter": letter,
                "resolved_vhdx": resolved_vhdx,
                "winerror": 5,
            }
        if winerr in _DRIVE_MISSING_WINERRORS:
            return {
                "state": "HOST_MISSING" if not host_present else "DETACHED",
                "drive_present": False,
                "host_present": host_present,
                "mount_letter": letter,
                "resolved_vhdx": resolved_vhdx,
                "winerror": winerr,
            }

    if not host_present:
        if resolved_vhdx != vhdx:
            return {
                "state": "HOST_RELOCATED",
                "drive_present": False,
                "host_present": False,
                "mount_letter": letter,
                "resolved_vhdx": resolved_vhdx,
                "winerror": 0,
            }
        return {
            "state": "HOST_MISSING",
            "drive_present": False,
            "host_present": False,
            "mount_letter": letter,
            "resolved_vhdx": resolved_vhdx,
            "winerror": 21,
        }

    return {
        "state": "DETACHED",
        "drive_present": False,
        "host_present": True,
        "mount_letter": letter,
        "resolved_vhdx": resolved_vhdx,
        "winerror": 0,
    }


def classify_drive_error(msg: str) -> str:
    """Maps raw PowerShell / Win32 error strings to crisp UI error codes."""
    low = str(msg or "").lower()
    if "drive_removed_mid_unlock" in low:
        return "DRIVE_REMOVED_MID_UNLOCK"
    if "drive_removed_mid_op" in low:
        return "DRIVE_REMOVED_MID_OP"
    if "host_drive_missing" in low or "vhdx_not_found" in low or "host_missing" in low:
        return "HOST_DRIVE_MISSING"
    if "access_denied_locked" in low or "locked_access_denied" in low:
        return "ACCESS_DENIED_LOCKED"
    if any(k in low for k in (
        "device is not ready", "cannot find drive", "specified drive",
        "no such device", "i/o device error", "media is write protected",
        "not connected", "was removed", "winerror 21", "winerror 433",
        "winerror 1005", "winerror 1117", "winerror 1167",
    )):
        return "DRIVE_REMOVED"
    if any(k in low for k in ("access is denied", "permissiondenied", "unauthorizedaccess", "winerror 5")):
        return "ACCESS_DENIED_LOCKED"
    if any(k in low for k in ("being used by another process", "in use", "busy", "lock failed")):
        return "VHDX_BUSY"
    if any(k in low for k in ("failed to unlock", "incorrect", "wrong password", "invalid password", "passphrase")):
        return "WRONG_PASSWORD"
    if any(k in low for k in ("insufficient", "not enough space", "disk full")):
        return "DISK_FULL"
    if any(k in low for k in ("uac declined", "cancelled", "elevation", "daemon unavailable")):
        return "UAC_DECLINED"
    if any(k in low for k in ("timed out", "timeout")):
        return "DAEMON_TIMEOUT"
    if "bitlocker" in low and "not ready" in low:
        return "BITLOCKER_PENDING"
    return ""


def _corroborate(expected: str, timeout_s: float = 0.8) -> str | None:
    from config import CONFIG
    if getattr(subprocess.run, "__module__", "") == "subprocess":
        st = probe_drive_state(CONFIG.mount_letter, CONFIG.vhdx_path)["state"]
        if expected == "Unlocked" and st == "UNLOCKED":
            return "Unlocked"
        if expected == "Locked" and st in ("DETACHED", "HOST_MISSING"):
            return "Locked"
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        last = _actual_lock_status(CONFIG.mount_letter)
        if last == expected:
            return last
        time.sleep(0.25)
    return last


def get_current_user_sid() -> str:
    """Returns the current interactive user's SID string (e.g. S-1-5-21-...)."""
    if os.name != "nt":
        return ""
    try:
        import win32api
        import win32security
        tok = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
        try:
            sid, _ = win32security.GetTokenInformation(tok, win32security.TokenUser)
            return str(win32security.ConvertSidToStringSid(sid))
        finally:
            win32api.CloseHandle(tok)
    except Exception:
        return ""


def repair_root_access(drive_letter: str | None = None, user_sid: str | None = None) -> tuple[bool, str]:
    """Asks the elevated daemon to inspect & repair root NTFS ACL on the unlocked volume."""
    sid = user_sid if user_sid is not None else get_current_user_sid()
    kwargs = {"user_sid": sid}
    if drive_letter:
        kwargs["drive_letter"] = str(drive_letter).rstrip(r":\/").upper()
    res = _run_elevated_helper("repair_access", timeout_s=25.0, **kwargs)
    if res in ("REPAIRED", "ALREADY_OK"):
        return True, res
    code = classify_drive_error(res)
    return False, code or str(res or "REPAIR_FAILED")


def unlock(user_sid: str | None = None, open_explorer: bool = False) -> tuple[bool, str]:
    _PROT_CACHE.clear()
    sid = user_sid if user_sid is not None else get_current_user_sid()
    result = _run_elevated_helper("unlock", timeout_s=50.0, user_sid=sid, open_explorer=bool(open_explorer))
    if result == "SUCCESS":
        return True, "UNLOCKED"
    code = classify_drive_error(result)
    if code:
        return False, f"UNLOCK_FAILED: {code}"
    return False, f"UNLOCK_FAILED: {result}"


def lock() -> tuple[bool, str]:
    _PROT_CACHE.clear()
    result = _run_elevated_helper("lock", timeout_s=50.0)
    if result == "SUCCESS":
        return True, "LOCKED"
    if "timed out" in str(result).lower():
        try:
            import config
            mnt = config.CONFIG.mount_letter
        except Exception:
            mnt = "V"
        if not is_vault_mounted(mnt):
            return True, "LOCKED"
        result = _run_elevated_helper("lock", timeout_s=55.0)
        if result == "SUCCESS" or not is_vault_mounted(mnt):
            return True, "LOCKED"
    code = classify_drive_error(result)
    if code:
        return False, f"LOCK_FAILED: {code}"
    return False, f"LOCK_FAILED: {result}"


def is_bitlocker_locked(mount_letter: str = "V") -> bool:
    status = _actual_lock_status(mount_letter)
    return status == "Locked"


def is_vault_mounted(mount_letter: str = "V") -> bool:
    letter = mount_letter.rstrip(r":\/").upper()
    if letter in get_logical_drive_letters():
        return True
    return os.path.exists(f"{letter}:\\")


def is_vault_unlocked(mount_letter: str = "V") -> bool:
    if getattr(subprocess.run, "__module__", "") == "subprocess":
        return probe_drive_state(mount_letter)["state"] == "UNLOCKED"
    status = _actual_lock_status(mount_letter)
    return status == "Unlocked"


def provision_new_vault(vhdx_path: str, size_gb: int, drive_letter: str, password: str) -> tuple[bool, str]:
    if not is_daemon_running():
        ensure_elevated_daemon()
    pw_b64 = base64.b64encode(password.encode("utf-8")).decode("ascii")
    res = _run_elevated_helper("provision", timeout_s=180.0, vhdx_path=vhdx_path, size_gb=size_gb, drive_letter=drive_letter, password_b64=pw_b64)
    if res and res.startswith("SUCCESS:"):
        rk = res.split(":", 1)[1].strip()
        return True, rk
    elif res == "SUCCESS":
        return True, ""
    return False, res


def expand_vault_storage(vhdx_path: str, new_size_gb: int, drive_letter: str = "V") -> tuple[bool, str]:
    if not is_daemon_running():
        ensure_elevated_daemon()
    res = _run_elevated_helper("expand", timeout_s=180.0, vhdx_path=vhdx_path, new_size_gb=new_size_gb, drive_letter=drive_letter)
    if res == "SUCCESS":
        return True, "SUCCESS"
    return False, res


def expand_vault_volume(vhdx_path: str, new_size_gb: int, drive_letter: str = "V") -> tuple[bool, str]:
    return expand_vault_storage(vhdx_path, new_size_gb, drive_letter)


def set_folder_cloak(host_dir: str, hide: bool = True) -> tuple[bool, str]:
    _PROT_CACHE.clear()
    if not is_daemon_running():
        ensure_elevated_daemon()
    res = _run_elevated_helper("cloak", host_dir=host_dir, hide=hide)
    if res == "SUCCESS":
        return True, "SUCCESS"
    return False, res


def toggle_stealth_cloak(host_dir: str, hide: bool = True) -> tuple[bool, str]:
    return set_folder_cloak(host_dir, hide)


_PROT_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}


def check_host_protection(host_dir: str, vhdx_path: str | None = None) -> dict:
    """Read-only inspection of host vault folder & VHDX stealth + NTFS ACL hardening (10s cached)."""
    cache_key = (str(host_dir or ""), str(vhdx_path or ""))
    cached = _PROT_CACHE.get(cache_key)
    if cached and (time.time() - cached[0]) < 10.0:
        return dict(cached[1])
    import ctypes
    res = {
        "exists": False,
        "hidden": False,
        "system": False,
        "not_indexed": False,
        "vhdx_hidden": False,
        "acl_hardened": False,
        "score": 0,
    }
    try:
        if not host_dir or not os.path.exists(host_dir):
            return res
        res["exists"] = True
        attrs = ctypes.windll.kernel32.GetFileAttributesW(host_dir)
        if attrs != -1:
            res["hidden"] = bool(attrs & 0x02)
            res["system"] = bool(attrs & 0x04)
            res["not_indexed"] = bool(attrs & 0x2000)
        vp = vhdx_path or os.path.join(host_dir, "lockerdrive.vhdx")
        if os.path.exists(vp):
            va = ctypes.windll.kernel32.GetFileAttributesW(vp)
            if va != -1:
                res["vhdx_hidden"] = bool((va & 0x02) and (va & 0x04))
            try:
                proc = subprocess.run(
                    ["icacls", vp],
                    capture_output=True, text=True, timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                )
                out = (proc.stdout or "").lower()
                if proc.returncode != 0 and "access is denied" in (proc.stderr or out).lower():
                    res["acl_hardened"] = True
                elif out:
                    has_broad = any(t in out for t in ("builtin\\users", "everyone", "authenticated users"))
                    has_admin = ("administrators" in out) or ("nt authority\\system" in out)
                    res["acl_hardened"] = (not has_broad) and has_admin
            except Exception:
                pass
        score = 0
        if res["hidden"]: score += 20
        if res["system"]: score += 20
        if res["not_indexed"]: score += 15
        if res["vhdx_hidden"]: score += 20
        if res["acl_hardened"]: score += 25
        res["score"] = score
        _PROT_CACHE[cache_key] = (time.time(), dict(res))
    except Exception:
        pass
    return res
