"""
_elevated_helper.py -- Scoped Administrator worker & One-Time Upfront UAC Daemon.

Supports two execution modes:
  1. Single-shot mode (backward-compatible with all red-team tests):
       python _elevated_helper.py <unlock|lock> <result_path> <nonce>
  2. Persistent Session Daemon mode (zero repeated UAC prompts):
       python _elevated_helper.py --daemon <ipc_dir> [session_token] [parent_pid]
"""
import sys
import os
import json
import time
import base64
import ctypes
import subprocess

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="ignore")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="ignore")

sys.path.insert(0, os.path.dirname(__file__))
import vault_secret

try:
    from config import CONFIG, load_persisted_config
    VHDX_PATH = CONFIG.vhdx_path
    DRIVE_LETTER = CONFIG.mount_letter
except Exception:
    VHDX_PATH = r"E:\LockerDrive\lockerdrive.vhdx"
    DRIVE_LETTER = "V"


def _ps_quote(val: str) -> str:
    return str(val).replace("'", "''")


def _sanitize_sid(sid: str) -> str:
    import re
    s = str(sid or "").strip()
    return s if re.fullmatch(r"S-1-[0-9]+(?:-[0-9]+)+", s) else ""


def _log_diag(msg: str) -> None:
    r"""Appends non-secret diagnostic telemetry to %LOCALAPPDATA%\LockerDrive\drive_diag.log."""
    try:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
        d = os.path.join(base, "LockerDrive")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "drive_diag.log")
        if os.path.exists(p) and os.path.getsize(p) > 65536:
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    tail = f.read()[-32768:]
                with open(p, "w", encoding="utf-8") as f:
                    f.write(tail)
            except OSError:
                pass
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        line = str(msg).replace("\r", " ").replace("\n", " ")[:400]
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"{ts} | {line}\n")
    except Exception:
        pass


def do_repair_root_access(drive_letter: str | None = None, user_sid: str = "") -> str:
    """Diagnoses and (non-recursively) repairs NTFS root ACL on the unlocked BitLocker
    volume if Medium-IL user/Explorer gets WinError 5 (Access is denied)."""
    letter = (drive_letter or DRIVE_LETTER).rstrip(r":\/").upper()
    sid = _sanitize_sid(user_sid)
    sid_ps = _ps_quote(sid)
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"$root = '{letter}:\\'; "
        "$ls = 'Unlocked'; $ps = ''; $vs = ''; "
        "try { $null = Get-Acl -LiteralPath $root -ErrorAction Stop } catch { "
        f"  $bl = Get-BitLockerVolume -MountPoint '{letter}:' -ErrorAction SilentlyContinue; "
        "  if (-not $bl) { Write-Output 'FAILED: NO_BITLOCKER_VOL'; exit }; "
        "  $ls = [string]$bl.LockStatus; "
        "  $ps = [string]$bl.ProtectionStatus; "
        "  $vs = [string]$bl.VolumeStatus; "
        "  if ($ls -ne 'Unlocked') { Write-Output \"FAILED: ACCESS_DENIED_LOCKED (LockStatus=$ls)\"; exit } "
        "}; "
        "$targetSids = @('S-1-1-0', 'S-1-5-11', 'S-1-5-32-545'); "
        f"if ('{sid_ps}' -ne '') {{ $targetSids += '{sid_ps}' }}; "
        "$changed = $false; "
        "$hasUserRead = $false; "
        "$removedDeny = 0; "
        "$aclInfo = ''; "
        "try { "
        "  $acl = Get-Acl -LiteralPath $root -ErrorAction Stop; "
        "  $ownerSid = ''; "
        "  try { $ownerSid = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value } catch {}; "
        "  $rulesSummary = @(); "
        "  $toRemove = @(); "
        "  foreach ($r in $acl.Access) { "
        "    $rs = ''; "
        "    try { $rs = $r.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } catch { $rs = [string]$r.IdentityReference }; "
        "    $rights = [int]$r.FileSystemRights; "
        "    $rulesSummary += ($rs + ':' + $r.AccessControlType + ':' + $rights); "
        "    if ($r.AccessControlType -eq 'Deny' -and ($targetSids -contains $rs)) { "
        "      $toRemove += $r "
        f"    }} elseif ($r.AccessControlType -eq 'Allow' -and ($rs -in @('S-1-1-0','S-1-5-11','S-1-5-32-545') -or ('{sid_ps}' -ne '' -and $rs -eq '{sid_ps}'))) {{ "
        "      if (($rights -band 0x1) -ne 0 -or ($rights -band 0x10000000) -ne 0 -or ($rights -band 0x80000000) -ne 0 -or ($rights -band 0x120089) -eq 0x120089 -or ($rights -band 0x1F01FF) -eq 0x1F01FF) { "
        "        $hasUserRead = $true "
        "      } "
        "    } "
        "  }; "
        "  $aclInfo = ($rulesSummary -join ';'); "
        "  foreach ($d in $toRemove) { "
        "    try { if ($acl.RemoveAccessRuleSpecific($d)) { $removedDeny++; $changed = $true } } catch {} "
        "  }; "
        "  if ($removedDeny -gt 0) { Set-Acl -LiteralPath $root -AclObject $acl -ErrorAction Stop }; "
        "} catch { "
        "  Write-Output \"DIAG: ACL_READ_ERR=$_\"; exit "
        "}; "
        "if (-not $hasUserRead) { "
        f"  $grantSid = if ('{sid_ps}' -ne '') {{ '*{sid_ps}' }} else {{ '*S-1-5-11' }}; "
        "  $outIc = & icacls.exe $root /grant \"${grantSid}:(OI)(CI)(F)\" 2>&1; "
        "  $ec = $LASTEXITCODE; "
        "  if ($ec -eq 0) { $changed = $true; Write-Output \"REPAIRED: ls=$ls removedDeny=$removedDeny granted=$grantSid prev=[$aclInfo]\" } "
        "  else { Write-Output \"FAILED: ICACLS_ROOT_EC=$ec ls=$ls out=($outIc) prev=[$aclInfo]\" } "
        "} elseif ($changed) { "
        "  Write-Output \"REPAIRED: ls=$ls removedDeny=$removedDeny prev=[$aclInfo]\" "
        "} else { "
        "  Write-Output \"ALREADY_OK: ls=$ls ps=$ps vs=$vs owner=$ownerSid rules=[$aclInfo]\" "
        "}"
    )
    out = _run_ps(script, timeout=20)
    _log_diag(f"repair_root({letter}:): {out}")
    if out.startswith("REPAIRED"):
        return "REPAIRED"
    if out.startswith("ALREADY_OK"):
        return "ALREADY_OK"
    return out


