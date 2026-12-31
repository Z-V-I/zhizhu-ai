"""登录态时长：把当前会话的 refreshToken 换成"到期时间按用户选的来"的新卡。

## 背景（给以后接手的人）

站点登录态 = LibreChat 的 refreshToken（httpOnly cookie）+ Mongo sessions 那一行。
两处都管有效期：

  · sessions.expiration   —— 决定"这次登录还能不能换到 access token"
  · refreshToken 这个 JWT 的 exp —— 也必须够长，LibreChat 刷新时会校验 payload.exp

LibreChat 的默认是 7 天（REFRESH_TOKEN_EXPIRY 未配时 DEFAULT_REFRESH_TOKEN_EXPIRY
= 604800000ms），而且**每次刷新不延长**（setAuthTokens 直接沿用 session.expiration）。
所以要支持 1h / 1d / 7d / 1m / 永久，只能由我们这边改 sessions.expiration，
再用 JWT_REFRESH_SECRET 重签一个 exp 对得上的 refreshToken，并同步
sessions.refreshTokenHash（LibreChat 存的是 sha256(token) 的 hex）。

之后 LibreChat 每次 /api/auth/refresh 都会沿用 session.expiration 重签，
所以用户选的时长会一直保持，直到主动注销或会话过期。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timezone
from email.utils import formatdate
from typing import Any, Optional

from . import mg

# 选项 → 秒。forever 用 10 年（浏览器 cookie 上限 400 天，但每次刷新都会续到
# session.expiration，也就是说只要还在用就一直有效 —— 等价"永久，除非主动注销"）。
TTL_CHOICES: dict[str, int] = {
    "1h": 3600,
    "1d": 86400,
    "7d": 7 * 86400,
    "1m": 30 * 86400,
    "forever": 10 * 365 * 86400,
}
TTL_LABELS = {"1h": "1 小时", "1d": "1 天", "7d": "7 天", "1m": "1 个月", "forever": "永久"}


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(raw: str) -> bytes:
    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))


def _secret() -> str:
    return os.getenv("JWT_REFRESH_SECRET", "")


def verify_refresh(token: str) -> Optional[dict[str, Any]]:
    """校验 refreshToken 的签名与 exp（与 LibreChat 同密钥 HS256）。"""
    try:
        head, body, sig = token.split(".")
    except ValueError:
        return None
    secret = _secret()
    if not secret:
        return None
    expected = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    try:
        if not hmac.compare_digest(_b64d(sig), expected):
            return None
        payload = json.loads(_b64d(body))
    except Exception:  # noqa: BLE001
        return None
    exp = payload.get("exp")
    if exp and float(exp) < time.time():
        return None
    return payload


def sign_refresh(user_id: str, session_id: str, exp_ts: float) -> str:
    """按 LibreChat 的口径签一个 refreshToken：{id, sessionId, iat, exp} / HS256。"""
    header = _b64e(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64e(
        json.dumps(
            {"id": user_id, "sessionId": session_id, "iat": int(time.time()), "exp": int(exp_ts)},
            separators=(",", ":"),
        ).encode()
    )
    sig = _b64e(
        hmac.new(_secret().encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
    )
    return f"{header}.{payload}.{sig}"


def cookie_header(name: str, value: str, expires_ts: float, *, http_only: bool = True) -> str:
    """拼一条 Set-Cookie。LibreChat 用 sameSite=strict + httpOnly + secure。"""
    parts = [f"{name}={value}", "Path=/", f"Expires={formatdate(expires_ts, usegmt=True)}"]
    if http_only:
        parts.append("HttpOnly")
    parts.append("Secure")
    parts.append("SameSite=Strict")
    return "; ".join(parts)


def apply_ttl(refresh_token: str, ttl_key: str) -> Optional[dict[str, Any]]:
    """给当前会话换一张新卡。

    返回 {refresh_token, expires_ts, user_id, session_id, ttl_key, ttl_seconds}；失败 None。
    """
    ttl = TTL_CHOICES.get(str(ttl_key or "").strip())
    if not ttl:
        return None
    payload = verify_refresh(refresh_token)
    if payload:
        sid = str(payload.get("sessionId") or "")
        info = mg.session_by_id(sid) if sid else None
    else:
        info = mg.session_info(refresh_token)
    if not info or not info.get("session_id"):
        return None
    uid = str(info.get("user_id") or (payload or {}).get("id") or "")
    if not uid:
        return None

    exp_ts = time.time() + ttl
    when = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
    if not mg.set_session_expiration(info["session_id"], when):
        return None
    new_token = sign_refresh(uid, info["session_id"], exp_ts)
    mg.set_session_hash(info["session_id"], new_token)
    return {
        "refresh_token": new_token,
        "expires_ts": exp_ts,
        "user_id": uid,
        "session_id": info["session_id"],
        "ttl_key": ttl_key,
        "ttl_seconds": ttl,
    }
