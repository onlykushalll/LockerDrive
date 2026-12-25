"""
Kushal Studios / LockerDrive v16.0 -- Chameleon Unified Entrypoint

Default behavior (double-clicking 'Kushal Studios.exe' with no arguments):
  -> Requests upfront UAC daemon -> launches Kushal Studios v3.0 (Gamepad Icon)
  -> Entering the configured Studio AI trigger morphs into LockerDrive Vault Mode (Gold Padlock Icon)
"""
import sys
import os
import time

# Prevent 'RuntimeError: lost sys.stdin' in --windowed PyInstaller builds
if sys.stdin is None:
    try:
        sys.stdin = open(os.devnull, "r", encoding="utf-8", errors="ignore")
    except Exception:
        pass
if sys.stdout is None:
    try:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="ignore")
    except Exception:
        pass
if sys.stderr is None:
    try:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="ignore")
    except Exception:
        pass


def _get_bundle_root() -> str:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return str(sys._MEIPASS)
    return os.path.dirname(os.path.abspath(__file__))


_DLL_DIR_HANDLES = []


def _to_long_path(path: str) -> str:
    """Expands Windows 8.3 short paths (e.g. DEFAUL~1.L-H) to canonical long paths."""
    if not path or os.name != "nt":
        return path
    try:
        import ctypes
        buf_len = ctypes.windll.kernel32.GetLongPathNameW(path, None, 0)
        if buf_len > 0:
            buf = ctypes.create_unicode_buffer(buf_len + 1)
            res = ctypes.windll.kernel32.GetLongPathNameW(path, buf, buf_len + 1)
            if res > 0:
                return buf.value
    except Exception:
        pass
    return path


def _prepare_frozen_runtime_paths():
    """Ensures canonical long paths and DLL directories for pythonnet/clr_loader/WebView2."""
    if not getattr(sys, "frozen", False):
        return
    # Avoid pythonnet falling back to missing coreclr on Windows
    os.environ.setdefault("PYTHONNET_RUNTIME", "netfx")
    for _k in list(os.environ.keys()):
        if _k.startswith("PYTHONNET_CORECLR"):
            os.environ.pop(_k, None)
    base = _to_long_path(str(getattr(sys, "_MEIPASS", "")))
    if not base or not os.path.isdir(base):
        return
    try:
        sys._MEIPASS = base  # keep frozen base canonical for clr_loader/cffi
    except Exception:
        pass
    for sub in (
        base,
        os.path.join(base, "clr_loader", "ffi", "dlls", "amd64"),
        os.path.join(base, "pythonnet", "runtime"),
        os.path.join(base, "webview", "lib"),
        os.path.join(base, "webview", "lib", "runtimes", "win-x64", "native"),
        os.path.join(base, "onnxruntime", "capi"),
    ):
        if os.path.isdir(sub):
            try:
                _DLL_DIR_HANDLES.append(os.add_dll_directory(sub))
            except OSError:
                pass


def _log_startup_error(tag: str, exc: BaseException):
    try:
        import traceback
        data_dir = os.environ.get("KS_DATA_DIR") or os.path.join(
            os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local"),
            "KushalStudios",
        )
        os.makedirs(data_dir, exist_ok=True)
        log_path = os.path.join(data_dir, "startup_error.log")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {tag}: {type(exc).__name__}: {exc}\n")
            f.write(traceback.format_exc())
    except Exception:
        pass