def _shred_file(path: str) -> None:
    try:
        import anti_re
        anti_re.secure_shred_file(path)
    except Exception:
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass


def _run_ps(script: str, stdin_data: str | None = None, timeout: int = 35) -> str:
    r = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        input=stdin_data,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return r.stdout.strip() or r.stderr.strip()


def _resolve_vhdx_path(vhdx_path: str, exclude_letter: str = "V") -> str:
    """Finds the VHDX even if a removable/external drive shifted letters (e.g. E: -> F:)."""
    if vhdx_path and os.path.isfile(vhdx_path):
        return vhdx_path
    try:
        import vault_mount
        alt = vault_mount.find_relocated_vhdx(vhdx_path, exclude_letter=exclude_letter)
        if alt:
            return alt
    except Exception:
        pass
    return vhdx_path


def _reapply_vhdx_lockdown(vhdx_q: str, host_dir_q: str, cloak: bool = True) -> None:
    if not cloak or not vhdx_q:
        return
    script = (
        f"if (Test-Path -LiteralPath '{vhdx_q}') {{ "
        f"  try {{ attrib.exe -h -s '{host_dir_q}\\*.txt' }} catch {{}}; "
        f"  try {{ attrib.exe -h -s '{host_dir_q}\\*.pkl' }} catch {{}}; "
        f"  try {{ attrib.exe +h +s +i '{host_dir_q}' }} catch {{}}; "
        f"  try {{ attrib.exe +h +s +i '{vhdx_q}' }} catch {{}}; "
        f"  try {{ icacls.exe '{vhdx_q}' /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' | Out-Null }} catch {{}} "
        f"}}"
    )
    _run_ps(script)


