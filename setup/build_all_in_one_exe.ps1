<#
build_all_in_one_exe.ps1 -- Instant-Launch Hybrid Rust + Pre-Extracted Runtime Build
  1. dist\Kushal Studios.exe  (tiny ~233 KB native Rust launcher with icon & version info)
  2. %LOCALAPPDATA%\KushalStudios\.rt\ks_core.exe + _internal\ (hidden pre-extracted runtime)
  Eliminates 375 MB --onefile temp extraction on every click & eliminates _MEI race crashes!
#>
$ErrorActionPreference = "Continue"
$Root = Split-Path $PSScriptRoot -Parent
Set-Location $Root

# 1. Stop any running instance
Get-Process -Name "Kushal Studios", "ks_core", "LockerDrive" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
python -c "import sys; sys.path.insert(0, 'engine'); import vault_mount; vault_mount.stop_elevated_daemon()" 2>$null

# 2. Ensure Rust binaries exist
$RustDll = Join-Path $Root "native_rust\target\release\locker_core.dll"
$RustLauncher = Join-Path $Root "native_rust\target\release\ks_launcher.exe"
if (-not (Test-Path $RustDll) -or -not (Test-Path $RustLauncher)) {
    Push-Location (Join-Path $Root "native_rust")
    cargo build --release
    if ($LASTEXITCODE -ne 0) { Pop-Location; exit $LASTEXITCODE }
    Pop-Location
}
Copy-Item -Force $RustDll (Join-Path $Root "engine\locker_core.dll")

# 3. Build PyInstaller --onedir ks_core
if (Test-Path "build") { Remove-Item -Recurse -Force "build" -ErrorAction SilentlyContinue }
if (Test-Path "dist\ks_core") { Remove-Item -Recurse -Force "dist\ks_core" -ErrorAction SilentlyContinue }
python -OO -m PyInstaller --noconfirm --clean "Kushal Studios.spec"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# 4. Deploy hidden pre-extracted runtime to %LOCALAPPDATA%\KushalStudios\.rt
$RtDir = Join-Path $env:LOCALAPPDATA "KushalStudios\.rt"
if (Test-Path $RtDir) {
    attrib -h -s $RtDir 2>$null
    Remove-Item -Recurse -Force $RtDir -ErrorAction SilentlyContinue
}
New-Item -ItemType Directory -Force -Path (Split-Path $RtDir -Parent) | Out-Null
Move-Item -Force (Join-Path $Root "dist\ks_core") $RtDir
attrib +h $RtDir 2>$null

# 5. Place native Rust launcher at dist\Kushal Studios.exe
New-Item -ItemType Directory -Force -Path (Join-Path $Root "dist") | Out-Null
Copy-Item -Force $RustLauncher (Join-Path $Root "dist\Kushal Studios.exe")

# 6. Cleanup build scratch
Remove-Item -Recurse -Force "build" -ErrorAction SilentlyContinue
Write-Host "[SUCCESS] Built Instant-Launch Rust Hybrid: dist\Kushal Studios.exe + hidden .rt\ks_core.exe"
