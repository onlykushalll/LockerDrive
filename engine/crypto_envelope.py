"""
crypto_envelope.py -- Authenticated AES-256-GCM Double-Encryption Envelope (.ksenc)

Provides a second independent cryptographic layer INSIDE the BitLocker-encrypted
VHDX volume (and for portable encrypted backups/notes):

  Header layout (binary):
    [0..8]   magic       = b"KSENC2\x00\x01"
    [8]      mode        = 0x01 (DPAPI+HKDF device-bound) | 0x02 (Argon2id password)
    [9..25]  salt        = 16 random bytes
    [25..37] nonce       = 12 random bytes (96-bit GCM nonce)
    [37..39] name_len    = big-endian uint16 length of original basename (UTF-8)
    [39..N]  orig_name   = UTF-8 basename (authenticated via AAD)
    [N..]    ciphertext  = AES-256-GCM encrypted payload + 16-byte auth tag

Any 1-bit modification to the header, filename, salt, nonce, ciphertext, or tag
immediately raises ValueError("TAMPERED_OR_WRONG_KEY") without emitting plaintext.
"""
from __future__ import annotations

import os
import secrets
import struct
from typing import Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"KSENC2\x00\x01"
MODE_DPAPI = 0x01
MODE_PASSWORD = 0x02
MAX_IN_MEMORY_BYTES = 128 * 1024 * 1024  # 128 MB safety cap for double-lock envelope


def _envelope_key_path() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    return os.path.join(base, "LockerDrive", "envelope_key.dpapi")


def _get_or_create_dpapi_master_key() -> bytes:
    """Loads or generates a 256-bit random master key protected by Windows DPAPI."""
    import win32crypt

    path = _envelope_key_path()
    if os.path.isfile(path):
        with open(path, "rb") as f:
            blob = f.read()
        _, key = win32crypt.CryptUnprotectData(blob, None, None, None, 0)
        if len(key) == 32:
            return key
    key = secrets.token_bytes(32)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    blob = win32crypt.CryptProtectData(key, "LockerDrive AES-256-GCM Envelope Key", None, None, None, 0)
    with open(path, "wb") as f:
        f.write(blob)
    return key


def _derive_key_dpapi(salt: bytes) -> bytes:
    master = _get_or_create_dpapi_master_key()
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"LockerDrive-KSENC2-FileEnvelope",
    ).derive(master)


def _derive_key_password(password: str, salt: bytes) -> bytes:
    from argon2.low_level import Type, hash_secret_raw

    return hash_secret_raw(
        secret=password.encode("utf-8"),
        salt=salt,
        time_cost=3,
        memory_cost=65536,
        parallelism=4,
        hash_len=32,
        type=Type.ID,
    )


def encrypt_bytes(plaintext: bytes, orig_name: str = "data", password: str | None = None) -> bytes:
    """Encrypts bytes into a self-contained KSENC2 AES-256-GCM binary envelope."""
    name_bytes = os.path.basename(orig_name or "data").encode("utf-8")[:1024]
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    if password:
        mode = MODE_PASSWORD
        key = _derive_key_password(password, salt)
    else:
        mode = MODE_DPAPI
        key = _derive_key_dpapi(salt)
    header = MAGIC + struct.pack(">B", mode) + salt + nonce + struct.pack(">H", len(name_bytes)) + name_bytes
    ct = AESGCM(key).encrypt(nonce, plaintext, header)
    return header + ct