def do_unlock(vhdx_path: str | None = None, drive_letter: str | None = None, open_explorer_window: bool = True, user_sid: str = "") -> str:
    raw_vhdx = vhdx_path or VHDX_PATH
    letter = (drive_letter or DRIVE_LETTER).rstrip(r":\/").upper()
    vhdx = _resolve_vhdx_path(raw_vhdx, exclude_letter=letter)
    host_root = os.path.splitdrive(os.path.abspath(vhdx))[0] + "\\"
    if not host_root or not os.path.exists(host_root) or not os.path.isfile(vhdx):
        return "FAILED: HOST_DRIVE_MISSING"

    password = vault_secret.load_secret()
    if password is None:
        return "FAILED: NO_SECRET_REGISTERED"
    b64 = base64.b64encode(password.encode("utf-8")).decode("ascii")
    vhdx_q = _ps_quote(vhdx)
    host_root_q = _ps_quote(host_root)
    host_dir_q = _ps_quote(os.path.dirname(vhdx))
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$plain = $null; $sec = $null; $b64 = [Console]::In.ReadLine(); "
        "try { "
        f"  if (-not (Test-Path -LiteralPath '{host_root_q}') -or -not (Test-Path -LiteralPath '{vhdx_q}')) {{ Write-Output 'FAILED: HOST_DRIVE_MISSING'; exit }}; "
        f"  try {{ attrib.exe -h -s -r '{vhdx_q}' }} catch {{}}; "
        f"  try {{ $icr = & icacls.exe '{vhdx_q}' /reset 2>&1; $icec = $LASTEXITCODE; if ($icec -ne 0) {{ Write-Output \"WARN_ICACLS_RESET=$icec\" }} }} catch {{}}; "
        f"  $img = Get-DiskImage -ImagePath '{vhdx_q}' -ErrorAction SilentlyContinue; "
        f"  if (-not $img -or -not $img.Attached) {{ "
        f"    try {{ Mount-DiskImage -ImagePath '{vhdx_q}' -ErrorAction Stop | Out-Null }} "
        f"    catch {{ "
        f"      if (-not (Test-Path -LiteralPath '{host_root_q}')) {{ Write-Output 'FAILED: DRIVE_REMOVED_MID_UNLOCK'; exit }}; "
        f"      Start-Sleep -Milliseconds 350; "
        f"      Mount-DiskImage -ImagePath '{vhdx_q}' -ErrorAction Stop | Out-Null "
        f"    }}; "
        f"    $img = Get-DiskImage -ImagePath '{vhdx_q}' -ErrorAction SilentlyContinue "
        f"  }}; "
        f"  if ($img -and $null -ne $img.Number) {{ "
        f"    $part = Get-Partition -DiskNumber $img.Number -ErrorAction SilentlyContinue | Where-Object {{ $_.Type -ne 'Reserved' -and $_.Size -gt 10MB }} | Select-Object -First 1; "
        f"    if ($part -and $part.DriveLetter -ne '{letter}') {{ Set-Partition -DiskNumber $img.Number -PartitionNumber $part.PartitionNumber -NewDriveLetter '{letter}' -ErrorAction SilentlyContinue }} "
        f"  }}; "
        f"  $alreadyOpen = $false; "
        f"  try {{ $null = [IO.Directory]::GetFileSystemEntries('{letter}:\\'); $alreadyOpen = $true }} catch {{}}; "
        f"  if (-not $alreadyOpen) {{ "
        f"    $mountedLetter = $false; "
        f"    for ($w = 0; $w -lt 60; $w++) {{ "
        f"      if (-not (Test-Path -LiteralPath '{host_root_q}')) {{ Write-Output 'FAILED: DRIVE_REMOVED_MID_UNLOCK'; exit }}; "
        f"      $mask = [IO.Directory]::GetLogicalDrives(); "
        f"      if ($mask -contains '{letter}:\\') {{ $mountedLetter = $true; break }}; "
        f"      Start-Sleep -Milliseconds 80 "
        f"    }}; "
        f"    if (-not $mountedLetter) {{ "
        f"      Dismount-DiskImage -ImagePath '{vhdx_q}' -ErrorAction SilentlyContinue | Out-Null; "
        f"      Write-Output 'FAILED: BITLOCKER_NOT_READY'; exit "
        f"    }}; "
        "    $plain = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64)); "
        "    $sec = ConvertTo-SecureString -AsPlainText -Force -String $plain; "
        f"    try {{ "
        f"      Unlock-BitLocker -MountPoint '{letter}:' -Password $sec -ErrorAction Stop | Out-Null "
        f"    }} catch {{ "
        f"      $emsg = [string]$_; "
        f"      if ($emsg -notmatch 'already unlocked|0x80310002') {{ throw }} "
        f"    }} "
        f"  }}; "
        f"  $okAccess = $false; "
        f"  for ($k = 0; $k -lt 40; $k++) {{ "
        f"    if (-not (Test-Path -LiteralPath '{host_root_q}')) {{ Write-Output 'FAILED: DRIVE_REMOVED_MID_UNLOCK'; exit }}; "
        f"    try {{ "
        f"      $null = [IO.Directory]::GetFileSystemEntries('{letter}:\\'); "
        f"      $okAccess = $true; break "
        f"    }} catch {{ Start-Sleep -Milliseconds 120 }} "
        f"  }}; "
        f"  if (-not $okAccess) {{ Write-Output 'FAILED: ACCESS_DENIED_LOCKED'; exit }}; "
        f"  Write-Output 'SUCCESS' "
        "} catch { "
        f"  if (-not (Test-Path -LiteralPath '{host_root_q}')) {{ Write-Output 'FAILED: DRIVE_REMOVED_MID_UNLOCK' }} "
        "  else { Write-Output \"FAILED: $_\" } "
        "} "
        "finally { $plain = $null; $b64 = $null; if ($sec) { $sec.Dispose(); $sec = $null } }"
    )
    output = _run_ps(script, stdin_data=b64 + "\n", timeout=45)
    if not output.endswith("SUCCESS"):
        _run_ps(
            f"try {{ Lock-BitLocker -MountPoint '{letter}:' -ForceDismount -ErrorAction SilentlyContinue | Out-Null }} catch {{}}; "
            f"try {{ Dismount-DiskImage -ImagePath '{vhdx_q}' -ErrorAction SilentlyContinue | Out-Null }} catch {{}}"
        )
        _reapply_vhdx_lockdown(vhdx_q, host_dir_q, cloak=True)
        return output
    _log_diag(f"unlock({letter}:): {output}")
    if open_explorer_window:
        try:
            with os.scandir(f"{letter}:\\") as it:
                next(it, None)
            subprocess.Popen(["explorer.exe", f"{letter}:\\"])
        except OSError:
            pass
    return "SUCCESS"