_prepare_frozen_runtime_paths()
HERE = _to_long_path(_get_bundle_root())
for _p in (HERE, os.path.join(HERE, "engine"), os.path.join(HERE, "ui"), os.path.join(HERE, "FaceRecog-Engine")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _ensure_uac_upfront(reuse: bool = False):
    """Requests the UAC prompt FIRST and waits until the elevated daemon is ready
    before any GUI window opens, so unlock/lock/auto-lock never prompt later."""
    try:
        import vault_mount
        vault_mount.ensure_elevated_daemon(timeout_s=30.0, force_restart=(not reuse))
    except Exception:
        pass


def _normalize_argv(raw_args: list[str]) -> list[str]:
    """Normalizes argv whether invoked via python script.py or frozen Kushal Studios.exe."""
    args = list(raw_args)
    if not args:
        return args
    first_low = args[0].lower().replace("\\", "/")
    if first_low.endswith("_elevated_helper.py"):
        args.pop(0)
        if args and args[0] != "--daemon":
            args.insert(0, "--helper-single")
    elif first_low.endswith("launch_game.py"):
        args[0] = "--launch-game"
    elif first_low.endswith("app.py"):
        args[0] = "--gui"
    elif first_low.endswith(("decoy_app.py", "main.py")):
        args.pop(0)
    return args


def _launch_decoy_studio(reuse_daemon: bool = False):
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Kushal.Studios.Arcade.v16")
    except Exception:
        pass
    _ensure_uac_upfront(reuse=reuse_daemon)
    from ui.decoy_app import DecoyApp
    app = DecoyApp()
    app.mainloop()


def _launch_vault_gui(reuse_daemon: bool = False):
    try:
        import anti_re
        if anti_re.is_debugger_or_re_attached():
            anti_re.offload_sensitive_ram(unload_ai_models=True)
            return
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Kushal.LockerDrive.Vault.v16")
    except Exception:
        pass
    _ensure_uac_upfront(reuse=reuse_daemon)
    try:
        from ui.app import main as gui_main
        gui_main()
    except Exception as exc:
        _log_startup_error("VAULT_GUI", exc)
        raise


def main():
    if getattr(sys, "frozen", False) and not os.environ.get("KS_DATA_DIR"):
        _local_base = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
        os.environ["KS_DATA_DIR"] = os.path.join(_local_base, "KushalStudios")
    try:
        import anti_re
        anti_re.harden_process_anti_dump()
    except Exception:
        pass

    args = _normalize_argv(sys.argv[1:])
    arg = args[0] if args else ""
    reuse_daemon = "--reuse-daemon" in args

    # 1. Background Elevated UAC Daemon mode
    if arg == "--daemon" and len(args) >= 2:
        import _elevated_helper
        tok = args[2] if len(args) > 2 else None
        try:
            ppid = int(args[3]) if len(args) > 3 else 0
        except (TypeError, ValueError):
            ppid = 0
        _elevated_helper.run_daemon(args[1], explicit_token=tok, parent_pid=ppid)
        return

    # 2. Single-shot Elevated Helper fallback mode
    if arg == "--helper-single" and len(args) >= 4:
        import _elevated_helper
        act, rpath, nonce = args[1], args[2], args[3]
        if act == "unlock":
            res = _elevated_helper.do_unlock()
        elif act == "lock":
            res = _elevated_helper.do_lock()
        else:
            res = f"FAILED: unknown action {act!r}"
        try:
            with open(rpath, "w", encoding="utf-8") as f:
                f.write(f"{nonce}|{res}")
        except OSError:
            pass
        return

    # 3. Subprocess Pygame Arcade launcher mode
    if arg == "--launch-game" and len(args) >= 2:
        from ui.games import GAMES
        try:
            idx = int(args[1])
        except (TypeError, ValueError):
            return
        if 0 <= idx < len(GAMES):
            import pygame
            pygame.init()
            GAMES[idx]["func"]()
            pygame.display.quit()
            pygame.quit()
        return

    if arg == "--start-daemon":
        import vault_mount
        ok = vault_mount.ensure_elevated_daemon(timeout_s=30.0, force_restart=True)
        print("UAC Daemon:", "ACTIVE" if ok else "DECLINED")
        return

    # 4. Vault GUI mode (launched when Studio AI trigger matches commitment or via --gui)
    if arg in ("--gui", "--vault"):
        _launch_vault_gui(reuse_daemon=reuse_daemon)
        return

    # 5. CLI Face Enrollment mode
    if arg == "--enroll-face":
        import face_auth
        ok, msg = face_auth.enroll()
        print(f"\nEnrollment: {msg}")
        return

    # 6. Default mode (no args or --decoy): Launch Kushal Studios Decoy Hub!
    #    Double-clicking 'Kushal Studios.exe' ALWAYS opens Kushal Studios and never touches sys.stdin.
    _launch_decoy_studio(reuse_daemon=reuse_daemon)


if __name__ == "__main__":
    main()