def decrypt_bytes(blob: bytes, password: str | None = None) -> Tuple[bytes, str, int]:
    """Decrypts and verifies a KSENC2 envelope. Returns (plaintext, orig_name, mode)."""
    min_hdr = len(MAGIC) + 1 + 16 + 12 + 2
    if len(blob) < min_hdr + 16 or blob[:len(MAGIC)] != MAGIC:
        raise ValueError("INVALID_ENVELOPE")
    pos = len(MAGIC)
    mode = blob[pos]
    pos += 1
    salt = blob[pos:pos + 16]
    pos += 16
    nonce = blob[pos:pos + 12]
    pos += 12
    (name_len,) = struct.unpack(">H", blob[pos:pos + 2])
    pos += 2
    if len(blob) < pos + name_len + 16:
        raise ValueError("INVALID_ENVELOPE")
    name_bytes = blob[pos:pos + name_len]
    pos += name_len
    header = blob[:pos]
    ct = blob[pos:]
    if mode == MODE_PASSWORD:
        if not password:
            raise ValueError("PASSWORD_REQUIRED")
        key = _derive_key_password(password, salt)
    elif mode == MODE_DPAPI:
        key = _derive_key_dpapi(salt)
    else:
        raise ValueError("UNSUPPORTED_MODE")
    try:
        pt = AESGCM(key).decrypt(nonce, ct, header)
    except InvalidTag as exc:
        raise ValueError("TAMPERED_OR_WRONG_KEY") from exc
    return pt, name_bytes.decode("utf-8", errors="replace"), mode


def encrypt_file(src_path: str, password: str | None = None, shred_source: bool = True) -> str:
    """Encrypts src_path -> src_path + '.ksenc' and shreds original after read-back verify."""
    if not os.path.isfile(src_path):
        raise FileNotFoundError(src_path)
    sz = os.path.getsize(src_path)
    if sz > MAX_IN_MEMORY_BYTES:
        raise ValueError("FILE_TOO_LARGE_128MB")
    with open(src_path, "rb") as f:
        pt = f.read()
    blob = encrypt_bytes(pt, orig_name=os.path.basename(src_path), password=password)
    dest = src_path + ".ksenc"
    if os.path.exists(dest):
        stem, ext = os.path.splitext(src_path)
        n = 1
        while os.path.exists(f"{stem} ({n}){ext}.ksenc"):
            n += 1
        dest = f"{stem} ({n}){ext}.ksenc"
    with open(dest, "wb") as f:
        f.write(blob)
        f.flush()
        os.fsync(f.fileno())
    # Verify envelope tag integrity immediately before shredding original
    with open(dest, "rb") as f:
        check_blob = f.read()
    if check_blob != blob:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise ValueError("WRITE_VERIFY_FAILED")
    if shred_source:
        import anti_re
        anti_re.secure_shred_file(src_path)
    return dest


def decrypt_file(enc_path: str, password: str | None = None, shred_encrypted: bool = True) -> str:
    """Decrypts a .ksenc file back to its original basename (collision-safe)."""
    if not os.path.isfile(enc_path):
        raise FileNotFoundError(enc_path)
    with open(enc_path, "rb") as f:
        blob = f.read()
    pt, orig_name, _ = decrypt_bytes(blob, password=password)
    parent = os.path.dirname(os.path.abspath(enc_path))
    safe_name = os.path.basename(orig_name) or os.path.basename(enc_path).removesuffix(".ksenc")
    dest = os.path.join(parent, safe_name)
    if os.path.exists(dest):
        stem, ext = os.path.splitext(safe_name)
        n = 1
        while os.path.exists(os.path.join(parent, f"{stem} ({n}){ext}")):
            n += 1
        dest = os.path.join(parent, f"{stem} ({n}){ext}")
    with open(dest, "wb") as f:
        f.write(pt)
        f.flush()
        os.fsync(f.fileno())
    if shred_encrypted:
        import anti_re
        anti_re.secure_shred_file(enc_path)
    return dest


def inspect_envelope(enc_path: str) -> dict:
    """Reads KSENC2 metadata without decrypting payload."""
    try:
        with open(enc_path, "rb") as f:
            hdr = f.read(128)
        if len(hdr) < len(MAGIC) + 1 + 16 + 12 + 2 or hdr[:len(MAGIC)] != MAGIC:
            return {"valid": False}
        mode = hdr[len(MAGIC)]
        return {
            "valid": True,
            "mode": "password" if mode == MODE_PASSWORD else "device",
        }
    except OSError:
        return {"valid": False}
