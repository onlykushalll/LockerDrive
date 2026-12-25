//! locker_core.dll -- Native Rust security, crypto, shredding, clipboard,
//! idle-detection, RAM-trimming, and vector-similarity engine for Kushal Studios / LockerDrive.
//! Zero external crates: pure Rust std + minimal Win32 FFI for tiny size & instant builds.

#![allow(clippy::missing_safety_doc)]

use std::ffi::{CStr, OsStr};
use std::fs::{self, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::raw::{c_char, c_int, c_void};
use std::os::windows::ffi::OsStrExt;
use std::path::Path;
use std::ptr;
use std::time::Duration;

// ---- Minimal Win32 FFI ----
#[link(name = "kernel32")]
extern "system" {
    fn GetCurrentProcess() -> *mut c_void;
    fn SetProcessWorkingSetSize(hProcess: *mut c_void, dwMin: usize, dwMax: usize) -> c_int;
    fn GetTickCount64() -> u64;
    fn GetTickCount() -> u32;
    fn K32EmptyWorkingSet(hProcess: *mut c_void) -> c_int;
    fn K32GetProcessMemoryInfo(hProcess: *mut c_void, ppsmemCounters: *mut ProcessMemoryCounters, cb: u32) -> c_int;
    fn SetFileAttributesW(lpFileName: *const u16, dwFileAttributes: u32) -> c_int;
    fn Sleep(dwMilliseconds: u32);
}

#[link(name = "user32")]
extern "system" {
    fn OpenClipboard(hWndNewOwner: *mut c_void) -> c_int;
    fn EmptyClipboard() -> c_int;
    fn CloseClipboard() -> c_int;
    fn CountClipboardFormats() -> c_int;
    fn GetLastInputInfo(plii: *mut LastInputInfo) -> c_int;
}

#[link(name = "bcrypt")]
extern "system" {
    fn BCryptGenRandom(hAlgorithm: *mut c_void, pbBuffer: *mut u8, cbBuffer: u32, dwFlags: u32) -> i32;
}

const BCRYPT_USE_SYSTEM_PREFERRED_RNG: u32 = 0x00000002;
const FILE_ATTRIBUTE_NORMAL: u32 = 0x80;

#[repr(C)]
struct LastInputInfo {
    cb_size: u32,
    dw_time: u32,
}

#[repr(C)]
struct ProcessMemoryCounters {
    cb: u32,
    page_fault_count: u32,
    peak_working_set_size: usize,
    working_set_size: usize,
    quota_peak_paged_pool_usage: usize,
    quota_paged_pool_usage: usize,
    quota_peak_non_paged_pool_usage: usize,
    quota_non_paged_pool_usage: usize,
    pagefile_usage: usize,
    peak_pagefile_usage: usize,
}

// ---- Pure Rust FIPS 180-4 SHA-256 ----
const K256: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

struct Sha256 {
    state: [u32; 8],
    bit_len: u64,
    buf: [u8; 64],
    buf_len: usize,
}

impl Sha256 {
    fn new() -> Self {
        Self {
            state: [
                0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
            ],
            bit_len: 0,
            buf: [0u8; 64],
            buf_len: 0,
        }
    }

    fn compress(&mut self, block: &[u8; 64]) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                block[i * 4], block[i * 4 + 1], block[i * 4 + 2], block[i * 4 + 3],
            ]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = self.state;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = h.wrapping_add(s1).wrapping_add(ch).wrapping_add(K256[i]).wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);
            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }
        self.state[0] = self.state[0].wrapping_add(a);
        self.state[1] = self.state[1].wrapping_add(b);
        self.state[2] = self.state[2].wrapping_add(c);
        self.state[3] = self.state[3].wrapping_add(d);
        self.state[4] = self.state[4].wrapping_add(e);
        self.state[5] = self.state[5].wrapping_add(f);
        self.state[6] = self.state[6].wrapping_add(g);
        self.state[7] = self.state[7].wrapping_add(h);
    }

    fn update(&mut self, mut data: &[u8]) {
        self.bit_len = self.bit_len.wrapping_add((data.len() as u64) * 8);
        if self.buf_len > 0 {
            let take = (64 - self.buf_len).min(data.len());
            self.buf[self.buf_len..self.buf_len + take].copy_from_slice(&data[..take]);
            self.buf_len += take;
            data = &data[take..];
            if self.buf_len == 64 {
                let blk = self.buf;
                self.compress(&blk);
                self.buf_len = 0;
            }
        }
        while data.len() >= 64 {
            let mut blk = [0u8; 64];
            blk.copy_from_slice(&data[..64]);
            self.compress(&blk);
            data = &data[64..];
        }
        if !data.is_empty() {
            self.buf[..data.len()].copy_from_slice(data);
            self.buf_len = data.len();
        }
    }

    fn finalize(mut self) -> [u8; 32] {
        self.buf[self.buf_len] = 0x80;
        self.buf_len += 1;
        if self.buf_len > 56 {
            for b in &mut self.buf[self.buf_len..64] { *b = 0; }
            let blk = self.buf;
            self.compress(&blk);
            self.buf_len = 0;
        }
        for b in &mut self.buf[self.buf_len..56] { *b = 0; }
        self.buf[56..64].copy_from_slice(&self.bit_len.to_be_bytes());
        let blk = self.buf;
        self.compress(&blk);
        let mut out = [0u8; 32];
        for (i, word) in self.state.iter().enumerate() {
            out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
        }
        out
    }
}