def do_lock(vhdx_path: str | None = None, drive_letter: str | None = None, cloak: bool = True) -> str:
    raw_vhdx = vhdx_path or VHDX_PATH
    letter = (drive_letter or DRIVE_LETTER).rstrip(r":\/").upper()
    vhdx = _resolve_vhdx_path(raw_vhdx, exclude_letter=letter)
    vhdx_q = _ps_quote(vhdx)
    host_dir = os.path.dirname(vhdx)
    host_dir_q = _ps_quote(host_dir)
    cloak_cmd = (
        f"if (Test-Path -LiteralPath '{vhdx_q}') {{ "
        f"  try {{ attrib.exe -h -s '{host_dir_q}\\*.txt' }} catch {{}}; "
        f"  try {{ attrib.exe -h -s '{host_dir_q}\\*.pkl' }} catch {{}}; "
        f"  try {{ attrib.exe +h +s +i '{host_dir_q}' }} catch {{}}; "
        f"  try {{ attrib.exe +h +s +i '{vhdx_q}' }} catch {{}}; "
        f"  try {{ icacls.exe '{vhdx_q}' /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' | Out-Null }} catch {{}} "
        f"}}; "
        if (cloak and host_dir_q) else ""
    )
    # Never rely on Test-Path 'V:\' alone (throws Access Denied when BitLocker is mounted & Locked!).
    combined_script = (
        "$ErrorActionPreference = 'Stop'; "
        "$lockedOk = $true; "
        f"for ($attempt = 0; $attempt -lt 2; $attempt++) {{ "
        f"  $drvList = [IO.Directory]::GetLogicalDrives(); "
        f"  if ($drvList -contains '{letter}:\\') {{ "
        f"    try {{ Lock-BitLocker -MountPoint '{letter}:' -ForceDismount -ErrorAction Stop | Out-Null; $lockedOk = $true }} "
        f"    catch {{ "
        f"      $emsg = [string]$_; "
        f"      if ($emsg -match 'already locked|not found|cannot find|0x80310000') {{ $lockedOk = $true }} "
        f"      elseif ($attempt -eq 0) {{ Start-Sleep -Milliseconds 400; $lockedOk = $false }} "
        f"      else {{ "
        f"        $bl2 = Get-BitLockerVolume -MountPoint '{letter}:' -ErrorAction SilentlyContinue; "
        f"        if (-not $bl2 -or $bl2.LockStatus -eq 'Locked') {{ $lockedOk = $true }} "
        f"        else {{ Write-Output \"FAILED: $_\"; exit }} "
        f"      }} "
        f"    }} "
        f"  }} else {{ $lockedOk = $true }}; "
        f"  try {{ "
        f"    $img = Get-DiskImage -ImagePath '{vhdx_q}' -ErrorAction SilentlyContinue; "
        f"    if ($img -and $img.Attached) {{ Dismount-DiskImage -ImagePath '{vhdx_q}' -ErrorAction SilentlyContinue | Out-Null }} "
        f"  }} catch {{}}; "
        f"  if ($lockedOk) {{ break }} "
        f"}}; "
        f"if (Test-Path -LiteralPath '{vhdx_q}') {{ try {{ attrib.exe +h +s '{vhdx_q}' }} catch {{}} }}; "
        f"{cloak_cmd}"
        "Write-Output 'SUCCESS'"
    )
    lock_result = _run_ps(combined_script, timeout=45)
    return "SUCCESS" if lock_result.endswith("SUCCESS") else lock_result


