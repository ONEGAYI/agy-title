"""纯 Python 标准库加密密钥存储模块（Windows 优先 DPAPI，跨平台 Encrypt-then-MAC，复用文件锁并发保护）。"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import ctypes
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time

import file_lock

SECRET_PROVIDERS = ("opencode", "gemini", "openai_compat")
DPAPI_PREFIX = "enc:dpapi:"
V1_PREFIX = "enc:v1:"
_DPAPI_ENTROPY = b"agy-title-secret-store-v1"
_V1_AAD = b"agy-title-secret-v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_DPAPI_CACHE: tuple | None = None


class SecretStoreError(RuntimeError):
    """密钥加解密或持久化失败。"""


def _chmod_owner_only(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".secret-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        _chmod_owner_only(Path(filename))
        os.replace(filename, path)
        _chmod_owner_only(path)
    finally:
        if os.path.exists(filename):
            try:
                os.unlink(filename)
            except OSError:
                pass


@contextmanager
def _secret_lock(root: Path, wait_seconds: float = 5.0):
    lock_path = root / "locks" / "secrets.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as stream:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                file_lock.acquire(stream)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise SecretStoreError("本地密钥库正忙，请稍后重试") from exc
                time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        try:
            yield
        finally:
            file_lock.release(stream)


def _dpapi_available() -> bool:
    return sys.platform == "win32"


def _get_dpapi_binding():
    global _DPAPI_CACHE
    if _DPAPI_CACHE is not None:
        return _DPAPI_CACHE
    if sys.platform != "win32":
        raise SecretStoreError("当前系统不支持 Windows DPAPI")
    import ctypes.wintypes as wt

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wt.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_byte)),
        ]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wt.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wt.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wt.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    _DPAPI_CACHE = (_DataBlob, crypt32, kernel32)
    return _DPAPI_CACHE


def _run_dpapi(data: bytes, *, protect: bool) -> bytes:
    if sys.platform != "win32":
        msg = "当前系统不支持 Windows DPAPI" if protect else "当前系统无法解密 Windows DPAPI 密文，请重新输入 API Key"
        raise SecretStoreError(msg)
    blob_cls, crypt32, kernel32 = _get_dpapi_binding()
    in_buf = ctypes.create_string_buffer(data, len(data))
    ent_buf = ctypes.create_string_buffer(_DPAPI_ENTROPY, len(_DPAPI_ENTROPY))
    in_blob = blob_cls(len(data), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_byte)))
    ent_blob = blob_cls(len(_DPAPI_ENTROPY), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = blob_cls()

    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            "agy-title-api-key",
            ctypes.byref(ent_blob),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        fail_msg = f"Windows DPAPI 加密失败 (err={ctypes.GetLastError()})"
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        fail_msg = "Windows DPAPI 解密失败（可能更换了系统用户或密文已损坏），请重新保存 API Key"

    if not ok:
        raise SecretStoreError(fail_msg)
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _read_v1_master_key_unlocked(root: Path) -> bytes:
    """只读读取本地主密钥；文件缺失时直接报错，绝不在读路径创建文件。"""
    key_path = root / ".secret.key"
    if not key_path.is_file():
        raise SecretStoreError("缺少本地密钥主文件 .secret.key，请重新保存 API Key")
    try:
        raw = bytes.fromhex(key_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError) as exc:
        raise SecretStoreError("本地密钥主文件损坏，请清除并重新保存 API Key") from exc
    if len(raw) != 32:
        raise SecretStoreError("本地密钥主文件长度无效")
    return raw


def _load_or_create_v1_master_key_unlocked(root: Path) -> bytes:
    key_path = root / ".secret.key"
    if key_path.is_file():
        return _read_v1_master_key_unlocked(root)
    master = secrets.token_bytes(32)
    _atomic_write_text(key_path, master.hex() + "\n")
    return master


def _v1_keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    chunks: list[bytes] = []
    remaining = length
    counter = 0
    while remaining > 0:
        block = hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        chunks.append(block[:remaining])
        remaining -= len(block)
        counter += 1
    return b"".join(chunks)


def _v1_encrypt_unlocked(root: Path, raw: bytes) -> str:
    master = _load_or_create_v1_master_key_unlocked(root)
    nonce = secrets.token_bytes(16)
    enc_key = hmac.new(master, b"enc" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(master, b"mac" + nonce, hashlib.sha256).digest()
    stream = _v1_keystream(enc_key, nonce, len(raw))
    ct = bytes(a ^ b for a, b in zip(raw, stream))
    tag = hmac.new(mac_key, _V1_AAD + nonce + ct, hashlib.sha256).digest()
    return V1_PREFIX + base64.b64encode(nonce + tag + ct).decode("ascii")


def _v1_decrypt_unlocked(root: Path, token: str) -> bytes:
    try:
        blob = base64.b64decode(token[len(V1_PREFIX):], validate=True)
    except (ValueError, TypeError) as exc:
        raise SecretStoreError("加密密钥编码无效") from exc
    if len(blob) < 48:
        raise SecretStoreError("加密密钥长度不足")
    nonce, tag, ct = blob[:16], blob[16:48], blob[48:]
    master = _read_v1_master_key_unlocked(root)
    enc_key = hmac.new(master, b"enc" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(master, b"mac" + nonce, hashlib.sha256).digest()
    expected = hmac.new(mac_key, _V1_AAD + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise SecretStoreError("加密密钥完整性校验失败，数据可能已损坏或被篡改")
    stream = _v1_keystream(enc_key, nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, stream))


def _encrypt_text_unlocked(root: Path, plaintext: str, *, force_scheme: str | None = None) -> str:
    text = str(plaintext or "").strip()
    if not text:
        raise SecretStoreError("无法加密空的 API Key")
    raw = text.encode("utf-8")
    scheme = (force_scheme or "").strip().lower()
    if scheme == "v1":
        return _v1_encrypt_unlocked(root, raw)
    if scheme == "dpapi" or (not scheme and _dpapi_available()):
        try:
            protected = _run_dpapi(raw, protect=True)
            return DPAPI_PREFIX + base64.b64encode(protected).decode("ascii")
        except SecretStoreError:
            if scheme == "dpapi":
                raise
    return _v1_encrypt_unlocked(root, raw)


def _decrypt_text_unlocked(root: Path, token: str) -> str:
    val = str(token or "").strip()
    if not val:
        return ""
    if val.startswith(DPAPI_PREFIX):
        try:
            blob = base64.b64decode(val[len(DPAPI_PREFIX):], validate=True)
        except (ValueError, TypeError) as exc:
            raise SecretStoreError("DPAPI 密文编码无效") from exc
        raw = _run_dpapi(blob, protect=False)
        return raw.decode("utf-8")
    if val.startswith(V1_PREFIX):
        raw = _v1_decrypt_unlocked(root, val)
        return raw.decode("utf-8")
    raise SecretStoreError("未知的密钥密文格式")


def encrypt_text(root: Path, plaintext: str, *, force_scheme: str | None = None) -> str:
    with _secret_lock(root):
        return _encrypt_text_unlocked(root, plaintext, force_scheme=force_scheme)


def decrypt_text(root: Path, token: str) -> str:
    with _secret_lock(root):
        return _decrypt_text_unlocked(root, token)


def mask_secret(plaintext: str) -> str:
    val = str(plaintext or "").strip()
    if not val:
        return ""
    if len(val) >= 12:
        return f"{val[:4]}••••{val[-4:]}"
    return "••••"


def _secrets_path(root: Path) -> Path:
    return root / "secrets.json"


def _read_store_unlocked(root: Path) -> dict[str, str]:
    path = _secrets_path(root)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SecretStoreError(
            "本地密钥文件 secrets.json 损坏或无法读取，已中止以防覆盖已有密钥；请修复或删除该文件后重新保存"
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise SecretStoreError(
            "本地密钥文件 secrets.json 结构无效，已中止以防覆盖已有密钥；请修复或删除该文件后重新保存"
        )
    entries = data["entries"]
    return {
        str(k).strip(): str(v).strip()
        for k, v in entries.items()
        if str(k).strip() and isinstance(v, str) and v.strip()
    }


def _write_store_unlocked(root: Path, entries: dict[str, str]) -> None:
    payload = {"version": 1, "entries": entries}
    _atomic_write_text(_secrets_path(root), json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def set_secret(root: Path, slot: str, plaintext: str) -> dict:
    key = str(slot or "").strip().lower()
    if not key:
        raise SecretStoreError("密钥槽位名称不能为空")
    value = str(plaintext or "").strip()
    if not value:
        raise SecretStoreError("API Key 不能为空")
    with _secret_lock(root):
        entries = _read_store_unlocked(root)
        token = _encrypt_text_unlocked(root, value)
        entries[key] = token
        _write_store_unlocked(root, entries)
    scheme = "dpapi" if token.startswith(DPAPI_PREFIX) else "v1"
    return {"configured": True, "hint": mask_secret(value), "scheme": scheme}


def get_secret(root: Path, slot: str) -> str:
    key = str(slot or "").strip().lower()
    if not key:
        return ""
    with _secret_lock(root):
        entries = _read_store_unlocked(root)
        token = entries.get(key)
        if not token:
            return ""
        return _decrypt_text_unlocked(root, token)


def delete_secret(root: Path, slot: str) -> bool:
    key = str(slot or "").strip().lower()
    if not key:
        return False
    with _secret_lock(root):
        entries = _read_store_unlocked(root)
        if key not in entries:
            return False
        del entries[key]
        _write_store_unlocked(root, entries)
        return True


def describe_secrets(root: Path) -> dict[str, dict]:
    """返回所有密钥槽位的脱敏元信息（绝不返回明文或密文）。"""
    with _secret_lock(root):
        try:
            entries = _read_store_unlocked(root)
        except SecretStoreError as exc:
            return {
                slot: {
                    "configured": False,
                    "hint": "密钥文件损坏",
                    "scheme": "",
                    "error": str(exc),
                }
                for slot in SECRET_PROVIDERS
            }
        slots = list(SECRET_PROVIDERS)
        for k in entries:
            if k not in slots:
                slots.append(k)
        result: dict[str, dict] = {}
        for slot in slots:
            token = entries.get(slot, "")
            if not token:
                result[slot] = {"configured": False, "hint": "", "scheme": ""}
                continue
            scheme = "dpapi" if token.startswith(DPAPI_PREFIX) else ("v1" if token.startswith(V1_PREFIX) else "unknown")
            try:
                plain = _decrypt_text_unlocked(root, token)
                result[slot] = {
                    "configured": bool(plain),
                    "hint": mask_secret(plain),
                    "scheme": scheme,
                }
            except SecretStoreError as exc:
                result[slot] = {
                    "configured": True,
                    "hint": "需重新输入",
                    "scheme": scheme,
                    "error": str(exc),
                }
        return result
