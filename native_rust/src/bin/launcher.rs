#![windows_subsystem = "windows"]

//! ks_launcher.exe -- Instant-startup native Rust launcher for Kushal Studios.
//! Launches the pre-extracted runtime (no 375 MB temp unzip on every click!)
//! and exits immediately for GUI modes so it consumes 0 MB RAM while running.

use std::env;
use std::ffi::OsStr;
use std::os::windows::ffi::OsStrExt;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::ptr;

#[link(name = "user32")]
extern "system" {
    fn MessageBoxW(hwnd: *mut core::ffi::c_void, text: *const u16, caption: *const u16, utype: u32) -> i32;
}

fn to_wide(s: &str) -> Vec<u16> {
    OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
}

fn show_error(msg: &str) {
    let text = to_wide(msg);
    let cap = to_wide("Kushal Studios");
    unsafe { MessageBoxW(ptr::null_mut(), text.as_ptr(), cap.as_ptr(), 0x10); }
}

fn find_core_exe() -> Option<PathBuf> {
    let self_dir = env::current_exe().ok()?.parent()?.to_path_buf();
    let local_app = env::var_os("LOCALAPPDATA").map(PathBuf::from);
    let mut candidates = vec![
        self_dir.join("runtime").join("ks_core.exe"),
        self_dir.join(".rt").join("ks_core.exe"),
    ];
    if let Some(la) = local_app {
        candidates.push(la.join("KushalStudios").join(".rt").join("ks_core.exe"));
    }
    candidates.into_iter().find(|p| p.is_file())
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    let first = args.first().map(|s| s.as_str()).unwrap_or("");
    let wait_mode = matches!(first, "--helper-single" | "--launch-game" | "--enroll-face" | "--start-daemon");

    let Some(core_exe) = find_core_exe() else {
        show_error("Kushal Studios runtime was not found. Please rebuild or reinstall the app.");
        std::process::exit(2);
    };

    let mut cmd = Command::new(&core_exe);
    cmd.args(&args);
    if let Some(parent) = core_exe.parent() {
        cmd.current_dir(parent);
    }
    if env::var_os("KS_DATA_DIR").is_none() {
        if let Some(la) = env::var_os("LOCALAPPDATA") {
            let data_dir = PathBuf::from(la).join("KushalStudios");
            cmd.env("KS_DATA_DIR", data_dir);
        }
    }
    // Never inherit PyInstaller temp or conflicting .NET runtime env vars
    for (k, _) in env::vars_os() {
        let ks = k.to_string_lossy();
        if ks.starts_with("_PYI_") || ks == "_MEIPASS2" || ks.starts_with("PYTHONNET_CORECLR") {
            cmd.env_remove(&k);
        }
    }
    cmd.env("PYINSTALLER_RESET_ENVIRONMENT", "1");
    cmd.env("PYTHONNET_RUNTIME", "netfx");
    cmd.stdin(Stdio::null());
    cmd.stdout(Stdio::null());
    cmd.stderr(Stdio::null());

    match cmd.spawn() {
        Ok(mut child) => {
            if wait_mode {
                let code = child.wait().ok().and_then(|s| s.code()).unwrap_or(1);
                std::process::exit(code);
            }
        }
        Err(e) => {
            show_error(&format!("Could not launch Kushal Studios runtime: {}", e));
            std::process::exit(3);
        }
    }
}