def do_cloak(host_dir: str, hide: bool = True) -> str:
    hd_q = _ps_quote(host_dir)
    vhdx_q = _ps_quote(os.path.join(host_dir, "lockerdrive.vhdx"))
    if hide:
        script = (
            f"try {{ attrib.exe -h -s '{hd_q}\\*.txt'; attrib.exe -h -s '{hd_q}\\*.pkl'; "
            f"attrib.exe +h +s +i '{hd_q}'; "
            f"if (Test-Path -LiteralPath '{vhdx_q}') {{ "
            f"  attrib.exe +h +s +i '{vhdx_q}'; "
            f"  icacls.exe '{vhdx_q}' /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' | Out-Null "
            f"}} }} catch {{}}"
        )
    else:
        script = (
            f"try {{ "
            f"if (Test-Path -LiteralPath '{vhdx_q}') {{ "
            f"  icacls.exe '{vhdx_q}' /reset | Out-Null; "
            f"  attrib.exe -h -s '{vhdx_q}' "
            f"}}; "
            f"attrib.exe -h -s '{hd_q}\\*.txt'; attrib.exe -h -s '{hd_q}\\*.pkl'; "
            f"attrib.exe -h -s '{hd_q}' "
            f"}} catch {{}}"
        )
    _run_ps(script)
    return "SUCCESS"


def do_provision_volume(vhdx_path: str, size_gb: int, drive_letter: str, password: str) -> str:
    if os.path.exists(vhdx_path):
        return "FAILED: VHDX_ALREADY_EXISTS"
    size_mb = max(1024, int(size_gb) * 1024)
    letter = drive_letter.rstrip(r":\/").upper()
    os.makedirs(os.path.dirname(vhdx_path), exist_ok=True)

    dp_script = (
        f'create vdisk file="{vhdx_path}" maximum={size_mb} type=expandable\n'
        f'select vdisk file="{vhdx_path}"\n'
        f'attach vdisk\n'
        f'create partition primary\n'
        f'format fs=ntfs quick label="LockerDrive"\n'
        f'assign letter={letter}\n'
    )
    import tempfile
    fd, dp_path = tempfile.mkstemp(suffix=".txt", prefix="ld_dp_")
    os.close(fd)
    try:
        with open(dp_path, "w", encoding="ascii") as f:
            f.write(dp_script)
        subprocess.run(["diskpart", "/s", dp_path], capture_output=True, timeout=60, creationflags=0x08000000)
    finally:
        try:
            os.remove(dp_path)
        except OSError:
            pass

    time.sleep(1.5)
    if not os.path.exists(f"{letter}:\\"):
        return "FAILED: DISKPART_MOUNT_FAILED"

    b64 = base64.b64encode(password.encode("utf-8")).decode("ascii")
    vhdx_q = _ps_quote(vhdx_path)
    ps = (
        "$ErrorActionPreference = 'Stop'; "
        "$b64 = [Console]::In.ReadLine(); "
        "$plain = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64)); "
        "$sec = ConvertTo-SecureString -AsPlainText -Force -String $plain; "
        "try { "
        f"Enable-BitLocker -MountPoint '{letter}:' -EncryptionMethod XtsAes256 -PasswordProtector -Password $sec -UsedSpaceOnly -SkipHardwareTest | Out-Null; "
        f"Add-BitLockerKeyProtector -MountPoint '{letter}:' -RecoveryPasswordProtector | Out-Null; "
        f"$vol = Get-BitLockerVolume -MountPoint '{letter}:'; "
        "$rk = ($vol.KeyProtector | Where-Object { $_.KeyProtectorType -eq 'RecoveryPassword' }).RecoveryPassword; "
        f"Lock-BitLocker -MountPoint '{letter}:' -ForceDismount | Out-Null; "
        f"Dismount-DiskImage -ImagePath '{vhdx_q}' -ErrorAction SilentlyContinue | Out-Null; "
        f"attrib.exe +h +s '{vhdx_q}'; "
        "Write-Output \"SUCCESS:$rk\" "
        "} catch { Write-Output \"FAILED: $_\" } "
        "finally { $plain = $null; $b64 = $null; if ($sec) { $sec.Dispose(); $sec = $null } }"
    )
    return _run_ps(ps, stdin_data=b64 + "\n", timeout=90)


