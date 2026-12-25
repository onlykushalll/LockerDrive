use std::env;
use std::path::PathBuf;
use std::process::Command;

fn main() {
    if env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }
    let manifest = PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap());
    let ico = manifest.parent().unwrap().join("assets").join("kushal_studios_icon.ico");
    let out_dir = PathBuf::from(env::var("OUT_DIR").unwrap());
    let rc_file = out_dir.join("ks_launcher.rc");
    let res_file = out_dir.join("ks_launcher.res");

    if !ico.is_file() {
        return;
    }
    let ico_escaped = ico.to_string_lossy().replace('\\', "\\\\");
    let rc_content = format!(
        "1 ICON \"{}\"\n\
1 VERSIONINFO\n\
FILEVERSION 4,0,0,0\n\
PRODUCTVERSION 4,0,0,0\n\
FILEOS 0x00040004\n\
FILETYPE 0x00000001\n\
BEGIN\n\
  BLOCK \"StringFileInfo\"\n\
  BEGIN\n\
    BLOCK \"040904B0\"\n\
    BEGIN\n\
      VALUE \"CompanyName\", \"Kushal Studios\"\n\
      VALUE \"FileDescription\", \"Kushal Studios\"\n\
      VALUE \"FileVersion\", \"4.0.0.0\"\n\
      VALUE \"InternalName\", \"Kushal Studios\"\n\
      VALUE \"OriginalFilename\", \"Kushal Studios.exe\"\n\
      VALUE \"ProductName\", \"Kushal Studios\"\n\
      VALUE \"ProductVersion\", \"4.0.0.0\"\n\
    END\n\
  END\n\
  BLOCK \"VarFileInfo\"\n\
  BEGIN\n\
    VALUE \"Translation\", 0x0409, 1200\n\
  END\n\
END\n",
        ico_escaped
    );
    std::fs::write(&rc_file, rc_content).unwrap();

    // Locate latest x64 rc.exe
    let kits = PathBuf::from(r"C:\Program Files (x86)\Windows Kits\10\bin");
    let mut best_rc: Option<PathBuf> = None;
    if let Ok(entries) = std::fs::read_dir(&kits) {
        let mut versions: Vec<_> = entries.filter_map(|e| e.ok()).map(|e| e.path()).collect();
        versions.sort();
        for v in versions.into_iter().rev() {
            let cand = v.join("x64").join("rc.exe");
            if cand.is_file() {
                best_rc = Some(cand);
                break;
            }
        }
    }
    let Some(rc_exe) = best_rc else { return; };
    let status = Command::new(rc_exe)
        .args(["/nologo", "/fo"])
        .arg(&res_file)
        .arg(&rc_file)
        .status()
        .expect("rc.exe failed");
    if status.success() && res_file.is_file() {
        println!("cargo:rustc-link-arg-bin=ks_launcher={}", res_file.display());
    }
    println!("cargo:rerun-if-changed={}", ico.display());
}
