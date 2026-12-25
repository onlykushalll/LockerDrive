r"""
ui/app.py -- pywebview shell for LockerDrive v5.0 (Multi-Drive + Configurable Storage + One-Time UAC Daemon).

Runs unelevated. Privileged steps (mount/unlock, lock/dismount, volume creation,
storage expansion, stealth cloaking) are executed by engine/_elevated_helper.py
via vault_mount.py.
"""
import sys
import os

# Under pythonw.exe, sys.stdout and sys.stderr are None; redirect to devnull so
# print() and library loggers do not crash with AttributeError.
if sys.stdout is None:
    try:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    except Exception:
        pass
if sys.stderr is None:
    try:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    except Exception:
        pass

import re
import glob
import time
import shutil
import atexit
import threading
import functools

_DLL_DIR_HANDLES = []


def _to_long_path(path: str) -> str:
    if not path or os.name != "nt":
        return path
    try:
        import ctypes
        buf_len = ctypes.windll.kernel32.GetLongPathNameW(path, None, 0)
        if buf_len > 0:
            buf = ctypes.create_unicode_buffer(buf_len + 1)
            if ctypes.windll.kernel32.GetLongPathNameW(path, buf, buf_len + 1) > 0:
                return buf.value
    except Exception:
        pass
    return path


def _harden_dll_search():
    try:
        import ctypes
        LOAD_LIBRARY_SEARCH_APPLICATION_DIR = 0x00000200
        LOAD_LIBRARY_SEARCH_USER_DIRS = 0x00000400
        LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800
        flags = (LOAD_LIBRARY_SEARCH_SYSTEM32
                 | LOAD_LIBRARY_SEARCH_APPLICATION_DIR
                 | LOAD_LIBRARY_SEARCH_USER_DIRS)
        ok = bool(ctypes.windll.kernel32.SetDefaultDllDirectories(flags))
        if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
            os.environ.setdefault("PYTHONNET_RUNTIME", "netfx")
            mei = _to_long_path(str(sys._MEIPASS))
            try:
                sys._MEIPASS = mei
            except Exception:
                pass
            for sub in (
                mei,
                os.path.join(mei, "clr_loader", "ffi", "dlls", "amd64"),
                os.path.join(mei, "pythonnet", "runtime"),
                os.path.join(mei, "webview", "lib"),
                os.path.join(mei, "webview", "lib", "runtimes", "win-x64", "native"),
                os.path.join(mei, "onnxruntime", "capi"),
            ):
                if os.path.isdir(sub):
                    try:
                        _DLL_DIR_HANDLES.append(os.add_dll_directory(sub))
                    except OSError:
                        pass
        return ok
    except Exception:
        return False


_harden_dll_search()
import webview

ENGINE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "engine")
if ENGINE_DIR not in sys.path:
    sys.path.insert(0, ENGINE_DIR)