fn sha256_of_path(path: &Path) -> Result<[u8; 32], ()> {
    let mut f = fs::File::open(path).map_err(|_| ())?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; 256 * 1024];
    loop {
        let n = f.read(&mut buf).map_err(|_| ())?;
        if n == 0 { break; }
        hasher.update(&buf[..n]);
    }
    Ok(hasher.finalize())
}

fn cstr_to_str<'a>(p: *const c_char) -> Option<&'a str> {
    if p.is_null() { return None; }
    unsafe { CStr::from_ptr(p).to_str().ok() }
}

fn fill_csprng(buf: &mut [u8]) -> bool {
    let status = unsafe {
        BCryptGenRandom(ptr::null_mut(), buf.as_mut_ptr(), buf.len() as u32, BCRYPT_USE_SYSTEM_PREFERRED_RNG)
    };
    status == 0
}

fn to_wide(s: &str) -> Vec<u16> {
    OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
}

// ---- Exported C-ABI Functions ----

#[no_mangle]
pub extern "C" fn ks_abi_version() -> u32 {
    1
}

#[no_mangle]
pub extern "C" fn ks_zero_bytes(ptr_buf: *mut u8, len: usize) -> c_int {
    if ptr_buf.is_null() { return 0; }
    unsafe {
        for i in 0..len {
            ptr::write_volatile(ptr_buf.add(i), 0u8);
        }
    }
    std::sync::atomic::compiler_fence(std::sync::atomic::Ordering::SeqCst);
    1
}

#[no_mangle]
pub extern "C" fn ks_sha256_file(path_utf8: *const c_char, out_hex: *mut c_char) -> c_int {
    let Some(path_str) = cstr_to_str(path_utf8) else { return -1; };
    if out_hex.is_null() { return -1; }
    let Ok(digest) = sha256_of_path(Path::new(path_str)) else { return -2; };
    const HEX: &[u8; 16] = b"0123456789abcdef";
    unsafe {
        for (i, b) in digest.iter().enumerate() {
            *out_hex.add(i * 2) = HEX[(b >> 4) as usize] as c_char;
            *out_hex.add(i * 2 + 1) = HEX[(b & 0x0f) as usize] as c_char;
        }
        *out_hex.add(64) = 0;
    }
    0
}

#[no_mangle]
pub extern "C" fn ks_verify_file_match(src_utf8: *const c_char, dst_utf8: *const c_char) -> c_int {
    let (Some(src), Some(dst)) = (cstr_to_str(src_utf8), cstr_to_str(dst_utf8)) else { return -1; };
    let (p_src, p_dst) = (Path::new(src), Path::new(dst));
    let (Ok(m1), Ok(m2)) = (fs::metadata(p_src), fs::metadata(p_dst)) else { return -2; };
    if m1.len() != m2.len() { return 0; }
    let (Ok(h1), Ok(h2)) = (sha256_of_path(p_src), sha256_of_path(p_dst)) else { return -3; };
    // Constant-time digest comparison
    let mut diff = 0u8;
    for i in 0..32 { diff |= h1[i] ^ h2[i]; }
    if diff == 0 { 1 } else { 0 }
}