def do_expand_volume(vhdx_path: str, new_size_gb: int, drive_letter: str) -> str:
    """Expands the VHDX virtual disk AND extends the inner BitLocker NTFS volume."""
    if not os.path.exists(vhdx_path):
        return "FAILED: VHDX_NOT_FOUND"
    try:
        target_gb = int(new_size_gb)
    except (TypeError, ValueError):
        return "FAILED: INVALID_SIZE_GB"
    if target_gb < 2 or target_gb > 1024:
        return "FAILED: INVALID_SIZE_GB"
    new_mb = target_gb * 1024
    letter = drive_letter.rstrip(r":\/").upper()
    vhdx_q = _ps_quote(vhdx_path)
    host_dir = os.path.dirname(vhdx_path)
    host_dir_q = _ps_quote(host_dir)

    # 0a. Pre-flight: check host drive free space before dismounting
    import shutil
    try:
        host_root = os.path.splitdrive(os.path.abspath(vhdx_path))[0] + "\\"
        cur_bytes = os.path.getsize(vhdx_path)
        host_free_gb = shutil.disk_usage(host_root).free / (1024 ** 3)
        needed_headroom_gb = max(0.0, (target_gb * 0.25) - (cur_bytes / (1024 ** 3)))
        if host_free_gb < 1.0 or (target_gb <= 1024 and host_free_gb < min(2.0, needed_headroom_gb)):
            return f"FAILED: INSUFFICIENT_HOST_SPACE ({host_free_gb:.1f} GB free on {host_root})"
    except OSError:
        pass

    # 0b. Remember whether host_dir was cloaked so we restore it cleanly afterwards
    cloak_probe = _run_ps(
        f"try {{ $it = Get-Item -LiteralPath '{host_dir_q}' -Force -ErrorAction Stop; "
        f"if ($it.Attributes -band [IO.FileAttributes]::Hidden) {{ 'HIDDEN' }} else {{ 'VISIBLE' }} }} "
        f"catch {{ 'VISIBLE' }}"
    )
    was_cloaked = cloak_probe.strip().upper().endswith("HIDDEN")

    def _restore_cloak() -> None:
        if was_cloaked and host_dir:
            _reapply_vhdx_lockdown(vhdx_q, host_dir_q, cloak=True)

    # 1. Remove Hidden/System/ReadOnly & ACL lockdown so diskpart can open the VHDX for writing
    _run_ps(f"try {{ attrib.exe -h -s -r '{host_dir_q}'; attrib.exe -h -s -r '{vhdx_q}'; icacls.exe '{vhdx_q}' /reset | Out-Null }} catch {{}}")

    # 2. Lock and dismount the VHDX (wait up to 5s for slower USB drives)
    _run_ps(
        f"try {{ Lock-BitLocker -MountPoint '{letter}:' -ForceDismount -ErrorAction SilentlyContinue | Out-Null }} catch {{}}; "
        f"try {{ Dismount-DiskImage -ImagePath '{vhdx_q}' -ErrorAction SilentlyContinue | Out-Null }} catch {{}}; "
        f"for ($i = 0; $i -lt 25; $i++) {{ "
        f"  $img = Get-DiskImage -ImagePath '{vhdx_q}' -ErrorAction SilentlyContinue; "
        f"  if (-not $img -or -not $img.Attached) {{ break }}; "
        f"  Start-Sleep -Milliseconds 200 "
        f"}}"
    )

    # 3. Expand VHDX container via diskpart
    import tempfile
    fd, dp_path = tempfile.mkstemp(suffix=".txt", prefix="ld_exp1_")
    os.close(fd)
    try:
        lines1 = [f'select vdisk file="{vhdx_path}"', f'expand vdisk maximum={new_mb}', 'exit', '']
        with open(dp_path, "w", encoding="ascii") as f:
            f.write('\n'.join(lines1))
        r = subprocess.run(
            ["diskpart", "/s", dp_path],
            capture_output=True, text=True, timeout=60, creationflags=0x08000000
        )
        out_txt = (r.stdout or "") + (r.stderr or "")
        low_txt = out_txt.lower()
        expanded_ok = "successfully expanded" in low_txt
        has_err = (
            r.returncode != 0
            or "virtual disk service error" in low_txt
            or "diskpart has encountered an error" in low_txt
        )
        if not expanded_ok and has_err:
            do_unlock(vhdx_path, letter, open_explorer_window=False)
            _restore_cloak()
            return f"FAILED: {out_txt.strip()[:160]}"
    finally:
        try:
            os.remove(dp_path)
        except OSError:
            pass

    # 4. Re-mount and unlock BitLocker volume
    u_res = do_unlock(vhdx_path, letter, open_explorer_window=False)
    if u_res != "SUCCESS":
        _restore_cloak()
        return u_res

    # 5. Primary: modern Windows Storage API (Update-Disk + Resize-Partition)
    ext_out = _run_ps(
        f"try {{ "
        f"  $img = Get-DiskImage -ImagePath '{vhdx_q}' -ErrorAction SilentlyContinue; "
        f"  if ($img -and $null -ne $img.Number) {{ Update-Disk -Number $img.Number -ErrorAction SilentlyContinue }}; "
        f"  $sz = Get-PartitionSupportedSize -DriveLetter '{letter}' -ErrorAction Stop; "
        f"  if ($sz.SizeMax -gt $sz.SizeMin) {{ "
        f"    Resize-Partition -DriveLetter '{letter}' -Size $sz.SizeMax -ErrorAction Stop | Out-Null "
        f"  }}; "
        f"  Write-Output 'RESIZE_OK' "
        f"}} catch {{ Write-Output \"RESIZE_WARN: $_\" }}"
    )

    # Secondary guarantee: diskpart extend + extend filesystem (handles BitLocker NTFS metadata edge cases)
    need_dp_ext = "RESIZE_OK" not in ext_out
    if not need_dp_ext:
        try:
            if (shutil.disk_usage(f"{letter}:\\").total / (1024 ** 3)) < (target_gb * 0.85):
                need_dp_ext = True
        except OSError:
            need_dp_ext = True
    if need_dp_ext:
        fd2, dp_ext_path = tempfile.mkstemp(suffix=".txt", prefix="ld_exp2_")
        os.close(fd2)
        try:
            lines2 = ['rescan', f'select volume {letter}', 'extend', 'extend filesystem', 'exit', '']
            with open(dp_ext_path, "w", encoding="ascii") as f:
                f.write('\n'.join(lines2))
            r2 = subprocess.run(
                ["diskpart", "/s", dp_ext_path],
                capture_output=True, text=True, timeout=60, creationflags=0x08000000
            )
            dp_msg = ((r2.stdout or "") + (r2.stderr or "")).strip()
            ext_out = (ext_out + " | " + dp_msg).strip(" |")
        finally:
            try:
                os.remove(dp_ext_path)
            except OSError:
                pass

    # 6. Verify actual volume capacity grew and restore cloak state
    _restore_cloak()
    try:
        actual_gb = shutil.disk_usage(f"{letter}:\\").total / (1024 ** 3)
        if actual_gb < (target_gb * 0.85):
            return f"FAILED: EXTEND_INCOMPLETE ({actual_gb:.1f} GB / {target_gb} GB) {ext_out[:80]}".strip()
    except OSError as exc:
        return f"FAILED: VERIFY_SIZE_ERROR ({exc})"
    return "SUCCESS"