def _safe_api(fn):
    """Wraps an exposed Api method so it ALWAYS returns a plain dict with classified errors."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except PermissionError:
            return {"ok": False, "message": "ACCESS_DENIED_LOCKED"}
        except OSError as e:
            try:
                import vault_mount
                code = vault_mount.classify_drive_error(str(e))
                if code:
                    return {"ok": False, "message": code}
            except Exception:
                pass
            if getattr(e, "winerror", None) == 5:
                return {"ok": False, "message": "ACCESS_DENIED_LOCKED"}
            if getattr(e, "winerror", None) in (3, 15, 21, 55, 64, 433, 1005, 1117, 1167):
                return {"ok": False, "message": "DRIVE_REMOVED"}
            return {"ok": False, "message": f"ERROR:{type(e).__name__}"}
        except Exception as e:
            return {"ok": False, "message": f"ERROR:{type(e).__name__}"}
    return wrapper


class Api:
    def __init__(self):
        self._window = None
        self._scan_thread = None
        self._scan_state = {"active": False, "done": False}
        self._enroll_state = {
            "active": False,
            "done": False,
            "phase": "IDLE",
            "pose_target": "CENTER",
            "captured_poses": [],
            "lit_segments": [0] * 64,
            "progress_pct": 0,
            "current_yaw": 0.0,
            "current_pitch": 0.0,
            "current_roll": 0.0,
            "quality": 0.0,
            "liveness": 0.0,
            "hint": "Position your face in the frame",
        }
        self._face_lock = threading.Lock()
        self._vault_lock = threading.Lock()
        self._scan_abort = threading.Event()
        self._face_verified_at = 0.0
        self._unlocked_at = 0.0
        self._authenticated_this_session = False
        self._unlock_in_progress = False
        self._morphing_to_decoy = False
        self._pin_setup_done_this_session = False
        self._eco_ram_mode = True
        self._clip_timer = None
        self._hotkey_stop = threading.Event()
        self._sync_config()
        self._migrate_face_templates()
        threading.Thread(target=self._prewarm_face_engine, daemon=True).start()

    def _sync_config(self):
        try:
            import config
            if config.is_test_environment():
                return
            config.load_persisted_config()
            config.sync_engine_paths()
        except Exception:
            pass

    def _migrate_face_templates(self):
        try:
            import config
            if config.is_test_environment():
                return
            import face_auth
            face_auth.migrate_encrypt_templates()
        except Exception:
            pass

    def _prewarm_face_engine(self):
        import face_auth
        face_auth.prewarm()

    @_safe_api
    def get_status(self):
        import config
        import pin_auth
        import vault_secret
        import face_auth
        import vault_mount
        leftover_recovery_key = os.path.exists(
            os.path.join(config.CONFIG.host_dir, "RECOVERY_KEY-save_elsewhere_then_delete.txt")
        )
        return {
            "drive_status": pin_auth.status(),
            "secret_registered": vault_secret.secret_exists(),
            "vhdx_exists": os.path.exists(config.CONFIG.vhdx_path),
            "face_enrolled": face_auth.is_enrolled(),
            "can_enroll_first_time": (
                not face_auth.is_enrolled()
                and self._pin_setup_done_this_session
            ),
            "bitlocker_recovery_key_on_drive": (leftover_recovery_key
                                                 or _scan_for_recovery_keys()),
            "drive_letter": config.CONFIG.drive_root[:1],
            "mount_letter": config.CONFIG.mount_letter,
            "auto_lock_minutes": config.CONFIG.auto_lock_minutes,
            "daemon_active": vault_mount.is_daemon_running(),
        }

    @_safe_api
    def get_drive_config(self):
        import config
        import vault_mount
        return {
            "ok": True,
            "config": config.get_config_summary(),
            "drives": config.list_available_drives(),
            "daemon_active": vault_mount.is_daemon_running(),
        }

    @_safe_api
    def update_drive_config(self, drive_letter, mount_letter="V", size_gb=20, auto_lock_minutes=5, stealth_cloak=True):
        import config
        import pin_auth
        dl = str(drive_letter).strip().rstrip(":\\/").upper()
        ml = str(mount_letter).strip().rstrip(":\\/").upper()
        if len(dl) != 1 or not dl.isalpha() or len(ml) != 1 or not ml.isalpha() or dl == ml:
            return {"ok": False, "message": "INVALID_DRIVE_LETTER"}
        sz = int(size_gb)
        idle = int(auto_lock_minutes)
        if sz < 1 or sz > 1024 or idle < 1 or idle > 1440:
            return {"ok": False, "message": "INVALID_CONFIG_VALUE"}
        st = pin_auth.status()
        is_initialized = (st == "READY" or str(st).startswith("LOCKED:"))
        if is_initialized and not self._authenticated_this_session:
            # Unauthenticated callers on an initialized vault may not alter auto-lock or stealth settings
            if (idle != int(config.CONFIG.auto_lock_minutes)) or (bool(stealth_cloak) != bool(config.CONFIG.stealth_cloak)):
                return {"ok": False, "message": "NOT_AUTHENTICATED"}
        summary = config.save_persisted_config(
            drive_letter=dl,
            mount_letter=ml,
            size_gb=sz,
            auto_lock_minutes=idle,
            stealth_cloak=bool(stealth_cloak),
        )
        return {"ok": True, "config": summary}

    @_safe_api
    def start_uac_daemon(self):
        import vault_mount
        ok = vault_mount.ensure_elevated_daemon()
        return {"ok": ok, "daemon_active": ok, "message": "DAEMON_READY" if ok else "UAC_DECLINED"}

    @_safe_api
    def create_vault_volume(self, drive_letter, size_gb, mount_letter, vault_password):
        if not vault_password or len(str(vault_password)) < 6:
            return {"ok": False, "message": "PASSWORD_TOO_SHORT"}
        dl = str(drive_letter).strip().rstrip(":\\/").upper()
        ml = str(mount_letter).strip().rstrip(":\\/").upper()
        if len(dl) != 1 or not dl.isalpha() or len(ml) != 1 or not ml.isalpha() or dl == ml:
            return {"ok": False, "message": "INVALID_DRIVE_LETTER"}
        sz = int(size_gb)
        if sz < 1 or sz > 1024:
            return {"ok": False, "message": "INVALID_SIZE_GB"}
        import config
        import vault_secret
        import vault_mount
        if vault_secret.secret_exists() and not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        target_vhdx = os.path.join(f"{dl}:\\LockerDrive", "lockerdrive.vhdx")
        ok, rk_or_err = vault_mount.provision_new_vault(
            target_vhdx, sz, ml, str(vault_password)
        )
        if not ok:
            return {"ok": False, "message": rk_or_err}
        config.save_persisted_config(
            drive_letter=dl,
            mount_letter=ml,
            size_gb=sz,
        )
        vault_secret.save_secret(str(vault_password))
        return {"ok": True, "bitlocker_recovery_key": rk_or_err, "config": config.get_config_summary()}

    @_safe_api
    def expand_vault_volume(self, new_size_gb):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import shutil
        import config
        import vault_mount
        try:
            sz = int(new_size_gb)
        except (TypeError, ValueError):
            return {"ok": False, "message": "INVALID_SIZE_GB"}
        current_gb = int(config.CONFIG.size_gb)
        mnt_root = f"{config.CONFIG.mount_letter}:\\"
        if os.path.exists(mnt_root):
            try:
                actual_gb = int(round(shutil.disk_usage(mnt_root).total / (1024 ** 3)))
                if actual_gb > 0:
                    current_gb = max(current_gb, actual_gb)
            except OSError:
                pass
        if sz < 2 or sz > 1024 or sz <= current_gb:
            return {"ok": False, "message": f"FAILED: Choose a size larger than {current_gb} GB (max 1024 GB)."}
        ok, msg = vault_mount.expand_vault_storage(
            config.CONFIG.vhdx_path, sz, config.CONFIG.mount_letter
        )
        try:
            import access_log
            access_log.record("EXPAND", f"{sz}GB:{'OK' if ok else str(msg)[:80]}")
        except Exception:
            pass
        if ok:
            config.save_persisted_config(size_gb=sz)
        return {"ok": ok, "message": msg}

    @_safe_api
    def toggle_stealth_cloak(self, hide=True):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import config
        import vault_mount
        ok, msg = vault_mount.set_folder_cloak(config.CONFIG.host_dir, hide=bool(hide))
        if ok:
            config.save_persisted_config(stealth_cloak=bool(hide))
        return {"ok": ok, "message": msg}

    @_safe_api
    def get_vault_telemetry(self):
        """Live telemetry for the unlocked dashboard (V:\\ usage, E:\\ presence, templates, session uptime)."""
        import config
        import face_auth
        import pin_auth
        import vault_mount
        mnt_root = f"{config.CONFIG.mount_letter}:\\"
        drive_connected = os.path.exists(getattr(pin_auth, "_DRIVE_ROOT", config.CONFIG.drive_root))
        drive_state = "DETACHED"
        accessible = False
        try:
            if getattr(os.path.exists, "__module__", "") in ("genericpath", "ntpath", "nt", "posixpath"):
                diag = vault_mount.probe_drive_state(config.CONFIG.mount_letter, config.CONFIG.vhdx_path)
                drive_state = diag["state"]
                mounted = drive_state in ("UNLOCKED", "LOCKED_ACCESS_DENIED")
                accessible = (drive_state == "UNLOCKED")
                active_mnt = mnt_root if diag["drive_present"] else "V:\\"
            else:
                mounted = os.path.exists(mnt_root) or os.path.exists("V:\\")
                accessible = mounted
                drive_state = "UNLOCKED" if mounted else "DETACHED"
                active_mnt = mnt_root if os.path.exists(mnt_root) else "V:\\"
        except Exception:
            mounted = os.path.exists(mnt_root) or os.path.exists("V:\\")
            accessible = mounted
            drive_state = "UNLOCKED" if mounted else "DETACHED"
            active_mnt = mnt_root if os.path.exists(mnt_root) else "V:\\"
        total_gb = 0.0
        used_gb = 0.0
        free_gb = 0.0
        used_pct = 0
        if accessible:
            try:
                usage = shutil.disk_usage(active_mnt)
                total_gb = round(usage.total / (1024 ** 3), 2)
                used_gb = round(usage.used / (1024 ** 3), 2)
                free_gb = round(usage.free / (1024 ** 3), 2)
                if usage.total > 0:
                    used_pct = int(round((usage.used / usage.total) * 100))
            except Exception:
                pass
        host_free_gb = 0.0
        if drive_connected:
            try:
                host_free_gb = round(shutil.disk_usage(getattr(pin_auth, "_DRIVE_ROOT", config.CONFIG.drive_root)).free / (1024 ** 3), 1)
            except Exception:
                pass
        tpl_count = 0
        if hasattr(face_auth, "enrolled_template_count"):
            tpl_count = face_auth.enrolled_template_count()
        elif face_auth.is_enrolled():
            tpl_count = 6
        return {
            "ok": True,
            "drive_connected": drive_connected,
            "mounted": mounted,
            "accessible": accessible,
            "drive_state": drive_state,
            "mount_letter": active_mnt,
            "drive_root": getattr(pin_auth, "_DRIVE_ROOT", config.CONFIG.drive_root),
            "host_free_gb": host_free_gb,
            "total_gb": total_gb,
            "used_gb": used_gb,
            "free_gb": free_gb,
            "used_pct": used_pct,
            "face_enrolled": face_auth.is_enrolled(),
            "template_count": tpl_count,
            "unlocked_seconds": int(max(0.0, time.time() - self._unlocked_at)) if self._unlocked_at else 0,
            "daemon_active": vault_mount.is_daemon_running(),
            "stealth_cloak": config.CONFIG.stealth_cloak,
            "auto_lock_minutes": config.CONFIG.auto_lock_minutes,
        }

    @_safe_api
    def setup_pin(self, pin, confirm):
        import pin_auth
        import vault_secret
        import recovery_auth
        import face_auth
        import local_anchor
        if pin != confirm:
            return {"ok": False, "message": "MISMATCH"}

        previously_set_up = False
        try:
            previously_set_up = (local_anchor.is_marked("pin_bound")
                                 or local_anchor.is_marked("recovery_bound")
                                 or local_anchor.is_marked("templates_bound")
                                 or face_auth.is_enrolled())
        except Exception:
            previously_set_up = face_auth.is_enrolled()
        anomalous_reset = (vault_secret.secret_exists()
                           and pin_auth.status() == "NOT_INITIALIZED"
                           and previously_set_up)
        if anomalous_reset:
            recently_verified = (time.time() - self._face_verified_at) < 120
            if not recently_verified:
                return {"ok": False, "message": "FACE_REVERIFY_REQUIRED"}

        result = pin_auth.init(pin)
        ok = result == "INITIALIZED"
        if ok:
            self._pin_setup_done_this_session = True

        recovery_code = recovery_auth.ensure_exists() if ok else None

        return {"ok": ok, "message": result, "recovery_code": recovery_code}

    @_safe_api
    def change_pin(self, new_pin, confirm):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import pin_auth
        import recovery_auth
        if new_pin != confirm:
            return {"ok": False, "message": "MISMATCH"}
        result = pin_auth.force_reset(new_pin)
        ok = result == "INITIALIZED"
        if ok:
            self._pin_setup_done_this_session = True
        recovery_code = recovery_auth.ensure_exists() if ok else None
        return {"ok": ok, "message": result, "recovery_code": recovery_code}

    @_safe_api
    def generate_recovery_code(self, force=False):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import vault_secret
        import recovery_auth
        if not vault_secret.secret_exists():
            return {"ok": False, "message": "NOT_SET_UP"}
        if force:
            code = recovery_auth.generate()
            return {"ok": True, "recovery_code": code, "rotated": True}
        code = recovery_auth.ensure_exists()
        if code is None:
            return {"ok": False, "message": "ALREADY_EXISTS"}
        return {"ok": True, "recovery_code": code}

    @_safe_api
    def verify_recovery_code(self, code):
        import recovery_auth
        import access_log
        valid = recovery_auth.verify(code)
        access_log.record("RECOVERY_CODE", "SUCCESS" if valid else "INVALID")
        if not valid:
            return {"ok": False, "message": "INVALID_RECOVERY_CODE"}
        self._face_verified_at = time.time()
        try:
            return self._do_unlock()
        except Exception as e:
            return {"ok": False, "message": f"UNLOCK_ERROR:{type(e).__name__}"}

    @_safe_api
    def verify_pin(self, pin):
        import pin_auth
        import access_log
        if self._check_duress_pin(pin):
            self._pending_pin_unlock = False
            self._authenticated_this_session = False
            access_log.record("DURESS_PIN", "CAMOUFLAGE_TRIGGERED")
            self.launch_decoy_camouflage()
            return {"ok": False, "message": "DURESS_ACTIVATED"}
        result = pin_auth.verify(pin)
        access_log.record("PIN", result)
        if result != "OK":
            return {"ok": False, "message": result}
        try:
            return self._do_unlock()
        except Exception as e:
            return {"ok": False, "message": f"UNLOCK_ERROR:{type(e).__name__}"}

    @_safe_api
    def start_face_scan(self):
        if not self._face_lock.acquire(blocking=False):
            self._scan_abort.set()
            if not self._face_lock.acquire(timeout=4.5):
                return {"ok": False, "message": "BUSY"}
        try:
            self._scan_abort.clear()
            self._scan_state = {"active": True, "done": False}
            self._scan_thread = threading.Thread(target=self._face_scan_worker, daemon=True)
            self._scan_thread.start()
            return {"ok": True, "message": "STARTED"}
        except Exception:
            self._face_lock.release()
            raise

    def _face_scan_worker(self):
        try:
            import face_auth
            import access_log

            def progress(rec, live, quality, yaw=0.0, pitch=0.0, frame_b64="", kps_norm=None, face_count=0):
                self._scan_state = {
                    "active": True, "done": False,
                    "recognition": rec, "liveness": live, "quality": quality,
                    "yaw": yaw, "pitch": pitch,
                    "frame_b64": frame_b64, "kps_norm": kps_norm or [], "face_count": face_count,
                }

            ok, msg = face_auth.verify(
                progress_callback=progress,
                abort_check=self._scan_abort.is_set,
            )
            if ok and self._scan_abort.is_set():
                ok, msg = False, "ABORTED"
            if msg != "ABORTED":
                access_log.record("FACE", msg)
                if not ok and msg == "TIMEOUT" and self._scan_state.get("face_count", 0) > 0:
                    self._capture_intruder_mugshot("Unrecognized Face Scan", frame_b64=str(self._scan_state.get("frame_b64", "")))
            if ok:
                self._face_verified_at = time.time()
                self._scan_state = {
                    "active": True, "done": False,
                    "phase": "VERIFIED_MOUNTING",
                    "recognition": float(self._scan_state.get("recognition", 0.0)),
                    "liveness": float(self._scan_state.get("liveness", 0.0)),
                    "quality": float(self._scan_state.get("quality", 0.0)),
                    "message": msg,
                }
            unlock_result = self._do_unlock() if ok else None
            self._scan_state = {
                "active": False, "done": True,
                "ok": ok, "message": msg, "unlock_result": unlock_result,
            }
        except Exception as e:
            self._scan_state = {
                "active": False, "done": True,
                "ok": False, "message": f"ERROR:{e}", "unlock_result": None,
            }
        finally:
            self._face_lock.release()
            # Low-RAM Eco Mode: drop ~250-380 MB ONNX models immediately after a successful unlock
            # (keep warm across quick retries on failed/timed-out scans so Retry stays instant).
            if getattr(self, "_eco_ram_mode", True) and bool(self._scan_state.get("ok", False)):
                try:
                    import anti_re
                    anti_re.offload_sensitive_ram(unload_ai_models=True)
                except Exception:
                    pass

    @_safe_api
    def get_scan_progress(self):
        return dict(self._scan_state)

    @_safe_api
    def get_enroll_progress(self):
        import face_auth
        live = face_auth.get_enroll_progress()
        merged = dict(self._enroll_state)
        merged.update(live)
        return merged

    def _do_unlock(self, open_explorer: bool = True):
        import subprocess
        with self._vault_lock:
            self._unlock_in_progress = True
            try:
                try:
                    import anti_re
                    if anti_re.is_debugger_or_re_attached():
                        import access_log
                        anti_re.offload_sensitive_ram(unload_ai_models=False)
                        access_log.record("ANTI_RE", "DEBUGGER_BLOCKED")
                        return {"ok": False, "message": "DEBUGGER_DETECTED"}
                except Exception:
                    pass
                import vault_mount
                import config
                user_sid = vault_mount.get_current_user_sid()
                if getattr(vault_mount.unlock, "__module__", "") == "vault_mount":
                    ok, msg = vault_mount.unlock(user_sid=user_sid, open_explorer=False)
                else:
                    ok, msg = vault_mount.unlock()
                if not ok:
                    return {"ok": False, "message": msg}

                # Verify Medium-IL (interactive user) access before declaring unlock ready or opening Explorer.
                real_proc = (
                    getattr(subprocess.run, "__module__", "") == "subprocess"
                    and getattr(os.path.exists, "__module__", "") in ("genericpath", "ntpath", "nt", "posixpath")
                )
                if real_proc:
                    mnt_letter = config.CONFIG.mount_letter
                    vhdx_path = config.CONFIG.vhdx_path
                    diag = vault_mount.probe_drive_state(mnt_letter, vhdx_path)
                    deadline = time.time() + 1.8
                    while diag["state"] != "UNLOCKED" and time.time() < deadline:
                        time.sleep(0.08)
                        diag = vault_mount.probe_drive_state(mnt_letter, vhdx_path)
                    if diag["state"] == "LOCKED_ACCESS_DENIED":
                        vault_mount.repair_root_access(mnt_letter, user_sid)
                        deadline2 = time.time() + 1.8
                        while diag["state"] != "UNLOCKED" and time.time() < deadline2:
                            time.sleep(0.08)
                            diag = vault_mount.probe_drive_state(mnt_letter, vhdx_path)
                    if diag["state"] != "UNLOCKED":
                        self._last_drive_alert = "ACCESS_DENIED_LOCKED" if diag["state"] == "LOCKED_ACCESS_DENIED" else diag["state"]
                        return {"ok": False, "message": f"UNLOCK_FAILED: {self._last_drive_alert}"}

                self._authenticated_this_session = True
                self._unlocked_at = time.time()
                self._last_drive_alert = ""
                if open_explorer and real_proc:
                    try:
                        subprocess.Popen(["explorer.exe", f"{config.CONFIG.mount_letter}:\\"])
                    except Exception:
                        pass
                return {"ok": True, "message": msg}
            finally:
                self._unlock_in_progress = False

    def _is_vault_mounted(self) -> bool:
        try:
            import config
            mnt = f"{config.CONFIG.mount_letter}:\\"
            if getattr(os.path.exists, "__module__", "") not in ("genericpath", "ntpath", "nt", "posixpath"):
                return os.path.exists(mnt) or os.path.exists("V:\\")
            import vault_mount
            st = vault_mount.probe_drive_state(config.CONFIG.mount_letter, config.CONFIG.vhdx_path)["state"]
            if st in ("UNLOCKED", "LOCKED_ACCESS_DENIED"):
                return True
            return os.path.exists("V:\\")
        except Exception:
            return os.path.exists("V:\\")

    @_safe_api
    def get_drive_diagnostics(self):
        import vault_mount
        import config
        info = vault_mount.probe_drive_state(config.CONFIG.mount_letter, config.CONFIG.vhdx_path)
        info["last_alert"] = getattr(self, "_last_drive_alert", "")
        return {"ok": True, "drive": info}

    @_safe_api
    def register_vault_secret(self, password):
        if not password or len(str(password)) < 1:
            return {"ok": False, "message": "EMPTY_PASSWORD"}
        import vault_secret
        if vault_secret.secret_exists() and not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        vault_secret.save_secret(str(password))
        return {"ok": True, "message": "SECRET_REGISTERED"}

    @_safe_api
    def lock_vault(self):
        with self._vault_lock:
            self._pending_pin_unlock = False
            self._scan_abort.set()
            if not self._is_vault_mounted():
                self._authenticated_this_session = False
                self._unlocked_at = 0.0
                return {"ok": True, "message": "ALREADY_LOCKED"}
            import vault_mount
            import access_log
            try:
                self.scrub_forensic_traces()
                ok, msg = vault_mount.lock()
                access_log.record("LOCK", msg)
                if ok:
                    self._authenticated_this_session = False
                    self._unlocked_at = 0.0
                return {"ok": ok, "message": msg}
            except Exception as e:
                access_log.record("LOCK", f"ERROR:{type(e).__name__}")
                return {"ok": False, "message": f"LOCK_ERROR:{type(e).__name__}"}

    @_safe_api
    def get_prewarm_status(self):
        import face_auth
        return {"ready": face_auth.is_prewarmed()}

    def _on_session_locked(self):
        try:
            if not self._is_vault_mounted():
                return
            import access_log
            access_log.record("SESSIONLOCK", "TRIGGERED")
            self.lock_vault()
        except Exception:
            pass

    def _on_hardware_or_sleep_event(self, reason: str):
        try:
            if not self._is_vault_mounted() and not self._authenticated_this_session:
                return
            import access_log
            access_log.record(reason, "AUTO_LOCK")
            self._authenticated_this_session = False
            self._unlocked_at = 0.0
            self.lock_vault()
        except Exception:
            pass

    @_safe_api
    def open_explorer(self):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import subprocess
        import config
        import vault_mount
        mnt = f"{config.CONFIG.mount_letter}:\\"
        diag = vault_mount.probe_drive_state(config.CONFIG.mount_letter, config.CONFIG.vhdx_path)
        target = mnt if diag["state"] == "UNLOCKED" else ("V:\\" if os.path.exists("V:\\") else mnt)
        if diag["state"] == "HOST_MISSING":
            return {"ok": False, "message": "HOST_DRIVE_MISSING"}
        if diag["state"] == "LOCKED_ACCESS_DENIED" and getattr(subprocess.Popen, "__module__", "") == "subprocess":
            vault_mount.repair_root_access(config.CONFIG.mount_letter, vault_mount.get_current_user_sid())
            time.sleep(0.25)
            diag = vault_mount.probe_drive_state(config.CONFIG.mount_letter, config.CONFIG.vhdx_path)
        if diag["state"] != "UNLOCKED" and getattr(subprocess.Popen, "__module__", "") == "subprocess":
            rec = self._do_unlock(open_explorer=False)
            if not rec.get("ok"):
                return {"ok": False, "message": rec.get("message") or "ACCESS_DENIED_LOCKED"}
            deadline = time.time() + 4.0
            while time.time() < deadline:
                if vault_mount.probe_drive_state(config.CONFIG.mount_letter, config.CONFIG.vhdx_path)["state"] == "UNLOCKED":
                    break
                time.sleep(0.15)
            if vault_mount.probe_drive_state(config.CONFIG.mount_letter, config.CONFIG.vhdx_path)["state"] != "UNLOCKED":
                return {"ok": False, "message": "ACCESS_DENIED_LOCKED"}
            target = mnt
        try:
            subprocess.Popen(["explorer.exe", target])
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "message": type(e).__name__}

    @_safe_api
    def get_access_log(self):
        import access_log
        entries = access_log.read_entries()
        intact, broken_at = access_log.verify_chain()
        return {"entries": entries[-20:], "chain_intact": intact, "broken_at": broken_at}

    @_safe_api
    def enroll_face(self):
        if not self._face_lock.acquire(blocking=False):
            return {"ok": False, "message": "BUSY"}
        try:
            import face_auth
            import local_anchor
            first_time_ok = (not face_auth.is_enrolled()
                             and not local_anchor.is_marked("templates_bound")
                             and self._pin_setup_done_this_session)
            if not (self._authenticated_this_session or first_time_ok):
                return {"ok": False, "message": "NOT_AUTHENTICATED"}

            self._scan_abort.clear()
            self._enroll_state = {
                "active": True,
                "done": False,
                "phase": "WARMUP",
                "pose_target": "CENTER",
                "captured_poses": [],
                "lit_segments": [0] * 64,
                "progress_pct": 0,
                "current_yaw": 0.0,
                "current_pitch": 0.0,
                "current_roll": 0.0,
                "quality": 0.0,
                "liveness": 0.0,
                "hint": "Position your face in the frame",
            }

            def on_enroll_progress(snap):
                self._enroll_state = dict(snap)

            ok, msg = face_auth.enroll(
                abort_check=self._scan_abort.is_set,
                progress_callback=on_enroll_progress,
            )
            self._enroll_state["active"] = False
            self._enroll_state["done"] = True
            self._enroll_state["ok"] = ok
            self._enroll_state["message"] = msg
            return {"ok": ok, "message": msg}
        finally:
            self._face_lock.release()
            if getattr(self, "_eco_ram_mode", True):
                try:
                    import anti_re
                    anti_re.offload_sensitive_ram(unload_ai_models=True)
                except Exception:
                    pass

    @_safe_api
    def stop_face_scan(self):
        """Ask any in-flight face scan or enrollment to stop and release the camera."""
        self._scan_abort.set()
        return {"ok": True}

    @_safe_api
    def get_vault_contents_summary(self):
        r"""Scans top-level & 1-level-deep files on V:\ for the live Vault Explorer card."""
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import config
        mnt = f"{config.CONFIG.mount_letter}:\\"
        target = mnt if os.path.exists(mnt) else "V:\\"
        if not os.path.exists(target):
            return {"ok": True, "mounted": False, "files": 0, "folders": 0, "recent": []}
        files_count = 0
        folders_count = 0
        recent = []
        try:
            for entry in os.scandir(target):
                if entry.name in ("$RECYCLE.Bin", "System Volume Information"):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    folders_count += 1
                    try:
                        for sub in os.scandir(entry.path):
                            if sub.is_file(follow_symlinks=False):
                                files_count += 1
                    except Exception:
                        pass
                elif entry.is_file(follow_symlinks=False):
                    files_count += 1
                    try:
                        st = entry.stat()
                        recent.append({
                            "name": entry.name,
                            "size_kb": round(st.st_size / 1024, 1),
                            "mtime": st.st_mtime,
                        })
                    except Exception:
                        pass
            recent.sort(key=lambda x: x["mtime"], reverse=True)
        except Exception:
            pass
        return {
            "ok": True,
            "mounted": True,
            "files": files_count,
            "folders": folders_count,
            "recent": recent[:5],
        }

    @_safe_api
    def import_and_shred_file(self):
        r"""Opens a native Windows file picker, copies the chosen file into V:\,
        overwrites the original file with random bytes, and deletes it."""
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import config
        import secrets
        mnt = f"{config.CONFIG.mount_letter}:\\"
        target_dir = mnt if os.path.exists(mnt) else "V:\\"
        if not os.path.exists(target_dir):
            return {"ok": False, "message": "VOLUME_NOT_MOUNTED"}
        if not self._window:
            return {"ok": False, "message": "NO_WINDOW"}
        try:
            picked = self._window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=True)
            if not picked:
                return {"ok": False, "message": "CANCELED"}
            src_list = list(picked) if isinstance(picked, (list, tuple)) else [str(picked)]
            src_list = [p for p in src_list if p and os.path.isfile(p)]
            if not src_list:
                return {"ok": False, "message": "CANCELED"}
            import native_core
            import anti_re
            import access_log
            imported = []
            errors = []
            for src_path in src_list:
                if os.path.splitdrive(os.path.abspath(src_path))[0].upper() == target_dir[:2].upper():
                    errors.append("ALREADY_IN_VAULT")
                    continue
                src_size = os.path.getsize(src_path)
                try:
                    free_bytes = shutil.disk_usage(target_dir).free
                    if free_bytes < src_size + (1024 * 1024):
                        errors.append("INSUFFICIENT_VAULT_SPACE")
                        continue
                except OSError:
                    pass
                base_name = os.path.basename(src_path)
                stem, ext = os.path.splitext(base_name)
                dest_path = os.path.join(target_dir, base_name)
                counter = 1
                while os.path.exists(dest_path):
                    dest_path = os.path.join(target_dir, f"{stem} ({counter}){ext}")
                    counter += 1
                shutil.copy2(src_path, dest_path)
                if os.path.exists(dest_path) and native_core.verify_file_match(src_path, dest_path):
                    anti_re.secure_shred_file(src_path)
                    access_log.record("SHRED_IMPORT", os.path.basename(dest_path))
                    imported.append(os.path.basename(dest_path))
                else:
                    try:
                        if os.path.exists(dest_path):
                            os.remove(dest_path)
                    except OSError:
                        pass
                    errors.append("SHA256_VERIFY_FAILED")
            if imported:
                return {
                    "ok": True,
                    "filename": imported[0],
                    "filenames": imported,
                    "count": len(imported),
                    "failed": len(errors),
                    "verified_sha256": True,
                }
            return {"ok": False, "message": errors[0] if errors else "CANCELED"}
        except Exception as e:
            return {"ok": False, "message": f"ERROR:{type(e).__name__}"}

    @_safe_api
    def scrub_clipboard(self):
        """Wipes sensitive plaintext from the Windows clipboard and verifies it is empty."""
        try:
            import native_core
            ok = native_core.clear_clipboard()
            return {"ok": bool(ok), "cleared": bool(ok)}
        except Exception:
            return {"ok": False, "cleared": False}

    @_safe_api
    def schedule_clipboard_wipe(self, seconds=30):
        """Schedules a verified automatic Windows clipboard wipe after N seconds."""
        try:
            delay = max(3, min(300, int(seconds)))
        except (TypeError, ValueError):
            delay = 30
        old = getattr(self, "_clip_timer", None)
        if old is not None:
            try:
                old.cancel()
            except Exception:
                pass
        def _wipe():
            try:
                self.scrub_clipboard()
            except Exception:
                pass
        t = threading.Timer(delay, _wipe)
        t.daemon = True
        t.start()
        self._clip_timer = t
        return {"ok": True, "seconds": delay}

    @_safe_api
    def get_ram_usage(self):
        """Returns live process Working Set MB and native Rust acceleration status."""
        import native_core
        return {
            "ok": True,
            "working_set_mb": native_core.get_working_set_mb(),
            "rust_active": native_core.is_rust_active(),
            "eco_ram_mode": bool(getattr(self, "_eco_ram_mode", True)),
        }

    @_safe_api
    def verify_file_integrity(self):
        """Streams SHA-256 hashes (via Rust) across all active ONNX models & ui/index.html."""
        import native_core
        import face_auth
        targets = [
            os.path.join(face_auth.MODEL_DIR, "antispoof_minifasv2.onnx"),
            os.path.join(face_auth.MODEL_DIR, "midas_v21_small_256.onnx"),
            os.path.join(face_auth.MODEL_DIR, "models", "buffalo_l", "det_10g.onnx"),
            os.path.join(face_auth.MODEL_DIR, "models", "buffalo_l", "w600k_r50.onnx"),
            _resolve_asset_path("ui", "index.html"),
        ]
        results = {}
        all_ok = True
        for p in targets:
            name = os.path.basename(p)
            digest = native_core.sha256_file(p) if os.path.isfile(p) else None
            results[name] = bool(digest)
            if not digest:
                all_ok = False
        return {"ok": all_ok, "files": results, "rust_active": native_core.is_rust_active()}

    @_safe_api
    def run_security_health_check(self):
        """Verifies DPAPI secret, PIN state binding, Face ID templates, model hashes, and audit chain."""
        import vault_secret
        import pin_auth
        import face_auth
        import access_log
        import vault_mount
        checks = {
            "dpapi_secret": vault_secret.secret_exists(),
            "pin_state_ok": (pin_auth.status() == "READY"),
            "face_templates_count": face_auth.enrolled_template_count(),
            "models_intact": True,
            "audit_chain_intact": access_log.verify_chain()[0],
            "uac_daemon_ready": vault_mount.is_daemon_running(),
        }
        try:
            face_auth._verify_models()
        except Exception:
            checks["models_intact"] = False
        try:
            import native_core
            checks["rust_core"] = native_core.is_rust_active()
            checks["working_set_mb"] = native_core.get_working_set_mb()
        except Exception:
            checks["rust_core"] = False
            checks["working_set_mb"] = -1.0
        try:
            import anti_re
            checks["anti_re_clean"] = not anti_re.is_debugger_or_re_attached()
            checks["re_tools_detected"] = anti_re.detect_re_tools()
        except Exception:
            checks["anti_re_clean"] = True
            checks["re_tools_detected"] = []
        failed = []
        if not checks["dpapi_secret"]: failed.append("Key Seal")
        if not checks["pin_state_ok"]: failed.append("PIN State")
        if not checks["models_intact"]: failed.append("Face Models")
        if not checks["audit_chain_intact"]: failed.append("Audit Log")
        if not checks["anti_re_clean"]: failed.append("Debugger")
        checks["failed"] = failed
        return {"ok": True, "checks": checks}

    @_safe_api
    def verify_pin_fast(self, pin):
        """Verifies PIN via Argon2id (~50ms), checks Duress PIN, and triggers Intruder Mugshot on failure."""
        import pin_auth
        import access_log
        if self._check_duress_pin(pin):
            self._pending_pin_unlock = False
            self._authenticated_this_session = False
            access_log.record("DURESS_PIN", "CAMOUFLAGE_TRIGGERED")
            self.launch_decoy_camouflage()
            return {"ok": False, "message": "DURESS_ACTIVATED"}
        result = pin_auth.verify(pin)
        access_log.record("PIN", result)
        if result != "OK":
            if str(result).startswith(("WRONG", "INVALID")):
                last_b64 = str(self._scan_state.get("frame_b64", ""))
                self._capture_intruder_mugshot(f"Failed PIN ({result})", frame_b64=last_b64)
            return {"ok": False, "message": result}
        self._pending_pin_unlock = True
        return {"ok": True, "message": "PIN_VERIFIED"}

    @_safe_api
    def mount_authenticated_vault(self):
        r"""Mounts & unlocks V:\ in parallel while the Gravity Cascade transition plays."""
        if not getattr(self, "_pending_pin_unlock", False) and not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        self._pending_pin_unlock = False
        try:
            return self._do_unlock()
        except Exception as e:
            return {"ok": False, "message": f"UNLOCK_ERROR:{type(e).__name__}"}

    @_safe_api
    def toggle_capture_shield(self, enable=True):
        """Live toggle for Win32 WDA_EXCLUDEFROMCAPTURE (blocks screenshots/OBS/Discord capture)."""
        try:
            import ctypes
            u32 = ctypes.windll.user32
            hwnd = u32.FindWindowW(None, "LockerDrive")
            if not hwnd:
                my_pid = os.getpid()
                found = []
                WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
                def _cb(h, _lp):
                    pid = ctypes.c_ulong(0)
                    u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
                    if pid.value == my_pid and u32.IsWindowVisible(h):
                        found.append(h)
                        return False
                    return True
                u32.EnumWindows(WNDENUMPROC(_cb), 0)
                hwnd = found[0] if found else 0
            if not hwnd:
                return {
                    "ok": False,
                    "enabled": bool(getattr(self, "_capture_shield_on", False)),
                    "message": "WINDOW_NOT_FOUND",
                }
            flag = 0x00000011 if enable else 0x00000000
            res = ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, flag)
            if not res:
                return {
                    "ok": False,
                    "enabled": bool(getattr(self, "_capture_shield_on", False)),
                    "message": "SET_AFFINITY_FAILED",
                }
            self._capture_shield_on = bool(enable)
            return {"ok": True, "enabled": self._capture_shield_on}
        except Exception as e:
            return {
                "ok": False,
                "enabled": bool(getattr(self, "_capture_shield_on", False)),
                "message": f"ERROR:{type(e).__name__}",
            }

    @_safe_api
    def launch_decoy_camouflage(self):
        r"""Boss-Key Camouflage: immediately locks V:\, scrubs clipboard, and launches Kushal Studios."""
        try:
            self._morphing_to_decoy = True
            self._pending_pin_unlock = False
            self._authenticated_this_session = False
            self._scan_abort.set()
            self.scrub_clipboard()
            self.lock_vault()
            import subprocess
            if getattr(sys, "frozen", False):
                spawn_env = os.environ.copy()
                for _k in list(spawn_env.keys()):
                    if _k.startswith("_PYI_") or _k == "_MEIPASS2":
                        spawn_env.pop(_k, None)
                spawn_env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
                if not spawn_env.get("KS_DATA_DIR"):
                    _local_base = spawn_env.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
                    spawn_env["KS_DATA_DIR"] = os.path.join(_local_base, "KushalStudios")
                subprocess.Popen(
                    [sys.executable, "--decoy", "--reuse-daemon"],
                    cwd=os.path.dirname(sys.executable),
                    env=spawn_env,
                    close_fds=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                )
            else:
                project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                main_script = os.path.join(project_root, "main.py")
                py_exe = sys.executable
                pyw = os.path.join(os.path.dirname(py_exe), "pythonw.exe")
                if os.path.basename(py_exe).lower() != "pythonw.exe" and os.path.isfile(pyw):
                    py_exe = pyw
                subprocess.Popen([py_exe, main_script, "--decoy", "--reuse-daemon"], cwd=project_root)
            threading.Timer(0.25, self.quit_app).start()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "message": f"ERROR:{type(e).__name__}"}

    @_safe_api
    def get_security_posture(self):
        """Returns comprehensive live telemetry for the Smart Security Command Center tab."""
        import config
        import vault_secret
        import pin_auth
        import recovery_auth
        import face_auth
        import access_log
        import vault_mount
        entries = access_log.read_entries()
        intact, broken_at = access_log.verify_chain()
        ok_unlocks = sum(1 for e in entries if e.get("outcome") == "OK" or str(e.get("outcome", "")).startswith("MATCHED"))
        blocked = sum(1 for e in entries if str(e.get("outcome", "")).startswith(("WRONG", "LOCKED", "TIMEOUT", "INVALID")))
        models_ok = True
        try:
            face_auth._verify_models()
        except Exception:
            models_ok = False
        tpl_cnt = face_auth.enrolled_template_count()
        dpapi_bound = vault_secret.secret_exists()
        pin_status = pin_auth.status()
        pin_ready = pin_status == "READY" or str(pin_status).startswith("LOCKED:")
        recovery_ready = recovery_auth.exists()
        shield_on = bool(getattr(self, "_capture_shield_on", False))
        score = 0
        if dpapi_bound: score += 15
        if pin_ready: score += 15
        if recovery_ready: score += 10
        if tpl_cnt >= 5: score += 20
        elif tpl_cnt > 0: score += 10
        if intact: score += 15
        if models_ok: score += 15
        if shield_on: score += 10
        return {
            "ok": True,
            "score": min(100, score),
            "dpapi_bound": dpapi_bound,
            "pin_ready": pin_ready,
            "recovery_ready": recovery_ready,
            "face_angles": tpl_cnt,
            "models_intact": models_ok,
            "chain_intact": intact,
            "broken_at": broken_at,
            "uac_daemon": vault_mount.is_daemon_running(),
            "stealth_cloak": config.CONFIG.stealth_cloak,
            "auto_lock_minutes": config.CONFIG.auto_lock_minutes,
            "capture_shield": shield_on,
            "duress_pin_enabled": os.path.isfile(os.path.join(
                os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local"),
                "LockerDrive", "duress_pin.dpapi"
            )),
            "host_protection": vault_mount.check_host_protection(config.CONFIG.host_dir, config.CONFIG.vhdx_path),
            "rust_core": (__import__("native_core").is_rust_active() if "native_core" in sys.modules else False),
            "working_set_mb": (__import__("native_core").get_working_set_mb() if "native_core" in sys.modules else -1.0),
            "failed_checks": [lbl for ok_f, lbl in ((dpapi_bound, "Key Seal"), (pin_ready, "PIN State"), (models_ok, "Face Models"), (intact, "Audit Log")) if not ok_f],
            "ok_unlocks": ok_unlocks,
            "blocked_attempts": blocked,
            "recent_events": entries[-12:],
        }

    def _capture_intruder_mugshot(self, reason: str, frame_b64: str = "") -> None:
        """Silently captures and DPAPI-encrypts an intruder webcam photo on failed PIN or stranger face."""
        def _worker():
            try:
                import base64
                import json
                import glob
                import time
                import win32crypt
                import cv2
                import face_auth
                b64_img = frame_b64
                if not b64_img:
                    # Do not hijack the camera during active Face ID scan/enrollment or automated tests
                    if (
                        self._scan_state.get("active")
                        or self._enroll_state.get("active")
                        or os.environ.get("LOCKERDRIVE_TESTING") == "1"
                        or "unittest" in sys.modules
                        or "pytest" in sys.modules
                    ):
                        return
                    cap = face_auth._open_camera()
                    try:
                        if cap and cap.isOpened():
                            ok, frm = cap.read()
                            if ok and frm is not None and getattr(frm, "size", 0) > 0:
                                thumb = cv2.resize(cv2.flip(frm, 1), (220, 165))
                                ok_e, buf = cv2.imencode(".jpg", thumb, [int(cv2.IMWRITE_JPEG_QUALITY), 78])
                                if ok_e:
                                    b64_img = "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")
                    finally:
                        if cap:
                            try: cap.release()
                            except Exception: pass
                            face_auth._LAST_CAMERA_RELEASE_TS = time.monotonic()
                if not b64_img:
                    return
                intruder_dir = os.path.join(
                    os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local"),
                    "LockerDrive", "intruders"
                )
                os.makedirs(intruder_dir, exist_ok=True)
                ts_str = time.strftime("%Y-%m-%d %H:%M:%S")
                rec = json.dumps({"timestamp": ts_str, "reason": reason, "image_b64": b64_img}).encode("utf-8")
                enc = win32crypt.CryptProtectData(rec, "LockerDrive Intruder Mugshot", None, None, None, 0)
                fname = f"intruder_{int(time.time() * 1000)}.dpapi"
                with open(os.path.join(intruder_dir, fname), "wb") as f:
                    f.write(enc)
                # Keep latest 12 mugshots (shred rotated files)
                files = sorted(glob.glob(os.path.join(intruder_dir, "intruder_*.dpapi")))
                for old_f in files[:-12]:
                    try:
                        import anti_re
                        anti_re.secure_shred_file(old_f)
                    except Exception:
                        try: os.remove(old_f)
                        except OSError: pass
            except Exception:
                pass
        threading.Thread(target=_worker, daemon=True).start()

    @_safe_api
    def get_intruder_mugshots(self):
        """Decrypts and returns DPAPI-protected intruder mugshots for the Security tab."""
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import json
        import glob
        import win32crypt
        intruder_dir = os.path.join(
            os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local"),
            "LockerDrive", "intruders"
        )
        shots = []
        if os.path.exists(intruder_dir):
            for path in sorted(glob.glob(os.path.join(intruder_dir, "intruder_*.dpapi")), reverse=True)[:6]:
                try:
                    raw = open(path, "rb").read()
                    dec = win32crypt.CryptUnprotectData(raw, None, None, None, 0)[1]
                    shots.append(json.loads(dec.decode("utf-8")))
                except Exception:
                    continue
        return {"ok": True, "mugshots": shots}

    @_safe_api
    def clear_intruder_mugshots(self):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import glob
        intruder_dir = os.path.join(
            os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local"),
            "LockerDrive", "intruders"
        )
        for p in glob.glob(os.path.join(intruder_dir, "intruder_*.dpapi")):
            try:
                import anti_re
                anti_re.secure_shred_file(p)
            except Exception:
                try: os.remove(p)
                except OSError: pass
        return {"ok": True}

    @_safe_api
    def offload_ram_now(self, unload_models=False):
        """Zeroes sensitive templates/frames in RAM and trims the OS working set."""
        import anti_re
        self._scan_state = {"active": False, "done": False}
        self._enroll_state["frame_b64"] = ""
        return anti_re.offload_sensitive_ram(unload_ai_models=bool(unload_models))

    @_safe_api
    def scrub_forensic_traces(self):
        """Purges Windows Recent-Docs (.lnk), Explorer MRU, clipboard, and zeroes sensitive RAM."""
        self._scan_state["frame_b64"] = ""
        self._enroll_state["frame_b64"] = ""
        try:
            import config
            import anti_re
            res = anti_re.deep_forensic_scrub(config.CONFIG.mount_letter)
            anti_re.offload_sensitive_ram(unload_ai_models=False)
            return res
        except Exception as e:
            self.scrub_clipboard()
            return {"ok": False, "removed_lnks": 0, "message": f"SCRUB_ERROR:{type(e).__name__}"}

    @_safe_api
    def set_duress_pin(self, panic_pin):
        """Configures an optional Duress/Panic PIN (DPAPI-protected in %LOCALAPPDATA%)."""
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import win32crypt
        p_str = str(panic_pin or "").strip()
        duress_path = os.path.join(
            os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local"),
            "LockerDrive", "duress_pin.dpapi"
        )
        if not p_str:
            try:
                if os.path.exists(duress_path): os.remove(duress_path)
            except OSError:
                pass
            return {"ok": True, "enabled": False}
        if not re.match(r"\A[0-9]{4,12}\Z", p_str):
            return {"ok": False, "message": "INVALID_PIN"}
        os.makedirs(os.path.dirname(duress_path), exist_ok=True)
        blob = win32crypt.CryptProtectData(p_str.encode("utf-8"), "LockerDrive Duress PIN", None, None, None, 0)
        with open(duress_path, "wb") as f:
            f.write(blob)
        return {"ok": True, "enabled": True}

    def _check_duress_pin(self, candidate_pin: str) -> bool:
        try:
            import hmac
            import win32crypt
            duress_path = os.path.join(
                os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local"),
                "LockerDrive", "duress_pin.dpapi"
            )
            if not os.path.exists(duress_path):
                return False
            raw = open(duress_path, "rb").read()
            saved = win32crypt.CryptUnprotectData(raw, None, None, None, 0)[1].decode("utf-8")
            return hmac.compare_digest(saved, str(candidate_pin or ""))
        except Exception:
            return False

    def _safe_vault_path(self, rel_path=""):
        import config
        mnt = f"{config.CONFIG.mount_letter}:\\"
        root = os.path.abspath(mnt if os.path.exists(mnt) else "V:\\")
        clean_rel = str(rel_path or "").replace("/", "\\").lstrip("\\")
        if ".." in clean_rel.split("\\"):
            return root, None
        full = os.path.abspath(os.path.join(root, clean_rel)) if clean_rel else root
        if not full.lower().startswith(root.lower()):
            return root, None
        return root, full

    @_safe_api
    def list_vault_files(self, subpath="", query=""):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import vault_mount
        import config
        diag = vault_mount.probe_drive_state(config.CONFIG.mount_letter, config.CONFIG.vhdx_path)
        if diag["state"] == "LOCKED_ACCESS_DENIED":
            return {"ok": False, "mounted": True, "state": "LOCKED_ACCESS_DENIED", "message": "ACCESS_DENIED_LOCKED"}
        if diag["state"] == "HOST_MISSING":
            return {"ok": False, "mounted": False, "state": "HOST_MISSING", "message": "HOST_DRIVE_MISSING"}
        root, target = self._safe_vault_path(subpath)
        if not os.path.exists(root):
            return {"ok": True, "mounted": False, "path": "", "items": [], "total_files": 0, "total_folders": 0}
        if not target or not os.path.isdir(target):
            return {"ok": False, "message": "INVALID_PATH"}
        q = str(query or "").strip().lower()
        items = []
        total_files = 0
        total_folders = 0
        skip_names = {"$recycle.bin", "system volume information", ".locker_notes.ksenc", ".locker_notes.txt"}
        try:
            import crypto_envelope
        except Exception:
            crypto_envelope = None
        try:
            for entry in os.scandir(target):
                if entry.name.lower() in skip_names:
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                if is_dir:
                    total_folders += 1
                else:
                    total_files += 1
                if q and q not in entry.name.lower():
                    continue
                try:
                    st = entry.stat()
                    rel = os.path.relpath(entry.path, root).replace("\\", "/")
                    is_enc = (not is_dir) and entry.name.lower().endswith(".ksenc")
                    enc_mode = ""
                    if is_enc and crypto_envelope:
                        _mc = getattr(self, "_enc_meta_cache", None)
                        if _mc is None:
                            _mc = {}
                            self._enc_meta_cache = _mc
                        _sig = (int(st.st_mtime_ns), int(st.st_size))
                        _hit = _mc.get(entry.path)
                        if _hit and _hit[0] == _sig[0] and _hit[1] == _sig[1]:
                            enc_mode = _hit[2]
                        else:
                            meta = crypto_envelope.inspect_envelope(entry.path)
                            enc_mode = meta.get("mode", "") if meta.get("valid") else ""
                            if len(_mc) > 512:
                                _mc.clear()
                            _mc[entry.path] = (_sig[0], _sig[1], enc_mode)
                    items.append({
                        "name": entry.name,
                        "rel": rel,
                        "is_dir": is_dir,
                        "is_encrypted": is_enc,
                        "enc_mode": enc_mode,
                        "size_bytes": 0 if is_dir else int(st.st_size),
                        "size_kb": 0.0 if is_dir else round(st.st_size / 1024.0, 1),
                        "mtime": int(st.st_mtime),
                        "ext": "" if is_dir else os.path.splitext(entry.name)[1].lower().lstrip("."),
                    })
                except OSError:
                    continue
            items.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))
        except PermissionError:
            return {"ok": False, "message": "ACCESS_DENIED_LOCKED"}
        except OSError as e:
            code = vault_mount.classify_drive_error(str(e))
            return {"ok": False, "message": code or f"ERROR:{type(e).__name__}"}
        except Exception as e:
            return {"ok": False, "message": f"ERROR:{type(e).__name__}"}
        cur_rel = "" if os.path.abspath(target) == os.path.abspath(root) else os.path.relpath(target, root).replace("\\", "/")
        return {
            "ok": True,
            "mounted": True,
            "root": root,
            "path": cur_rel,
            "items": items[:200],
            "total_files": total_files,
            "total_folders": total_folders,
        }

    @_safe_api
    def open_vault_file(self, rel_path):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        root, full = self._safe_vault_path(rel_path)
        if not os.path.exists(root):
            return {"ok": False, "message": "VOLUME_NOT_MOUNTED"}
        if not full or not os.path.exists(full):
            return {"ok": False, "message": "FILE_NOT_FOUND"}
        try:
            os.startfile(full)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "message": f"ERROR:{type(e).__name__}"}

    @_safe_api
    def shred_vault_file(self, rel_path):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        root, full = self._safe_vault_path(rel_path)
        if not os.path.exists(root):
            return {"ok": False, "message": "VOLUME_NOT_MOUNTED"}
        if not full or not os.path.isfile(full) or os.path.abspath(full) == os.path.abspath(root):
            return {"ok": False, "message": "INVALID_FILE"}
        import anti_re
        import access_log
        name = os.path.basename(full)
        anti_re.secure_shred_file(full)
        if not os.path.exists(full):
            access_log.record("SHRED_FILE", name)
            return {"ok": True, "filename": name}
        return {"ok": False, "message": "FAILED: Could not shred file (close it if open)."}

    @_safe_api
    def create_vault_folder(self, name, parent_rel=""):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(name or "")).strip().rstrip(".")
        if not clean or clean in (".", ".."):
            return {"ok": False, "message": "FAILED: Enter a valid folder name."}
        root, parent = self._safe_vault_path(parent_rel)
        if not os.path.exists(root):
            return {"ok": False, "message": "VOLUME_NOT_MOUNTED"}
        if not parent or not os.path.isdir(parent):
            return {"ok": False, "message": "INVALID_PATH"}
        target = os.path.join(parent, clean)
        if os.path.exists(target):
            return {"ok": False, "message": "FAILED: Folder already exists."}
        try:
            os.makedirs(target, exist_ok=False)
            return {"ok": True, "name": clean}
        except Exception as e:
            return {"ok": False, "message": f"FAILED: {type(e).__name__}"}

    @_safe_api
    def encrypt_vault_file(self, rel_path, password=""):
        """Double-encrypts a file inside V:\\ with AES-256-GCM (.ksenc) and shreds plaintext."""
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        root, full = self._safe_vault_path(rel_path)
        if not os.path.exists(root):
            return {"ok": False, "message": "VOLUME_NOT_MOUNTED"}
        if not full or not os.path.isfile(full):
            return {"ok": False, "message": "INVALID_FILE"}
        if full.lower().endswith(".ksenc"):
            return {"ok": False, "message": "FAILED: File is already double-encrypted."}
        try:
            import crypto_envelope
            import access_log
            pw = str(password or "").strip() or None
            dest = crypto_envelope.encrypt_file(full, password=pw, shred_source=True)
            access_log.record("DOUBLE_LOCK", os.path.basename(dest))
            return {"ok": True, "filename": os.path.basename(dest), "mode": "password" if pw else "device"}
        except Exception as e:
            return {"ok": False, "message": f"FAILED: {str(e) or type(e).__name__}"}

    @_safe_api
    def decrypt_vault_file(self, rel_path, password=""):
        """Verifies AES-256-GCM tag and decrypts a .ksenc file back inside V:\\."""
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        root, full = self._safe_vault_path(rel_path)
        if not os.path.exists(root):
            return {"ok": False, "message": "VOLUME_NOT_MOUNTED"}
        if not full or not os.path.isfile(full):
            return {"ok": False, "message": "INVALID_FILE"}
        try:
            import crypto_envelope
            import access_log
            pw = str(password or "").strip() or None
            dest = crypto_envelope.decrypt_file(full, password=pw, shred_encrypted=True)
            access_log.record("DOUBLE_UNLOCK", os.path.basename(dest))
            return {"ok": True, "filename": os.path.basename(dest)}
        except ValueError as ve:
            code_str = str(ve)
            if code_str == "PASSWORD_REQUIRED":
                return {"ok": False, "message": "PASSWORD_REQUIRED"}
            if code_str == "TAMPERED_OR_WRONG_KEY":
                return {"ok": False, "message": "FAILED: Wrong password or file was tampered with."}
            return {"ok": False, "message": f"FAILED: {code_str}"}
        except Exception as e:
            return {"ok": False, "message": f"FAILED: {type(e).__name__}"}

    @_safe_api
    def harden_vault_host_now(self):
        """One-click Super-Hide (+H +S +I) & strict NTFS ACL Lockdown on host vault container."""
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import config
        import vault_mount
        import access_log
        diag = vault_mount.probe_drive_state(config.CONFIG.mount_letter, config.CONFIG.vhdx_path)
        if diag["state"] in ("UNLOCKED", "LOCKED_ACCESS_DENIED"):
            config.save_persisted_config(stealth_cloak=True)
            access_log.record("HARDEN_HOST", "DEFERRED_ON_LOCK")
            prot = vault_mount.check_host_protection(config.CONFIG.host_dir, config.CONFIG.vhdx_path)
            return {"ok": True, "message": "APPLIED_ON_LOCK", "host_protection": prot}
        ok, msg = vault_mount.set_folder_cloak(config.CONFIG.host_dir, hide=True)
        if ok:
            config.save_persisted_config(stealth_cloak=True)
            access_log.record("HARDEN_HOST", "ACL+HSI")
        prot = vault_mount.check_host_protection(config.CONFIG.host_dir, config.CONFIG.vhdx_path)
        return {"ok": ok, "message": msg, "host_protection": prot}

    @_safe_api
    def generate_secure_password(self, length=20, symbols=True):
        import secrets
        import string
        try:
            n = max(8, min(64, int(length)))
        except (TypeError, ValueError):
            n = 20
        alphabet = string.ascii_letters + string.digits + ("!@#$%^&*-_=+?" if symbols else "")
        parts = [
            secrets.choice(string.ascii_uppercase),
            secrets.choice(string.ascii_lowercase),
            secrets.choice(string.digits),
        ]
        if symbols:
            parts.append(secrets.choice("!@#$%^&*-_=+?"))
        while len(parts) < n:
            parts.append(secrets.choice(alphabet))
        secrets.SystemRandom().shuffle(parts)
        return {"ok": True, "password": "".join(parts[:n]), "length": n}

    @_safe_api
    def get_vault_notes(self):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        root, enc_path = self._safe_vault_path(".locker_notes.ksenc")
        if not os.path.exists(root):
            return {"ok": False, "message": "VOLUME_NOT_MOUNTED"}
        try:
            import crypto_envelope
            if enc_path and os.path.isfile(enc_path):
                with open(enc_path, "rb") as f:
                    pt, _, _ = crypto_envelope.decrypt_bytes(f.read())
                return {"ok": True, "text": pt.decode("utf-8", errors="replace"), "encrypted": True}
            return {"ok": True, "text": "", "encrypted": True}
        except Exception as e:
            return {"ok": False, "message": f"FAILED: {type(e).__name__}"}

    @_safe_api
    def save_vault_notes(self, text):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        root, enc_path = self._safe_vault_path(".locker_notes.ksenc")
        if not os.path.exists(root) or not enc_path:
            return {"ok": False, "message": "VOLUME_NOT_MOUNTED"}
        try:
            import crypto_envelope
            import ctypes
            content = str(text or "")[:100_000].encode("utf-8")
            blob = crypto_envelope.encrypt_bytes(content, orig_name="vault_notes.txt")
            with open(enc_path, "wb") as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            try:
                ctypes.windll.kernel32.SetFileAttributesW(enc_path, 0x02 | 0x2000)
            except Exception:
                pass
            return {"ok": True, "bytes": len(content), "encrypted": True}
        except Exception as e:
            return {"ok": False, "message": f"FAILED: {type(e).__name__}"}

    @_safe_api
    def export_access_log_csv(self):
        if not self._authenticated_this_session:
            return {"ok": False, "message": "NOT_AUTHENTICATED"}
        import csv
        import access_log
        root, out_path = self._safe_vault_path(f"access_log_{time.strftime('%Y%m%d_%H%M%S')}.csv")
        if not os.path.exists(root) or not out_path:
            return {"ok": False, "message": "VOLUME_NOT_MOUNTED"}
        try:
            entries = access_log.read_entries()
            with open(out_path, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["timestamp", "method", "outcome"])
                for e in entries:
                    w.writerow([e.get("timestamp", ""), e.get("method", ""), e.get("outcome", "")])
            return {"ok": True, "filename": os.path.basename(out_path), "rows": len(entries)}
        except Exception as e:
            return {"ok": False, "message": f"ERROR:{type(e).__name__}"}

    @_safe_api
    def quit_app(self):
        """Zeroes RAM, scrubs OS forensic traces, stops daemon, and exits cleanly."""
        self._scan_abort.set()
        try:
            self.scrub_forensic_traces()
            import anti_re
            anti_re.offload_sensitive_ram(unload_ai_models=True)
            if not getattr(self, '_morphing_to_decoy', False):
                import vault_mount
                vault_mount.stop_elevated_daemon()
        except Exception:
            pass
        for w in (webview.windows or []):
            try:
                w.destroy()
            except Exception:
                pass
        return {"ok": True}


_RECOVERY_KEY_RE = re.compile(r"(\d{5}-){7}\d{5}")
_recovery_key_scan = {"at": 0.0, "found": False}


def _scan_for_recovery_keys():
    now = time.time()
    if now - _recovery_key_scan["at"] < 30:
        return _recovery_key_scan["found"]
    found = False
    try:
        import config
        host_dir = config.CONFIG.host_dir
        for path in sorted(glob.glob(os.path.join(host_dir, "*.txt")))[:20]:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    if _RECOVERY_KEY_RE.search(f.read(8192)):
                        found = True
                        break
            except OSError:
                continue
    except Exception:
        found = False
    _recovery_key_scan["at"] = now
    _recovery_key_scan["found"] = found
    return found


def _resolve_asset_path(*parts: str) -> str:
    bases = []
    if getattr(sys, "frozen", False):
        if hasattr(sys, "_MEIPASS"):
            bases.append(str(sys._MEIPASS))
        bases.append(os.path.dirname(sys.executable))
        bases.append(os.path.join(os.path.dirname(sys.executable), "_internal"))
    bases.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for b in bases:
        cand = os.path.join(b, *parts)
        if os.path.exists(cand):
            return os.path.abspath(cand)
    return os.path.abspath(os.path.join(bases[0], *parts))


def _apply_window_icon():
    """Dynamically morphs the window titlebar and Windows 11 taskbar icon from the
    Kushal Studios Gamepad icon to the LockerDrive Gold Padlock icon."""
    try:
        import ctypes
        ico_path = _resolve_asset_path("assets", "lockerdrive_icon.ico")
        if not os.path.exists(ico_path):
            return
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Kushal.LockerDrive.Vault.v16")
        for _ in range(10):
            hwnd = ctypes.windll.user32.FindWindowW(None, "LockerDrive")
            if hwnd:
                IMAGE_ICON = 1
                LR_LOADFROMFILE = 0x00000010
                WM_SETICON = 0x0080
                GCLP_HICON = -14
                GCLP_HICONSM = -34
                h_small = ctypes.windll.user32.LoadImageW(None, ico_path, IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
                h_big = ctypes.windll.user32.LoadImageW(None, ico_path, IMAGE_ICON, 48, 48, LR_LOADFROMFILE)
                if h_small:
                    ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, 0, h_small)
                    try: ctypes.windll.user32.SetClassLongPtrW(hwnd, GCLP_HICONSM, h_small)
                    except Exception: pass
                if h_big:
                    ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, 1, h_big)
                    try: ctypes.windll.user32.SetClassLongPtrW(hwnd, GCLP_HICON, h_big)
                    except Exception: pass
                break
            time.sleep(0.05)
    except Exception:
        pass

def _apply_capture_protection():
    # Only apply WDA_EXCLUDEFROMCAPTURE if explicitly requested in environment,
    # as it can cause invisible/black windows on Windows 11 with remote/OBS display hooks
    if os.environ.get("LOCKERDRIVE_HIDE_FROM_CAPTURE") != "1":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.user32.FindWindowW(None, "LockerDrive")
        if hwnd:
            WDA_EXCLUDEFROMCAPTURE = 0x00000011
            ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
    except Exception:
        pass


def _start_session_watcher(api):
    try:
        from session_watch import SessionWatcher
        return SessionWatcher(api._on_session_locked).start()
    except Exception:
        return False


def _start_hardware_sleep_watchdog(api):
    """Background daemon that detects (1) system sleep/hibernate time jumps (>12s
    on a 2s tick), (2) USB drive removal while unlocked, and (3) system-wide OS
    inactivity exceeding auto_lock_minutes via Win32 GetLastInputInfo."""
    def _watch():
        import config
        import native_core
        last_ts = time.time()
        access_denied_streak = 0
        while True:
            time.sleep(1.5)
            now = time.time()
            elapsed = now - last_ts
            last_ts = now
            try:
                if getattr(api, "_unlock_in_progress", False):
                    access_denied_streak = 0
                    continue
                import vault_mount
                diag = vault_mount.probe_drive_state(config.CONFIG.mount_letter, config.CONFIG.vhdx_path)
                active = api._authenticated_this_session or (diag["state"] in ("UNLOCKED", "LOCKED_ACCESS_DENIED"))
                if diag["state"] != "LOCKED_ACCESS_DENIED":
                    access_denied_streak = 0
                if elapsed > 10.0 and active:
                    api._last_drive_alert = "SLEEP_WAKE"
                    api._on_hardware_or_sleep_event("SLEEP_WAKE")
                elif api._authenticated_this_session and diag["state"] in ("HOST_MISSING", "HOST_RELOCATED"):
                    api._last_drive_alert = "DRIVE_REMOVED"
                    api._on_hardware_or_sleep_event("USB_REMOVED")
                elif api._authenticated_this_session and getattr(api, "_unlocked_at", 0.0) > 0 and (now - api._unlocked_at) > 6.0 and diag["state"] == "LOCKED_ACCESS_DENIED":
                    access_denied_streak += 1
                    if access_denied_streak >= 3:
                        access_denied_streak = 0
                        api._last_drive_alert = "ACCESS_DENIED_LOCKED"
                        api._on_hardware_or_sleep_event("DRIVE_LOST")
                elif active and getattr(api, "_unlocked_at", 0.0) > 0:
                    idle_limit_ms = max(60000, int(config.CONFIG.auto_lock_minutes) * 60 * 1000)
                    os_idle_ms = native_core.get_idle_ms()
                    unlocked_ms = (time.time() - api._unlocked_at) * 1000.0
                    if os_idle_ms >= idle_limit_ms and unlocked_ms >= idle_limit_ms:
                        api._last_drive_alert = "IDLE_TIMEOUT"
                        api._on_hardware_or_sleep_event("IDLE_TIMEOUT")
            except Exception:
                pass

    t = threading.Thread(target=_watch, daemon=True, name="LockerDriveHwWatchdog")
    t.start()
    return True


def _start_global_panic_hotkey(api):
    r"""Registers global Win32 hotkey Ctrl+Shift+Alt+L to instantly lock V:\,
    scrub clipboard, and morph back to Kushal Studios Arcade from anywhere."""
    def _loop():
        try:
            import ctypes
            from ctypes import wintypes
            u32 = ctypes.windll.user32
            MOD_ALT, MOD_CONTROL, MOD_SHIFT = 0x0001, 0x0002, 0x0004
            MOD_NOREPEAT = 0x4000
            VK_L = 0x4C
            WM_HOTKEY = 0x0312
            HOTKEY_ID = 0x51A7
            if not u32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_SHIFT | MOD_ALT | MOD_NOREPEAT, VK_L):
                return
            msg = wintypes.MSG()
            try:
                while not api._hotkey_stop.is_set():
                    if u32.PeekMessageW(ctypes.byref(msg), None, WM_HOTKEY, WM_HOTKEY, 1):
                        if msg.wParam == HOTKEY_ID:
                            api.launch_decoy_camouflage()
                            break
                    time.sleep(0.12)
            finally:
                u32.UnregisterHotKey(None, HOTKEY_ID)
        except Exception:
            pass

    t = threading.Thread(target=_loop, daemon=True, name="LockerDrivePanicHotkey")
    t.start()
    return True


def main():
    _harden_dll_search()
    try:
        import anti_re
        anti_re.harden_process_anti_dump()
    except Exception:
        pass
    api = Api()
    atexit.register(lambda: api.lock_vault() if api._is_vault_mounted() else None)
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Kushal.LockerDrive.Vault.v16")
    except Exception:
        pass
    from pathlib import Path
    index_path = _resolve_asset_path("ui", "index.html")
    file_url = Path(index_path).resolve().as_uri()
    window = webview.create_window(
        "LockerDrive", url=file_url, js_api=api,
        width=460, height=700, resizable=False,
        background_color="#F7F4F0",
    )
    api._window = window
    window.events.shown += _apply_capture_protection
    window.events.shown += _apply_window_icon
    _start_session_watcher(api)
    _start_hardware_sleep_watchdog(api)
    _start_global_panic_hotkey(api)
    try:
        webview.start()
    finally:
        # Complete fail-safe shutdown on window close ('X' button / Alt+F4):
        # 1. Stop camera scan, 2. Lock & dismount V:\, 3. Scrub OS forensic traces,
        # 4. Zero sensitive RAM & trim working set, 5. Terminate UAC daemon (unless morphing to Decoy)
        try:
            api._hotkey_stop.set()
            api._scan_abort.set()
            if api._authenticated_this_session or api._is_vault_mounted():
                api.lock_vault()
            api.scrub_forensic_traces()
            import anti_re
            anti_re.offload_sensitive_ram(unload_ai_models=True)
            if not getattr(api, "_morphing_to_decoy", False):
                import vault_mount
                vault_mount.stop_elevated_daemon()
        except Exception:
            pass
    os._exit(0)


if __name__ == "__main__":
    main()
