"""敏感配置值落盘加密（Windows DPAPI，stdlib ctypes 实现）。

范围：当前仅 feishu_app_secret（P3）。密文格式 ``enc:dpapi:<base64>``。

设计约束：
  * requirements 精确锁定（==）且无 cryptography/pywin32 —— 不引入新依赖
    （test_declared_dependencies 护栏），用 ctypes 直调 crypt32。
  * DPAPI 绑定当前 Windows 用户：密文拷到别的机器/用户无法解密。
  * unprotect 前缀感知：存量明文原样返回（兼容未迁移的旧 config）。
  * 解密失败 fail-visible：记 error 并原样返回密文 —— 让上游飞书鉴权
    报"凭据无效"暴露问题，而不是静默置空导致通知悄悄失效。
  * 非 Windows 平台：protect 原样返回 + warning（不假加密）；加密失败
    同样回退明文 + error（加密是加固，不是功能前提，不阻断通知）。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_PREFIX = "enc:dpapi:"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


def is_protected(value: str) -> bool:
    """值是否已是本模块的密文格式。"""
    return isinstance(value, str) and value.startswith(_PREFIX)


def _dpapi(data: bytes, protect: bool) -> bytes:
    """CryptProtectData / CryptUnprotectData（当前用户作用域，无附加熵）。"""
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = DATA_BLOB(len(data), buf)
    blob_out = DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(
        ctypes.byref(blob_in), None, None, None, None,
        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out),
    )
    if not ok:
        raise ctypes.WinError(ctypes.windll.kernel32.GetLastError())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def protect(plaintext: str) -> str:
    """明文 → ``enc:dpapi:<b64>``。空值/已是密文原样返回（幂等）。

    非 Windows 或加密失败：原样返回明文 + 日志（不假加密、不阻断）。
    """
    if not plaintext:
        return ""
    if is_protected(plaintext):
        return plaintext
    if sys.platform != "win32":
        logger.warning(
            "secret_store: 非 Windows 平台无 DPAPI，secret 将以明文落盘"
        )
        return plaintext
    try:
        enc = _dpapi(plaintext.encode("utf-8"), protect=True)
    except Exception as e:
        logger.error(
            f"secret_store: DPAPI 加密失败，回退明文落盘: {type(e).__name__}: {e}"
        )
        return plaintext
    return _PREFIX + base64.b64encode(enc).decode("ascii")


def unprotect(value: str) -> str:
    """密文 → 明文；存量明文/空值原样返回（前缀感知，兼容旧 config）。

    解密失败（换机/换用户/密文损坏）：记 error 并原样返回密文，
    让上游鉴权错误暴露问题（fail-visible，不静默置空）。
    """
    if not is_protected(value):
        return value
    if sys.platform != "win32":
        logger.error(
            "secret_store: 非 Windows 平台无法解密 DPAPI 密文（原样返回）"
        )
        return value
    try:
        raw = base64.b64decode(value[len(_PREFIX):], validate=True)
        return _dpapi(raw, protect=False).decode("utf-8")
    except Exception as e:
        logger.error(
            f"secret_store: DPAPI 解密失败（非当前用户/机器或密文损坏）: "
            f"{type(e).__name__}: {e}"
        )
        return value


def migrate_json_secret(path: Path, key: str, *, env_key: str | None = None) -> bool:
    """一次性迁移：JSON 配置文件中 ``key`` 的存量明文 → DPAPI 密文。

    幂等：已加密/空值/文件不存在/非法 JSON → False。
    非 Windows 或加密失败（protect 原样返回）→ 不写盘 → False。
    原子写（tmp + replace），失败抛异常由调用端兜底（不阻塞启动）。
    ``env_key`` 非空时同步更新环境变量（与 config 的 env 覆盖口径一致）。
    """
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        return False
    if not isinstance(data, dict):
        return False
    raw = str(data.get(key, "")).strip()
    if not raw or is_protected(raw):
        return False
    enc = protect(raw)
    if enc == raw:
        return False
    data[key] = enc
    tmp = path.with_suffix(f".json.tmp.{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        tmp.replace(path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if env_key:
        os.environ[env_key] = enc
    logger.info(f"{key} 已迁移为 DPAPI 密文（值不落日志）")
    return True