def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return True
    try:
        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        rc = ctypes.windll.kernel32.WaitForSingleObject(h, 0)
        ctypes.windll.kernel32.CloseHandle(h)
        return rc == 0x00000102
    except Exception:
        return True


def run_daemon(ipc_dir: str, explicit_token: str | None = None, parent_pid: int = 0) -> None:
    global VHDX_PATH, DRIVE_LETTER
    import hmac
    import win32crypt
    os.makedirs(ipc_dir, exist_ok=True)
    seed_file = os.path.join(ipc_dir, "daemon_seed.json")
    ready_file = os.path.join(ipc_dir, "daemon_ready.json")
    req_file = os.path.join(ipc_dir, "daemon_req.json")
    resp_file = os.path.join(ipc_dir, "daemon_resp.json")

    session_token = explicit_token
    token_dpapi = ""
    if not session_token:
        if not os.path.exists(seed_file):
            return
        try:
            with open(seed_file, "r", encoding="utf-8") as f:
                seed = json.load(f)
            token_dpapi = str(seed["token_dpapi"])
            raw_blob = base64.b64decode(token_dpapi.encode("ascii"))
            _, dec_bytes = win32crypt.CryptUnprotectData(raw_blob, None, None, None, 0)
            session_token = dec_bytes.decode("utf-8")
            _shred_file(seed_file)
        except Exception:
            return
    else:
        try:
            blob = win32crypt.CryptProtectData(session_token.encode("utf-8"), "LockerDrive IPC Token", None, None, None, 0)
            token_dpapi = base64.b64encode(blob).decode("ascii")
        except Exception:
            token_dpapi = ""

    with open(ready_file, "w", encoding="utf-8") as f:
        json.dump({"pid": os.getpid(), "started_at": time.time(), "token_dpapi": token_dpapi}, f)

    last_activity = time.time()
    try:
        while True:
            if parent_pid > 0 and not _pid_alive(parent_pid):
                try:
                    load_persisted_config()
                    VHDX_PATH = CONFIG.vhdx_path
                    DRIVE_LETTER = CONFIG.mount_letter
                    if os.path.exists(f"{DRIVE_LETTER}:\\") or (DRIVE_LETTER.upper() in __import__('vault_mount').get_logical_drive_letters()):
                        do_lock(VHDX_PATH, DRIVE_LETTER, cloak=CONFIG.stealth_cloak)
                except Exception:
                    pass
                break

            if (time.time() - last_activity) > 14400:
                try:
                    load_persisted_config()
                    VHDX_PATH = CONFIG.vhdx_path
                    DRIVE_LETTER = CONFIG.mount_letter
                    if os.path.exists(f"{DRIVE_LETTER}:\\") or (DRIVE_LETTER.upper() in __import__('vault_mount').get_logical_drive_letters()):
                        do_lock(VHDX_PATH, DRIVE_LETTER, cloak=CONFIG.stealth_cloak)
                except Exception:
                    pass
                break

            if not os.path.exists(req_file):
                time.sleep(0.05)
                continue

            try:
                with open(req_file, "r", encoding="utf-8") as f:
                    req = json.load(f)
                _shred_file(req_file)
            except Exception:
                time.sleep(0.05)
                continue

            last_activity = time.time()
            claimed_token = str(req.get("token", ""))
            nonce = str(req.get("nonce", ""))
            action = str(req.get("action", ""))
            if not hmac.compare_digest(claimed_token, session_token):
                res_str = "FAILED: INVALID_DAEMON_TOKEN"
            elif action == "quit":
                res_str = "SUCCESS"
                tmp_r = resp_file + ".tmp"
                with open(tmp_r, "w", encoding="utf-8") as f:
                    json.dump({"nonce": nonce, "result": res_str}, f)
                os.replace(tmp_r, resp_file)
                break
            else:
                try:
                    load_persisted_config()
                    VHDX_PATH = req.get("vhdx_path") or CONFIG.vhdx_path
                    DRIVE_LETTER = (req.get("drive_letter") or CONFIG.mount_letter).rstrip(r":\/")
                    if action == "unlock":
                        res_str = do_unlock(
                            VHDX_PATH,
                            DRIVE_LETTER,
                            open_explorer_window=bool(req.get("open_explorer", False)),
                            user_sid=str(req.get("user_sid", "")),
                        )
                    elif action == "repair_access":
                        res_str = do_repair_root_access(DRIVE_LETTER, str(req.get("user_sid", "")))
                    elif action == "lock":
                        res_str = do_lock(VHDX_PATH, DRIVE_LETTER, cloak=bool(req.get("cloak", True)))
                    elif action == "cloak":
                        res_str = do_cloak(req.get("host_dir") or os.path.dirname(VHDX_PATH), hide=bool(req.get("hide", True)))
                    elif action == "provision":
                        pw_b64 = str(req.get("password_b64", ""))
                        pw = base64.b64decode(pw_b64).decode("utf-8") if pw_b64 else ""
                        try:
                            res_str = do_provision_volume(VHDX_PATH, int(req.get("size_gb", 20)), DRIVE_LETTER, pw)
                        finally:
                            pw = None
                    elif action == "expand":
                        res_str = do_expand_volume(VHDX_PATH, int(req.get("new_size_gb", 40)), DRIVE_LETTER)
                    else:
                        res_str = f"FAILED: unknown action {action!r}"
                except Exception as exc:
                    res_str = f"FAILED: {type(exc).__name__}: {exc}"

            tmp_r = resp_file + ".tmp"
            with open(tmp_r, "w", encoding="utf-8") as f:
                json.dump({"nonce": nonce, "result": res_str}, f)
            os.replace(tmp_r, resp_file)
    finally:
        for p in (ready_file, req_file, seed_file):
            _shred_file(p)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--daemon":
        tok = sys.argv[3] if len(sys.argv) > 3 else None
        ppid = int(sys.argv[4]) if len(sys.argv) > 4 else 0
        run_daemon(sys.argv[2], explicit_token=tok, parent_pid=ppid)
        sys.exit(0)

    action = sys.argv[1] if len(sys.argv) > 1 else ""
    result_path = sys.argv[2] if len(sys.argv) > 2 else ""
    nonce = sys.argv[3] if len(sys.argv) > 3 else ""

    if action == "unlock":
        result = do_unlock()
    elif action == "lock":
        result = do_lock()
    else:
        result = f"FAILED: unknown action {action!r}"

    if result_path:
        try:
            with open(result_path, "w", encoding="utf-8") as f:
                f.write(f"{nonce}|{result}")
        except OSError:
            pass