#[no_mangle]
pub extern "C" fn ks_secure_shred_file(path_utf8: *const c_char, passes: c_int) -> c_int {
    let Some(path_str) = cstr_to_str(path_utf8) else { return -1; };
    let path = Path::new(path_str);
    if !path.is_file() { return -2; }

    let wide = to_wide(path_str);
    unsafe { SetFileAttributesW(wide.as_ptr(), FILE_ATTRIBUTE_NORMAL); }

    let size = match fs::metadata(path) {
        Ok(m) => m.len(),
        Err(_) => return -3,
    };

    let n_passes = passes.clamp(1, 3) as usize;
    let chunk_size = 1024 * 1024usize;
    let mut buf = vec![0u8; chunk_size];

    if size > 0 {
        if let Ok(mut f) = OpenOptions::new().write(true).open(path) {
            for pass_idx in 0..n_passes {
                if f.seek(SeekFrom::Start(0)).is_err() { break; }
                let mut remaining = size;
                while remaining > 0 {
                    let todo = remaining.min(chunk_size as u64) as usize;
                    if pass_idx == 0 {
                        if !fill_csprng(&mut buf[..todo]) {
                            buf[..todo].fill(0xAA);
                        }
                    } else if pass_idx == 1 {
                        buf[..todo].fill(0x00);
                    } else {
                        if !fill_csprng(&mut buf[..todo]) {
                            buf[..todo].fill(0x55);
                        }
                    }
                    if f.write_all(&buf[..todo]).is_err() { break; }
                    remaining -= todo as u64;
                }
                let _ = f.sync_all();
            }
            let _ = f.set_len(0);
            let _ = f.sync_all();
        } else {
            return -4;
        }
    }

    // Zero overwrite buffer before freeing
    unsafe {
        for b in buf.iter_mut() { ptr::write_volatile(b, 0); }
    }

    // Rename to random hex name in same directory before deleting
    let mut rnd = [0u8; 8];
    let _ = fill_csprng(&mut rnd);
    let mut name = String::with_capacity(20);
    for b in &rnd { name.push_str(&format!("{:02x}", b)); }
    name.push_str(".tmp");

    let final_path = if let Some(parent) = path.parent() {
        let renamed = parent.join(name);
        if fs::rename(path, &renamed).is_ok() { renamed } else { path.to_path_buf() }
    } else {
        path.to_path_buf()
    };

    if fs::remove_file(&final_path).is_ok() {
        1
    } else if !path.exists() {
        1
    } else {
        -5
    }
}

#[no_mangle]
pub extern "C" fn ks_clear_clipboard() -> c_int {
    unsafe {
        let mut opened = false;
        for _ in 0..8 {
            if OpenClipboard(ptr::null_mut()) != 0 {
                opened = true;
                break;
            }
            Sleep(25);
        }
        if !opened {
            return 0;
        }
        let emptied = EmptyClipboard() != 0;
        CloseClipboard();
        if emptied && CountClipboardFormats() == 0 {
            1
        } else {
            0
        }
    }
}

#[no_mangle]
pub extern "C" fn ks_clipboard_has_content() -> c_int {
    unsafe {
        if CountClipboardFormats() > 0 { 1 } else { 0 }
    }
}

#[no_mangle]
pub extern "C" fn ks_trim_working_set() -> c_int {
    unsafe {
        let h = GetCurrentProcess();
        let ok1 = K32EmptyWorkingSet(h) != 0;
        let ok2 = SetProcessWorkingSetSize(h, usize::MAX, usize::MAX) != 0;
        if ok1 || ok2 { 1 } else { 0 }
    }
}

#[no_mangle]
pub extern "C" fn ks_get_working_set_mb() -> f64 {
    unsafe {
        let mut pmc = std::mem::zeroed::<ProcessMemoryCounters>();
        pmc.cb = std::mem::size_of::<ProcessMemoryCounters>() as u32;
        if K32GetProcessMemoryInfo(GetCurrentProcess(), &mut pmc, pmc.cb) != 0 {
            (pmc.working_set_size as f64) / (1024.0 * 1024.0)
        } else {
            -1.0
        }
    }
}

#[no_mangle]
pub extern "C" fn ks_get_idle_ms() -> u64 {
    unsafe {
        let mut lii = LastInputInfo {
            cb_size: std::mem::size_of::<LastInputInfo>() as u32,
            dw_time: 0,
        };
        if GetLastInputInfo(&mut lii) == 0 {
            return 0;
        }
        let now32 = GetTickCount();
        let _ = GetTickCount64();
        let _ = Duration::from_millis(0);
        now32.wrapping_sub(lii.dw_time) as u64
    }
}

#[no_mangle]
pub extern "C" fn ks_cosine_similarity(a: *const f32, b: *const f32, len: usize) -> f32 {
    if a.is_null() || b.is_null() || len == 0 { return 0.0; }
    let (sa, sb) = unsafe { (std::slice::from_raw_parts(a, len), std::slice::from_raw_parts(b, len)) };
    let (mut dot, mut na, mut nb) = (0.0f64, 0.0f64, 0.0f64);
    for i in 0..len {
        let x = sa[i] as f64;
        let y = sb[i] as f64;
        if !x.is_finite() || !y.is_finite() { return 0.0; }
        dot += x * y;
        na += x * x;
        nb += y * y;
    }
    let denom = (na * nb).sqrt();
    if denom < 1e-12 || !denom.is_finite() { 0.0 } else { (dot / denom) as f32 }
}
