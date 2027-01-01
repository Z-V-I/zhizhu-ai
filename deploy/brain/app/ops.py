"""运营后台 API（/api/ops/*）。

为什么另起一个前缀而不是塞进 /api/admin：
  LibreChat 自己也占了 /api/admin/*（角色、用户配置），
  在 Caddy 上把整个前缀转给 brain 会把它的管理接口全部 404。
  /api/ops 是"运营"（ops）专属通道，不会撞。

权限模型只有一条：任何 /api/ops/* 都要求后台会话 token。
唯一的例外是注册与邀请码校验（/api/ops/public/*），它们本来就是给未登录用户用的。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import string
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from typing import Any, Optional

import httpx
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from . import auth, db, ima, ima_sync, llm, memory_build, mg, providers, store
from .config import settings

log = logging.getLogger("brain.ops")

router = APIRouter()
CONSOLE = Path(__file__).with_name("console.html")
# console.html 里预留的插槽。统计脚本在响应时按环境变量填进去 ——
# 直接写死在 HTML 里的话，开源出去的版本会带着别人家的站点 id。
UMAMI_SLOT = "<!--UMAMI-->"

API_INTERNAL = os.getenv("API_INTERNAL", "http://api:3080")
TURNSTILE_SECRET = os.getenv("TURNSTILE_SECRET", "")
TURNSTILE_SITE_KEY = os.getenv("TURNSTILE_SITE_KEY", "")


# ---------------- 页面 ----------------

@router.get("/console")
async def console_page():
    if not CONSOLE.exists():
        raise HTTPException(500, "console.html 丢了")
    # 统计脚本从环境变量拼：这样开源版里 console.html 不含任何第三方站点 id，
    # 站长填了 UMF_UMAMI_* 才有埋点，不填就是一个空串（页面照常）。
    html = CONSOLE.read_text(encoding="utf-8")
    src = (os.getenv("UMF_UMAMI_SRC") or "").strip()
    site = (os.getenv("UMF_UMAMI_ID") or "").strip()
    tag = (
        f'<script defer src="{src}" data-website-id="{site}"></script>'
        if src and site
        else ""
    )
    html = html.replace(UMAMI_SLOT, tag, 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@router.get("/admin")
async def legacy_admin():
    """/admin 是老入口（只配模型）。现在整套后台在 /console，直接跳过去。"""
    return RedirectResponse("/console#/models", status_code=307)


def _tags(v: Any) -> list[str]:
    """asyncpg 把 jsonb 读成字符串，这里统一成数组给前端。"""
    if isinstance(v, list):
        return v
    try:
        out = json.loads(v) if isinstance(v, str) else []
        return out if isinstance(out, list) else []
    except Exception:  # noqa: BLE001
        return []


# ---------------- 鉴权依赖 ----------------

def _ip(request: Request) -> str:
    # CF 在前面，真实 IP 在 CF-Connecting-IP；直连时退回 client.host
    return (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "")
    )


async def _me(request: Request) -> dict[str, Any]:
    token = request.headers.get("x-ops-token") or ""
    me = await auth.whoami(token)
    if not me:
        raise HTTPException(401, "后台会话已过期，请重新登录")
    return me


# ---------------- 登录 ----------------

@router.post("/api/ops/auth/login")
async def login(request: Request):
    body = await request.json()
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    ip, ua = _ip(request), request.headers.get("user-agent", "")

    if not username or not password:
        raise HTTPException(400, "账号和密码都要填")

    me = await auth.verify(username, password)
    if not me:
        await auth.log_login("admin", False, username, "账号或密码不对", ip, ua)
        raise HTTPException(401, "账号或密码不对")

    token = await auth.create_session(username, ip, ua)
    await auth.log_login("admin", True, username, "", ip, ua)
    return {"token": token, "user": me}


@router.post("/api/ops/auth/logout")
async def logout(request: Request):
    token = request.headers.get("x-ops-token") or ""
    if token:
        await auth.drop_session(token)
    return {"ok": True}


@router.get("/api/ops/me")
async def me(request: Request):
    return await _me(request)


@router.post("/api/ops/password")
async def password(request: Request):
    me = await _me(request)
    body = await request.json()
    old = str(body.get("old") or "")
    new = str(body.get("new") or "")
    if len(new) < 8:
        raise HTTPException(400, "新密码至少 8 位")
    if not await auth.change_password(me["username"], old, new):
        raise HTTPException(400, "原密码不对")
    return {"ok": True, "relogin": True}


# ---------------- 邀请码 ----------------

def _gen_code() -> str:
    # 去掉容易看错的 0/O/1/I/l，邀请码可能被手抄或念出来
    alphabet = "".join(c for c in string.ascii_uppercase + string.digits if c not in "0O1IL")
    raw = "".join(secrets.choice(alphabet) for _ in range(10))
    return f"{raw[:5]}-{raw[5:]}"


@router.get("/api/ops/invites")
async def list_invites(request: Request):
    await _me(request)
    rows = await db.fetch(
        """SELECT code, nickname, nickname_now, note, created_at, expires_at, used_at,
                  used_by, used_email, revoked, auto_email, (pw_enc IS NOT NULL AND pw_enc <> '') AS has_pw
           FROM invites ORDER BY created_at DESC LIMIT 300"""
    )
    out = [dict(r) for r in rows]

    # 「已使用」不等于「这个人还在」。账号被删之后邀请码记录会留下来，
    # 面板上看起来是"已注册"，但那个人根本登录不了 —— 站长会以为是码坏了。
    # 所以这里补一个 alive 字段，让前端能区分三种状态：
    #   used_at 空            → 可用
    #   used_at 有、alive 真  → 已注册（不可删，审计要用）
    #   used_at 有、alive 假  → 账号已删除（可以删，也不该再显示成"已注册"）
    alive: dict[str, bool] = {}
    ids = [r["used_by"] for r in out if r.get("used_by")]
    if ids and mg.ready():
        try:
            found = await asyncio.to_thread(mg.existing_ids, ids)
            alive = {uid: (uid in found) for uid in ids}
        except Exception as exc:  # noqa: BLE001
            # 查不到就当作"还在"——宁可少给一个删除按钮，也不要误删审计记录
            log.warning("invite alive check failed: %s", exc)
            alive = {uid: True for uid in ids}

    for r in out:
        uid = r.get("used_by")
        if uid:
            r["alive"] = alive.get(uid, True)
        else:
            r["alive"] = None
        # bound = 已经注册成账号（之后这个码就是登录码，不再受过期时间限制）
        r["bound"] = bool(r.get("used_at") and r.get("auto_email") and r.get("has_pw"))
        # 已绑定账号的码等同登录码，过期时间不再生效（与 invite_login / qr_login 口径一致），
        # 后台列表也不能给它打「已过期」标签。
        r["expired"] = bool((not r["bound"]) and r["expires_at"] and r["expires_at"] < datetime.now(timezone.utc))
        # 「当前昵称」：用户在站里改过就用新的，没改过就等于原始昵称
        r["nickname_now"] = r.get("nickname_now") or r.get("nickname") or ""
    return {"invites": out}


@router.post("/api/ops/invites")
async def create_invite(request: Request):
    """建邀请码。`code` 传了就用手输的，不传就自动生成。"""
    me = await _me(request)
    body = await request.json()
    nickname = str(body.get("nickname") or "").strip()
    note = str(body.get("note") or "").strip()
    days = int(body.get("expires_days") or 0)
    raw_code = str(body.get("code") or "").strip()
    custom = _norm_invite_code(raw_code)
    if not nickname:
        raise HTTPException(400, "请填写这个人的昵称（注册时要对上）")
    # LibreChat 对 name 有 min(3) 校验。中文两个字（如"小林"）就会被拒，
    # 与其让朋友注册时报错，不如在这里就拦住，说清楚要求。
    if len(nickname) < 3:
        raise HTTPException(400, "昵称至少 3 个字符（中文两字名会被注册接口拒绝，可写成「小林同学」）")

    # 手输邀请码：校验 → 查重 → 用原样（大写、去分隔符后统一格式）
    if custom:
        # 先判字符集，再判长度。反过来的话，输了一串汉字会被剥成空串，
        # 报"至少 4 个字符"——用户会以为是长度问题，改半天还是错。
        if raw_code and not re.fullmatch(r"[A-Za-z0-9\-\s]+", raw_code):
            raise HTTPException(400, "只能用字母、数字和短横线（-），不能有汉字或其它符号")
        if len(custom) < 4:
            raise HTTPException(400, "邀请码至少 4 个字符")
        if len(custom) > 32:
            raise HTTPException(400, "邀请码最长 32 个字符")
        if not re.fullmatch(r"[A-Z0-9\-]+", custom):
            raise HTTPException(400, "只能用字母、数字和短横线（-）")
        # 库里按大写存，登录时也归一成大写，两边口径必须一致
        code = custom
        dup = await db.fetchrow("SELECT code FROM invites WHERE code = $1", code)
        if dup:
            raise HTTPException(409, f"邀请码「{code}」已经存在了，换一个")
    else:
        code = _gen_code()
        # 自动生成的撞了库（概率极低）就再摇一次，别把错误抛给用户
        for _ in range(5):
            dup = await db.fetchrow("SELECT code FROM invites WHERE code = $1", code)
            if not dup:
                break
            code = _gen_code()

    expires = datetime.now(timezone.utc) + timedelta(days=days) if days > 0 else None
    await db.execute(
        """INSERT INTO invites (code, nickname, note, created_by, expires_at)
           VALUES ($1, $2, $3, $4, $5)""",
        code,
        nickname,
        note,
        me["username"],
        expires,
    )
    return {"ok": True, "code": code, "nickname": nickname, "expires_at": expires, "custom": bool(custom)}


@router.post("/api/ops/invites/{code}/revoke")
async def revoke_invite(code: str, request: Request):
    """作废邀请码。**并且立刻把用这个码的人踢下线。**

    为什么必须一起做：只把码标成 revoked，只能拦住"下一次登录"；
    已经在用的设备还能靠 refreshToken 续命好几天。对"收回访问权"这个动作来说，
    "过几天才失效"等于没做。删掉他的 sessions，下一次换 token 就 401。
    """
    await _me(request)
    row = await db.fetchrow("SELECT used_by, auto_email FROM invites WHERE code = $1", code)
    await db.execute("UPDATE invites SET revoked = true WHERE code = $1", code)
    kicked = 0
    if row and row["used_by"] and mg.ready():
        kicked = await asyncio.to_thread(mg.kick_sessions, row["used_by"])
    return {"ok": True, "kicked_sessions": kicked}


@router.delete("/api/ops/invites/{code}")
async def delete_invite(code: str, request: Request):
    """删邀请码。规则只有一条：**账号还在的不许删**。

    之前是"用过的都不许删（审计需要）"，但账号被删之后邀请码会变成孤儿记录 ——
    面板上显示"已注册"，站长却怎么都登不进去，还以为码坏了。
    这种情况留着没有审计价值（人已经不存在了），应该允许删除。

    所以判据从"有没有 used_at"改成"账号还在不在"：
      · 没用过                        → 删
      · 用过、但 used_by 的用户已不存在 → 删（孤儿记录）
      · 用过、账号还在                 → 拒绝，并说明原因
    """
    await _me(request)
    row = await db.fetchrow("SELECT used_at, used_by FROM invites WHERE code = $1", code)
    if row is None:
        raise HTTPException(404, "没有这个邀请码")
    if row["used_at"] and row["used_by"] and mg.ready():
        found = await asyncio.to_thread(mg.existing_ids, [row["used_by"]])
        if row["used_by"] in found:
            raise HTTPException(400, "这个邀请码已经注册成了账号，删了会丢审计线索。要收回访问权请用「停用」。")
    await db.execute("DELETE FROM invites WHERE code = $1", code)
    return {"ok": True}


# ---------------- 注册（公开，带邀请码 + Turnstile） ----------------

async def _turnstile_ok(token: str, ip: str) -> tuple[bool, str]:
    """校验 CF Turnstile。没配 secret 时直接放行（本地/未接入阶段）。"""
    if not TURNSTILE_SECRET:
        return True, "turnstile-disabled"
    if not token:
        return False, "缺少人机验证"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                data={"secret": TURNSTILE_SECRET, "response": token, "remoteip": ip},
            )
        data = r.json()
        if data.get("success"):
            return True, ""
        return False, "人机验证未通过"
    except Exception as exc:  # noqa: BLE001
        log.warning("turnstile verify failed: %s", exc)
        return False, "人机验证服务不可用"


@router.post("/api/ops/public/clientlog")
async def client_log(request: Request):
    """前端错误上报。只记日志，不落库 —— 这是排查工具，不是业务数据。

    为什么要它：前端裁剪层跑在别人的构建产物上，出错时浏览器里只留一片空白，
    远程看不到 console。把 error.message + stack 送回服务端是唯一可行的取证手段。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return {"ok": False}
    # 排查期需要完整上下文（DOM 结构 dump 会长达几千字）。
    # 400 太短，会把关键字段切掉，反而浪费一轮往返。
    msg = str(body.get("message") or "")[:4000]
    stack = str(body.get("stack") or "")[:1500]
    where = str(body.get("where") or "")[:120]
    log.warning("[client] %s | %s | %s", where, msg, stack.replace("\n", " <- "))
    return {"ok": True}


@router.get("/api/ops/public/config")
async def public_config():
    """登录页需要知道 Turnstile 的 site key。"""
    return {
        "invite_required": True,
        "mode": "invite-login",
        "turnstile_site_key": TURNSTILE_SITE_KEY,
    }


# ---------------- 邀请码登录（公开） ----------------
#
# 2026-11 改版：站点只对朋友开放，不开放自助注册。
# 邀请码就是通行证 —— 第一次被使用时自动建号，之后同一个码就是登录凭证。
# 这样 /login 上只需要一个输入框，朋友不用记邮箱、也不用记密码；
# 想收回某人的访问权，后台把码作废即可。

INVITE_EMAIL_DOMAIN = os.getenv("INVITE_EMAIL_DOMAIN", "invite.local")

# 试码限速。10 位码的空间够大，但一个不限速的公开接口
# 等于把服务器借给别人压测上游注册/登录。
_INV_TRIES: dict[str, list[float]] = {}
INV_TRIES_MAX = 20
INV_TRIES_WINDOW = 600


def _norm_invite_code(raw: Any) -> str:
    """归一化邀请码：小写、漏掉中间连字符、带空格都算对。

    ★ 只在"用户自己没写连字符的 10 位码"上补回 XXXXX-XXXXX。
      以前是无条件按长度 10 就插 —— 于是站长手输 `ABTEST-2026`
      （正好 10 个字母数字）会被悄悄改成 `ABTES-T2026`，
      他给朋友的码和库里存的码不一致，谁也进不来。
      现在先看原文有没有连字符：有就保留原样，只做大写化和去空格。
    """
    raw_s = str(raw or "").strip().upper()
    had_dash = "-" in raw_s
    s = "".join(ch for ch in raw_s if ch.isalnum())
    if not had_dash and len(s) == 10:
        return s[:5] + "-" + s[5:]
    if had_dash:
        # 保留原有的分段位置，只清掉多余空白与非法字符
        cleaned = "".join(ch for ch in raw_s if ch.isalnum() or ch == "-")
        return re.sub(r"-{2,}", "-", cleaned).strip("-")
    return s


def _invite_rate_ok(ip: str) -> bool:
    now = time.time()
    arr = [t for t in _INV_TRIES.get(ip, []) if now - t < INV_TRIES_WINDOW]
    _INV_TRIES[ip] = arr
    if len(_INV_TRIES) > 5000:  # 别让字典无限长
        for k in list(_INV_TRIES)[:2500]:
            _INV_TRIES.pop(k, None)
    return len(arr) < INV_TRIES_MAX


def _invite_rate_hit(ip: str) -> None:
    _INV_TRIES.setdefault(ip, []).append(time.time())


def _invite_bound(row) -> bool:
    """这个码是不是已经注册成账号了（之后它就是"登录码"，不再过期）。

    ★ 2026-12 修：以前 used_at 之后 expires_at 仍然生效，结果
      "码已经注册过、人也用了一周"，第八天再输同一个码就报
      「邀请码已过期」—— 朋友以为账号没了，后台却只看到一条过期记录。
      过期时间只该管"首次注册"，绑定账号之后它等同于密码，
      作废的唯一方式是 revoked（后台停用 / 用户自己改密码）。
    """
    try:
        return bool(row["used_at"] and row["auto_email"] and row["pw_enc"])
    except Exception:  # noqa: BLE001
        return False


@router.post("/api/ops/public/invite-login")
async def invite_login(request: Request):
    """邀请码 → 会话。

    校验顺序：人机验证 → 限速 → 码本身 → 建号/登录。
    人机验证放在最前面，否则机器人可以拿无效码把注册接口刷爆。
    """
    body = await request.json()
    ip = _ip(request)
    ua = request.headers.get("user-agent", "umf")[:300]

    if not _invite_rate_ok(ip):
        raise HTTPException(429, "尝试太频繁，请过一会儿再试")
    _invite_rate_hit(ip)

    ok, why = await _turnstile_ok(
        str(body.get("turnstileToken") or body.get("cf-turnstile-response") or ""), ip
    )
    if not ok:
        raise HTTPException(400, why)

    code = _norm_invite_code(body.get("code") or body.get("inviteCode"))
    if not code:
        raise HTTPException(400, "请输入邀请码")

    row = await db.fetchrow("SELECT * FROM invites WHERE code = $1", code)
    if not row:
        await auth.log_login("user", False, "", f"邀请码不存在: {code}", ip, ua)
        raise HTTPException(404, "邀请码不存在")
    if row["revoked"]:
        await auth.log_login("user", False, "", f"邀请码已作废: {code}", ip, ua)
        raise HTTPException(403, "邀请码已作废")
    if not _invite_bound(row) and row["expires_at"] and row["expires_at"] < datetime.now(timezone.utc):
        await auth.log_login("user", False, "", f"邀请码已过期: {code}", ip, ua)
        raise HTTPException(403, "邀请码已过期")

    return await _grant_access(row, ip, ua, "邀请码登录")


async def _grant_access(row, ip: str, ua: str, how: str = "邀请码登录"):
    """邀请码 → 会话。手动输码与扫码登录共用这一段。

    ★ 为什么必须共用：两条入口要产生**完全一样**的账号与凭据回存。
      复制一份的后果是"扫码建的号，后来手输码登不进去"，
      而且只会在朋友那边复现，自己永远看不到。
    """
    code = row["code"]

    # ---------- 第一次使用：用码建号 ----------
    email = row["auto_email"] or ""
    password = providers.decrypt_key(row["pw_enc"] or "") if row["pw_enc"] else ""

    if not email or not password:
        if row["used_at"]:
            # 老机制下注册过的码：账号是朋友自己填的邮箱密码，我们无从得知。
            raise HTTPException(409, "这个邀请码绑定的是早期账号，请改用邮箱密码登录")

        email = f"{code.replace('-', '').lower()}@{INVITE_EMAIL_DOMAIN}"
        password = secrets.token_urlsafe(24)
        name = str(row["nickname"] or "").strip()
        # 上游 name 有 min(3)，中文两字名会被拒（创建时已拦，这里兜历史数据）
        if len(name) < 3:
            name = (name + "同学")[:8] or "朋友"

        payload = {"email": email, "password": password, "confirm_password": password, "name": name}
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.post(
                    f"{API_INTERNAL}/api/auth/register",
                    json=payload,
                    headers={"user-agent": ua, "content-type": "application/json"},
                )
        except Exception as exc:  # noqa: BLE001
            log.error("invite register upstream failed: %s", exc)
            raise HTTPException(502, "建号服务暂时不可用，请稍后再试")

        if r.status_code >= 300:
            detail = ""
            try:
                detail = (r.json() or {}).get("message", "")
            except Exception:  # noqa: BLE001
                detail = r.text[:160]
            log.warning("invite %s register failed: %s %s", code, r.status_code, detail)
            raise HTTPException(400, detail or "这个邀请码没能建号，请联系管理员")

        data = r.json() if r.content else {}
        uid = ((data.get("user") or {}).get("_id")) or ""
        # 凭据回存：下次凭同一个码登录要靠它。
        # 加密存（Fernet），和厂商密钥同一套机制 —— 库被看到也不至于直接登录。
        await db.execute(
            """UPDATE invites
                  SET auto_email = $2, pw_enc = $3, used_by = COALESCE(NULLIF(used_by, ''), $4),
                      used_email = COALESCE(used_email, $2)
                WHERE code = $1""",
            code,
            email,
            providers.encrypt_key(password),
            uid,
        )
        log.info("invite %s created account %s", code, email)

    # ---------- 登录 ----------
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(
                f"{API_INTERNAL}/api/auth/login",
                json={"email": email, "password": password},
                headers={"user-agent": ua, "content-type": "application/json"},
            )
    except Exception as exc:  # noqa: BLE001
        log.error("invite login upstream failed: %s", exc)
        raise HTTPException(502, "登录服务暂时不可用，请稍后再试")

    if r.status_code >= 300:
        await auth.log_login("user", False, email, f"{how}失败 HTTP {r.status_code}", ip, ua)
        log.warning("invite %s login failed: %s", code, r.text[:200])
        raise HTTPException(403, "这个邀请码暂时登不进来，请联系管理员")

    data = r.json() if r.content else {}
    user = data.get("user") or {}

    # 成功后才算"已使用"：建号成功但登录失败时，码还能重试。
    await db.execute(
        "UPDATE invites SET used_at = COALESCE(used_at, now()), used_by = COALESCE(NULLIF(used_by, ''), $2) WHERE code = $1",
        code,
        str(user.get("_id") or ""),
    )
    try:
        await auth.log_login("user", True, email, how, ip, ua, str(user.get("_id") or ""))
    except Exception:  # noqa: BLE001
        pass

    # 把上游的 Set-Cookie 原样转给浏览器。
    # 不这么做的话，前端拿到 200 也还是未登录 —— LibreChat 的会话就是这几个 cookie。
    resp = JSONResponse({"ok": True, "user": user})
    for c in r.headers.get_list("set-cookie"):
        resp.headers.append("set-cookie", c)
    return resp


# ---------------- 卡片海报底图 ----------------
#
# 站长给了一张现成海报，二维码要"贴"在它上面。底图放这里而不是 nginx 目录：
# web/app 是 extract-static.sh 的产物，每次重抽都会被 rm -rf 掉。
POSTER_FILE = Path(__file__).with_name("static") / "poster.jpg"


@router.get("/umf-ui/poster.jpg")
async def poster_image():
    if not POSTER_FILE.exists():
        raise HTTPException(404, "没有海报底图")
    # 底图是静态素材，允许浏览器缓存一天：它不会变，也没隐私
    return FileResponse(POSTER_FILE, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


# ---------------- 厂商图标（模型卡上的头像） ----------------
#
# 由 scripts/fetch-vendor-icons.py 生成，来源是 LobeHub / simple-icons 的
# 开源图标集（CC0/CC-BY），只做了一件事：把 currentColor 换成一个
# 在浅色和深色背景上都能辨认的固定品牌色。
#
# 为什么不用 <img> 直接引 CDN：站内用户在国内网络，jsdelivr 时快时慢，
# 图标加载不出来时模型卡会闪一下空白。放在自己的静态目录里，走同源 + 长缓存。
ICON_DIR = Path(__file__).with_name("static") / "icons"


@router.get("/umf-ui/icons/{name}.svg")
async def vendor_icon(name: str):
    # 只认 [a-z0-9]，不拼路径 —— 这样连 "../" 都不可能构造出来
    if not name.isalnum() or len(name) > 24:
        raise HTTPException(404, "没有这个图标")
    path = ICON_DIR / f"{name}.svg"
    if not path.exists():
        raise HTTPException(404, "没有这个图标")
    # 一周缓存：图标不会变，改了就换文件名或加 ?v=
    return FileResponse(
        path,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=604800"},
    )


# ---------------- 前端第三方库（本地静态文件） ----------------
# 数据统计板块用的 ECharts 放这里：不走 CDN（国内网络时快时慢），也不进
# web/app（那是 extract-static.sh 每次 rm -rf 的产物目录）。
VENDOR_DIR = Path(__file__).with_name("static") / "vendor"


@router.get("/umf-ui/vendor/{name}")
async def vendor_file(name: str):
    if not re.fullmatch(r"[a-z0-9.]{1,48}", name or "") or ".." in name:
        raise HTTPException(404, "没有这个文件")
    path = VENDOR_DIR / name
    if not path.is_file():
        raise HTTPException(404, "没有这个文件")
    media = "application/javascript" if name.endswith(".js") else "application/octet-stream"
    return FileResponse(path, media_type=media, headers={"Cache-Control": "public, max-age=604800"})


# ---------------- 二维码通行证（公开 + 后台） ----------------
# 站长要的是：后台点一下 → 出一张卡片（海报 + 二维码）→ 朋友扫码直接进站，
# 不用手打 10 位邀请码。卡片可以设有效期，过期自动失效。
#
# ★ 这里有个取舍，写在前面省得以后自己怀疑：
#   扫码登录**不走 Turnstile**。原因是人机验证要求用户先做一次交互，
#   而"扫码就进去"的整个价值就在于没有交互。取而代之的是三层门槛：
#     ① token 是 32 字节随机串（secrets.token_urlsafe），猜不出来
#     ② 有有效期 + 可单独作废，泄漏的是一张卡片而不是一个账号
#     ③ 每 IP 限速（见 _QR_TRIES），把"拿一堆 token 试"的成本拉到不可行
#   换句话说：手输码那条路靠人机验证防"未知的人"，
#   扫码这条路靠"凭证本身足够强"防"猜" —— 两件事不该用同一种手段。

_QR_TRIES: dict[str, list[float]] = {}
QR_TRIES_MAX = 40
QR_TRIES_WINDOW = 600


def _qr_rate_ok(ip: str) -> bool:
    now = time.time()
    arr = [t for t in _QR_TRIES.get(ip, []) if now - t < QR_TRIES_WINDOW]
    _QR_TRIES[ip] = arr
    if len(_QR_TRIES) > 5000:
        for k in list(_QR_TRIES)[:2500]:
            _QR_TRIES.pop(k, None)
    return len(arr) < QR_TRIES_MAX


def _base_url(request: Request) -> str:
    """拼对外地址。Caddy 会带 X-Forwarded-*，别用 request.base_url ——
    那拿到的是容器里的 http://brain:8000，扫出来是打不开的链接。"""
    proto = request.headers.get("x-forwarded-proto") or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    return f"{proto}://{host}".rstrip("/")


@router.post("/api/ops/invites/{code}/qr")
async def create_invite_qr(code: str, request: Request):
    """给某个邀请码生成一张二维码卡片（默认 24 小时）。"""
    await _me(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    code = _norm_invite_code(code)
    row = await db.fetchrow("SELECT code, revoked FROM invites WHERE code = $1", code)
    if not row:
        raise HTTPException(404, "邀请码不存在")
    if row["revoked"]:
        raise HTTPException(400, "这个邀请码已作废，先恢复再发卡片")

    # hours: 0 = 永久（站长自用）；上限 30 天，避免出现"三年后还能进"的卡
    try:
        hours = float(body.get("hours") or 24)
    except (TypeError, ValueError):
        hours = 24.0
    hours = max(0.0, min(hours, 24 * 30))
    expires = None
    if hours > 0:
        expires = datetime.now(timezone.utc) + timedelta(hours=hours)

    token = secrets.token_urlsafe(18)
    note = str(body.get("note") or "")[:80]
    await db.execute(
        """INSERT INTO invite_links (token, code, note, expires_at, created_by)
           VALUES ($1, $2, $3, $4, $5)""",
        token,
        code,
        note,
        expires,
        "admin",
    )
    return {
        "token": token,
        "code": code,
        "expires_at": expires.isoformat() if expires else None,
        "url": f"{_base_url(request)}/login?k={token}",
    }


@router.get("/api/ops/invites/{code}/qr")
async def list_invite_qr(code: str, request: Request):
    await _me(request)
    code = _norm_invite_code(code)
    rows = await db.fetch(
        """SELECT token, note, created_at, expires_at, revoked, used_at, hits
             FROM invite_links WHERE code = $1 ORDER BY created_at DESC LIMIT 40""",
        code,
    )
    base = _base_url(request)
    out = []
    for r in rows:
        d = dict(r)
        d["url"] = f"{base}/login?k={r['token']}"
        out.append(d)
    return {"links": out}


@router.post("/api/ops/qr/{token}/revoke")
async def revoke_qr(token: str, request: Request):
    await _me(request)
    await db.execute("UPDATE invite_links SET revoked = true WHERE token = $1", token)
    return {"ok": True}


@router.delete("/api/ops/qr/{token}")
async def delete_qr(token: str, request: Request):
    await _me(request)
    await db.execute("DELETE FROM invite_links WHERE token = $1", token)
    return {"ok": True}


@router.post("/api/ops/public/qr-login")
async def qr_login(request: Request):
    """扫卡片 → 会话。token 就是凭据，不需要邀请码，也不需要人机验证。"""
    body = await request.json()
    ip = _ip(request)
    ua = request.headers.get("user-agent", "umf")[:300]

    if not _qr_rate_ok(ip):
        raise HTTPException(429, "尝试太频繁，请过一会儿再试")
    _QR_TRIES.setdefault(ip, []).append(time.time())

    token = str(body.get("token") or body.get("k") or "").strip()
    if not token or len(token) < 16:
        raise HTTPException(404, "卡片无效")

    link = await db.fetchrow("SELECT * FROM invite_links WHERE token = $1", token)
    if not link:
        await auth.log_login("user", False, "", "二维码不存在", ip, ua)
        raise HTTPException(404, "这张卡片无效或已被删除")
    if link["revoked"]:
        await auth.log_login("user", False, "", "二维码已作废", ip, ua)
        raise HTTPException(403, "这张卡片已被作废")

    row = await db.fetchrow("SELECT * FROM invites WHERE code = $1", link["code"])
    if not row:
        raise HTTPException(404, "这张卡片对应的邀请码已不存在")
    if row["revoked"]:
        raise HTTPException(403, "这张卡片已被作废")
    bound = _invite_bound(row)
    if not bound and link["expires_at"] and link["expires_at"] < datetime.now(timezone.utc):
        await auth.log_login("user", False, "", "二维码已过期", ip, ua)
        raise HTTPException(403, "这张卡片已过期，请找站长要一张新的")
    if not bound and row["expires_at"] and row["expires_at"] < datetime.now(timezone.utc):
        raise HTTPException(403, "这张卡片已过期")

    # 先记一笔再登录：失败也要留下"有人拿这张卡试过"的痕迹
    await db.execute(
        "UPDATE invite_links SET hits = hits + 1, used_at = COALESCE(used_at, now()) WHERE token = $1",
        token,
    )
    return await _grant_access(row, ip, ua, "二维码登录")


@router.get("/api/ops/qr/{token}.svg")
async def qr_svg(token: str, request: Request, px: int = 8):
    """把 token 画成二维码 SVG。

    为什么返回 SVG 而不是 PNG：
      · 不需要 Pillow（镜像里没有，为一个二维码装整套图像库不值）
      · 海报是 768×1088 的位图，二维码放上去要按需缩放；
        SVG 在浏览器里缩放不糊，canvas 也愿意直接吃 <img src="*.svg">
    矩阵交给 qrcode 库算（RS 纠错 + 掩码选优），这里只负责拼路径。
    """
    import qrcode  # 懒导入：没装这个包不该影响整个后台启动

    px = max(2, min(int(px or 8), 24))
    url = f"{_base_url(request)}/login?k={token}"
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=1,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    m = qr.get_matrix()
    n = len(m)
    size = n * px
    # 一条 path 画完所有模块：几百个 <rect> 在移动端渲染明显更慢
    d = []
    for y, row in enumerate(m):
        x = 0
        while x < n:
            if row[x]:
                run = 1
                while x + run < n and row[x + run]:
                    run += 1
                d.append(f"M{x * px} {y * px}h{run * px}v{px}h{-run * px}z")
                x += run
            else:
                x += 1
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 {size} {size}" shape-rendering="crispEdges">'
        f'<rect width="{size}" height="{size}" fill="#ffffff"/>'
        f'<path d="{"".join(d)}" fill="#111111"/></svg>'
    )
    return Response(
        svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/ops/public/register")
async def public_register(request: Request):
    """自助注册已关闭。

    Caddy 仍把 /api/auth/register 转到这（否则就会漏给上游），
    所以这里必须明确拒绝 —— 否则等于留了一条绕过邀请码的后门。
    """
    log.info("blocked self-registration from %s", _ip(request))
    raise HTTPException(403, "自助注册已关闭，请用邀请码登录")


# ---------------- 用户 ----------------

@router.get("/api/ops/overview")
async def overview(request: Request):
    await _me(request)
    stats = {
        "users": 0,
        "invites_unused": 0,
        "invites_used": 0,
        "memories": 0,
        "logins_24h": 0,
        "mongo": mg.ready(),
    }
    try:
        row = await db.fetchrow("SELECT count(*) AS n FROM invites WHERE used_at IS NULL AND NOT revoked")
        stats["invites_unused"] = row["n"]
        row = await db.fetchrow("SELECT count(*) AS n FROM invites WHERE used_at IS NOT NULL")
        stats["invites_used"] = row["n"]
        row = await db.fetchrow("SELECT count(*) AS n FROM memories WHERE deleted_at IS NULL")
        stats["memories"] = row["n"]
        row = await db.fetchrow("SELECT count(*) AS n FROM login_events WHERE at > now() - interval '24 hours'")
        stats["logins_24h"] = row["n"]
    except Exception as exc:  # noqa: BLE001
        log.warning("overview stats failed: %s", exc)
    if mg.ready():
        stats["users"] = mg.user_count()
    return stats


@router.get("/api/ops/users")
async def users(request: Request, q: str = ""):
    await _me(request)
    if not mg.ready():
        return {"users": [], "mongo": False, "hint": "Mongo 未连接，用户列表不可用（模型与邀请码不受影响）"}

    people = mg.list_users(limit=300, q=q)
    # 每个用户带上记忆条数与最近登录，后台一眼能看出"谁在用、谁只是注册了"
    ids = [p["id"] for p in people]
    emails = sorted({p["email"] for p in people if p.get("email")})
    mem: dict[str, int] = {}
    last: dict[str, Any] = {}
    last_by_email: dict[str, Any] = {}
    bans: dict[str, Any] = {}
    changes: dict[str, list[dict[str, Any]]] = {}
    invites_of: dict[str, dict[str, Any]] = {}
    if ids:
        for r in await db.fetch(
            """SELECT user_id, count(*) AS n FROM memories
               WHERE deleted_at IS NULL AND user_id = ANY($1::text[]) GROUP BY user_id""",
            ids,
        ):
            mem[r["user_id"]] = r["n"]
        for r in await db.fetch(
            """SELECT DISTINCT ON (user_id) user_id, at, ip FROM login_events
               WHERE user_id = ANY($1::text[]) ORDER BY user_id, at DESC""",
            ids,
        ):
            last[r["user_id"]] = {"at": r["at"], "ip": r["ip"]}
        # 历史数据兜底：老记录（2026-12-31 之前）user_id 全是空，只有邮箱。
        # 按邮箱再查一遍，省得修好之后旧账号仍显示「从未」。
        if emails:
            for r in await db.fetch(
                """SELECT DISTINCT ON (email) email, at, ip FROM login_events
                   WHERE actor = 'user' AND user_id IS NULL AND email = ANY($1::text[])
                   ORDER BY email, at DESC""",
                emails,
            ):
                last_by_email[r["email"]] = {"at": r["at"], "ip": r["ip"]}
        # 停用状态：有 released_at 的是历史记录，不算停用
        for r in await db.fetch(
            """SELECT user_id, banned_at, note FROM user_bans
               WHERE released_at IS NULL AND user_id = ANY($1::text[])""",
            ids,
        ):
            bans[r["user_id"]] = {"at": r["banned_at"], "note": r["note"]}
        # 改昵称 / 改登录码 的日志（最近 8 条）
        for r in await db.fetch(
            """SELECT user_id, kind, old_value, new_value, actor, at FROM user_changes
               WHERE user_id = ANY($1::text[]) ORDER BY at DESC""",
            ids,
        ):
            changes.setdefault(r["user_id"], []).append(dict(r))
        # 原始昵称：注册时写在 invites.nickname 里，用户后来改了昵称也不会动它
        for r in await db.fetch(
            """SELECT used_by, code, nickname, nickname_now FROM invites
               WHERE used_by = ANY($1::text[])""",
            ids,
        ):
            invites_of[r["used_by"]] = {
                "code": r["code"],
                "orig_name": r["nickname"] or "",
                "code_nickname": r["nickname_now"] or "",
            }
    for p in people:
        p["memories"] = mem.get(p["id"], 0)
        p["last_login"] = last.get(p["id"]) or last_by_email.get(p.get("email") or "")
        p["banned"] = bans.get(p["id"])
        p["changes"] = changes.get(p["id"], [])[:8]
        inv = invites_of.get(p["id"]) or {}
        p["code"] = inv.get("code") or ""
        p["orig_name"] = inv.get("orig_name") or ""
    return {"users": people, "mongo": True}


# ---------------------------------------------------------------- 停用 / 恢复
#
# ★ 站长的原话："删除账号，但不是真把账号内容删掉，可以理解是禁止访问。"
#   所以这里一个 DELETE 都没有：对话、记忆、画像全留着，只是这个人进不来。
#   恢复按钮因此才有意义 —— 真删了就恢复不了。
#
# ★ 四条腿，必须全做，少一条就等于没封住（顺序也有讲究）：
#     ① 备份     —— 先拿到密码哈希。拿不到就中止，绝不"先封了再说"
#     ② 废密码    —— 改成 "!"，从此密码登录恒失败
#     ③ 踢会话    —— 删 Mongo 的 sessions，正在用的设备立刻掉线
#     ④ 作废邀请码 —— 手输的码和扫的二维码卡片一起废，否则换个浏览器又进来
#   第 ⑤ 条在网关（main.py）：按 X-UMF-User 拒绝模型请求。
#   那条是为了盖住"已经发出去的 access token 还有 15 分钟有效期"这个窗口。


@router.post("/api/ops/users/{uid}/ban")
async def ban_user(uid: str, request: Request):
    me = await _me(request)
    raw = await request.body()
    body = json.loads(raw) if raw else {}
    note = str(body.get("note") or "").strip()[:300]

    # ① 先备份。这一步失败就整体中止 —— 没有备份的封禁是不可逆的
    snap = await asyncio.to_thread(mg.auth_snapshot, uid)
    if snap is None:
        raise HTTPException(503, "读不到这个账号（Mongo 未连接或用户不存在），未做任何修改")

    email = snap["email"]
    codes = await db.fetch(
        "SELECT code, revoked FROM invites WHERE used_email = $1 OR auto_email = $1",
        email,
    )
    snapshot = {
        "password": snap["password"],
        "invites": [{"code": r["code"], "revoked": bool(r["revoked"])} for r in codes],
    }

    # ② 废密码
    if not await asyncio.to_thread(mg.set_password, uid, "!"):
        raise HTTPException(502, "改不动这个账号的密码，已中止（未记录封禁）")

    # ③ 踢下线
    kicked = await asyncio.to_thread(mg.kick_sessions, uid)

    # ④ 作废邀请码与二维码卡片
    if codes:
        await db.execute(
            "UPDATE invites SET revoked = true WHERE used_email = $1 OR auto_email = $1", email
        )
        await db.execute(
            """UPDATE invite_links SET revoked = true WHERE code IN
                 (SELECT code FROM invites WHERE used_email = $1 OR auto_email = $1)""",
            email,
        )

    await db.execute(
        """INSERT INTO user_bans (user_id, email, name, banned_by, note, snapshot)
           VALUES ($1, $2, $3, $4, $5, $6::jsonb)
           ON CONFLICT (user_id) DO UPDATE SET
             email = EXCLUDED.email, name = EXCLUDED.name,
             banned_at = now(), banned_by = EXCLUDED.banned_by,
             note = EXCLUDED.note, released_at = NULL, snapshot = EXCLUDED.snapshot""",
        uid,
        email,
        snap["name"],
        me["username"],
        note,
        json.dumps(snapshot, ensure_ascii=False),
    )
    await auth.log_login(
        "admin",
        True,
        username=f"停用 {email}",
        reason=f"by {me['username']}" + (f"｜{note}" if note else ""),
        ip=_ip(request),
        ua=request.headers.get("user-agent", ""),
    )
    log.info("banned %s (%s), kicked %d sessions, %d codes revoked", uid, email, kicked, len(codes))
    return {"ok": True, "kicked": kicked, "codes": len(codes)}


@router.post("/api/ops/users/{uid}/unban")
async def unban_user(uid: str, request: Request):
    """恢复。把密码和邀请码还原成封禁前的样子。

    ★ 邀请码只还原"原来没废的那些"。封禁前就已经用过的码不该因为解封而复活 ——
      那是两件不同的事（用过了 vs 被我废了）。
    """
    me = await _me(request)
    row = await db.fetchrow(
        "SELECT snapshot, email FROM user_bans WHERE user_id = $1 AND released_at IS NULL", uid
    )
    if not row:
        raise HTTPException(404, "这个账号没有被停用")

    snap = row["snapshot"]
    if isinstance(snap, str):
        try:
            snap = json.loads(snap or "{}")
        except Exception:  # noqa: BLE001
            snap = {}

    # ① 还原密码
    pwd = str(snap.get("password") or "")
    if pwd and not await asyncio.to_thread(mg.set_password, uid, pwd):
        raise HTTPException(502, "还原密码失败（Mongo 不可用），账号仍是停用状态")

    # ② 只把"我废掉的"那些码放回去
    back = 0
    for item in snap.get("invites") or []:
        if not item.get("revoked"):
            r = await db.execute("UPDATE invites SET revoked = false WHERE code = $1", item.get("code"))
            if r.endswith(" 1"):
                back += 1
    if back:
        await db.execute(
            """UPDATE invite_links SET revoked = false WHERE code IN
                 (SELECT code FROM invites WHERE used_email = $1 OR auto_email = $1)""",
            row["email"],
        )

    await db.execute("UPDATE user_bans SET released_at = now() WHERE user_id = $1", uid)
    await auth.log_login(
        "admin",
        True,
        username=f"恢复 {row['email']}",
        reason=f"by {me['username']}",
        ip=_ip(request),
        ua=request.headers.get("user-agent", ""),
    )
    log.info("unbanned %s (%s), %d codes restored", uid, row["email"], back)
    return {"ok": True, "codes": back}


@router.get("/api/ops/users/{uid}/conversations")
async def user_conversations(uid: str, request: Request):
    await _me(request)
    if not mg.ready():
        raise HTTPException(503, "Mongo 未连接")
    u = mg.get_user(uid)
    if not u:
        raise HTTPException(404, "用户不存在")
    # 详情页也要能看到"这人现在是不是被停用"，否则从列表点进来会以为是正常的
    b = await db.fetchrow(
        "SELECT banned_at, note FROM user_bans WHERE user_id = $1 AND released_at IS NULL", uid
    )
    u["banned"] = {"at": b["banned_at"], "note": b["note"]} if b else None
    return {"user": u, "conversations": mg.list_conversations(uid), "stats": mg.conversation_stats(uid)}


@router.get("/api/ops/users/{uid}/conversations/{cid}")
async def conversation_detail(uid: str, cid: str, request: Request):
    """只读。后台不发消息 —— 这里没有、也不会有任何写上游的调用。"""
    await _me(request)
    if not mg.ready():
        raise HTTPException(503, "Mongo 未连接")
    msgs = mg.conversation_messages(cid)
    summary, _covered = await store.get_summary(cid)
    return {
        "conversation_id": cid,
        "messages": msgs,
        "summary": summary,
        "compressed": bool(summary),
        "message_count": len(msgs),
    }


@router.get("/api/ops/users/{uid}/insight")
async def user_insight(uid: str, request: Request):
    """一个人的全部"可读"内容：画像 / 长期记忆 / 话题 / 时间线 / 短期上下文 / 评价。

    ★ 和用户自己的记忆板块共用 `memory_build.insight` —— 这是"两块看到的内容必须
      完全一样"的唯一保证。两边各写一份查询，迟早会漂移出"后台能看到、用户看不到"
      或者更糟的反向情况。这里只多做两件事：加 review、加 mongo 口径的统计。
    """
    await _me(request)
    data = await memory_build.insight(uid, with_review=True)
    stats = mg.conversation_stats(uid) if mg.ready() else {}
    if stats:
        data["stats"] = {**data.get("stats", {}), **stats}
    data["ima"] = {"available": False, "hint": "IMA 知识库当前未接入（无可用连接器）。接入后这里会变成对谈内容的语义检索。"}
    return data


@router.post("/api/ops/users/{uid}/memory/rebuild")
async def rebuild_memory(uid: str, request: Request):
    """后台触发"从历史对话整理记忆"。同一时间只跑一个（重复点不重复花钱）。"""
    await _me(request)
    raw = await request.body()
    body = json.loads(raw) if raw else {}
    cur = await memory_build.job_status(uid)
    if cur and cur["status"] == "running":
        return {"job_id": cur["id"], "running": True, "job": cur}
    job_id = await memory_build.rebuild(uid, force=bool(body.get("force")))
    return {"job_id": job_id, "running": True, "job": await memory_build.job_status(uid)}


@router.get("/api/ops/users/{uid}/memory/job")
async def memory_job(uid: str, request: Request):
    await _me(request)
    return {"job": await memory_build.job_status(uid)}


# ---------------------------------------------------------------- 代他更正
#
# 站长也有编辑/删除权，理由很实际：用户看到错误内容不一定会来找你，
# 但会截图发给你说"这什么乱七八糟的"。既然他找的是你，你就得能当场改掉。
#
# 关键点：这些接口写的是**同一条更正记录**（memory_corrections），
# 不区分是谁按的按钮 —— 对重新生成来说，"本人否认了这条"的效力是一样的。
# 在 note 里标是谁改的，事后能查。

def _edit_note(body: dict[str, Any], who: str) -> str:
    note = str(body.get("note") or "").strip()
    return (f"{note}｜{who}" if note else who)[:400]


@router.patch("/api/ops/users/{uid}/memories/{memory_id}")
async def ops_edit_memory(uid: str, memory_id: str, request: Request):
    me = await _me(request)
    body = await request.json()
    try:
        got = await store.update_memory(
            uid, memory_id, text=body.get("text"), layer=body.get("layer"),
            note=_edit_note(body, f"站长 {me['username']} 修改"),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not got:
        raise HTTPException(404, "not found")
    await memory_build.maybe_refresh_profile(uid, threshold=2)
    return {"ok": True, **got}


@router.delete("/api/ops/users/{uid}/memories/{memory_id}")
async def ops_delete_memory(uid: str, memory_id: str, request: Request):
    me = await _me(request)
    if not await store.delete_memory(uid, memory_id, note=f"站长 {me['username']} 删除"):
        raise HTTPException(404, "not found")
    await memory_build.maybe_refresh_profile(uid, threshold=2)
    return {"ok": True}


@router.patch("/api/ops/users/{uid}/topics/{topic_id}")
async def ops_edit_topic(uid: str, topic_id: str, request: Request):
    me = await _me(request)
    body = await request.json()
    got = await store.update_topic(
        uid, topic_id, title=body.get("title"), summary=body.get("summary"),
        note=_edit_note(body, f"站长 {me['username']} 修改"),
    )
    if not got:
        raise HTTPException(404, "not found")
    return {"ok": True, **got}


@router.delete("/api/ops/users/{uid}/topics/{topic_id}")
async def ops_delete_topic(uid: str, topic_id: str, request: Request):
    me = await _me(request)
    if not await store.delete_topic(uid, topic_id, note=f"站长 {me['username']} 删除"):
        raise HTTPException(404, "not found")
    return {"ok": True}


@router.patch("/api/ops/users/{uid}/digests/{conversation_id}")
async def ops_edit_digest(uid: str, conversation_id: str, request: Request):
    me = await _me(request)
    body = await request.json()
    got = await store.update_digest(
        uid, conversation_id, title=body.get("title"), one_line=body.get("one_line"),
        note=_edit_note(body, f"站长 {me['username']} 修改"),
    )
    if not got:
        raise HTTPException(404, "not found")
    return {"ok": True, **got}


@router.patch("/api/ops/users/{uid}/profile")
async def ops_edit_profile(uid: str, request: Request):
    me = await _me(request)
    body = await request.json()
    section = body.get("section")
    if section not in ("basics", "traits", "interests", "values", "ongoing"):
        raise HTTPException(400, "section 必须是 basics/traits/interests/values/ongoing 之一")
    prof = await store.update_profile_section(
        uid, section=section, items=body.get("items"), headline=body.get("headline"),
        note=_edit_note(body, f"站长 {me['username']} 修改"),
    )
    return {"ok": True, "profile": prof}


@router.get("/api/ops/users/{uid}/corrections")
async def ops_corrections(uid: str, request: Request):
    await _me(request)
    return {"corrections": await store.list_corrections(uid, limit=100)}


@router.post("/api/ops/users/{uid}/review")
async def make_review(uid: str, request: Request):
    """用便宜模型对这个人生成一段"评价"。按需触发，结果缓存。

    评价只基于数据，不做人格评判：写的是"这个人怎么用、关心什么、沟通习惯"。
    """
    await _me(request)
    raw = await request.body()
    body = json.loads(raw) if raw else {}
    force = bool(body.get("force"))

    if not force:
        row = await db.fetchrow(
            "SELECT summary, tags, generated_at FROM user_reviews WHERE user_id = $1", uid
        )
        if row:
            return {
                "summary": row["summary"],
                "tags": _tags(row["tags"]),
                "generated_at": row["generated_at"],
                "cached": True,
            }

    if not mg.ready():
        raise HTTPException(503, "Mongo 未连接，无法取到对话样本")

    texts = mg.recent_user_texts(uid, limit=100)
    profile = await store.get_profile(uid)
    mem = await db.fetch(
        """SELECT layer, text FROM memories WHERE user_id = $1 AND deleted_at IS NULL
           ORDER BY created_at DESC LIMIT 60""",
        uid,
    )
    stats = mg.conversation_stats(uid)
    u = mg.get_user(uid) or {}

    if not texts and not mem:
        raise HTTPException(400, "这个人还没有可分析的对话或记忆")

    prompt = (
        "只根据下面事实，用中文写一张用户卡片。禁止编造，禁止评价人品。\n"
        '只输出 JSON，不要解释：{"summary":"120字以内","tags":["3-6个短标签"]}\n'
        f"用户：{u.get('name') or u.get('email')}\n"
        f"对话 {stats.get('conversations')} 条 / 消息 {stats.get('messages')} 条\n"
        f"画像：{json.dumps(profile, ensure_ascii=False)[:1200]}\n"
        f"记忆：{json.dumps([r['text'] for r in mem], ensure_ascii=False)[:2400]}\n"
        f"最近发言：{json.dumps(texts[:60], ensure_ascii=False)[:3000]}"
    )

    # 这类"结构化输出"的调用会偶发返回空：思考型模型可能把 token 花在内联推理上，
    # 或 max_tokens 刚好卡在 JSON 之前。重试一次并把预算放宽，是唯一实用的兜底。
    reply = ""
    for attempt in range(2):
        try:
            reply = await llm.complete(
                settings.cheap_model, [{"role": "user", "content": prompt}], max_tokens=800 + 600 * attempt
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("review llm attempt %s failed: %s", attempt + 1, exc)
            reply = ""
        if reply.strip():
            break
        log.info("review llm empty (attempt %s), retrying", attempt + 1)

    if not reply.strip():
        raise HTTPException(502, "模型这次没返回内容，稍后再试")

    summary, tags = "", []
    try:
        i, j = reply.find("{"), reply.rfind("}")
        data = json.loads(reply[i : j + 1]) if i >= 0 and j > i else {}
        summary = str(data.get("summary") or "").strip()
        tags = [str(t)[:20] for t in (data.get("tags") or [])][:6]
    except Exception:  # noqa: BLE001
        pass
    if not summary:
        # 模型没按 JSON 回，就整段当摘要，别让后台看到空白
        summary = reply.strip()[:600]

    based_on = {
        "conversations": stats.get("conversations"),
        "messages": stats.get("messages"),
        "memories": len(mem),
    }
    await db.execute(
        """INSERT INTO user_reviews (user_id, summary, tags, model, based_on, generated_at)
           VALUES ($1, $2, $3::jsonb, $4, $5::jsonb, now())
           ON CONFLICT (user_id) DO UPDATE
           SET summary = EXCLUDED.summary, tags = EXCLUDED.tags, model = EXCLUDED.model,
               based_on = EXCLUDED.based_on, generated_at = now()""",
        uid,
        summary,
        json.dumps(tags, ensure_ascii=False),
        settings.cheap_model,
        json.dumps(based_on, ensure_ascii=False),
    )
    row = await db.fetchrow(
        "SELECT summary, tags, generated_at FROM user_reviews WHERE user_id = $1", uid
    )
    return {
        "summary": row["summary"],
        "tags": _tags(row["tags"]),
        "generated_at": row["generated_at"],
        "cached": False,
    }


@router.get("/api/ops/logins")
async def logins(request: Request, actor: str = "", ok: str = "", q: str = "", limit: int = 200):
    await _me(request)
    where, args = [], []
    if actor in ("user", "admin"):
        args.append(actor)
        where.append(f"actor = ${len(args)}")
    if ok in ("true", "false"):
        args.append(ok == "true")
        where.append(f"ok = ${len(args)}")
    if q.strip():
        args.append(f"%{q.strip()}%")
        where.append(f"(email ILIKE ${len(args)} OR ip ILIKE ${len(args)})")
    args.append(min(max(limit, 1), 500))
    sql = "SELECT id, actor, user_id, email, ok, reason, ip, user_agent, at FROM login_events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY at DESC LIMIT ${len(args)}"
    rows = await db.fetch(sql, *args)
    events = [dict(r) for r in rows]

    # 补昵称：登录记录里存的是邮箱，一屏看下去全是 a8f3k2@invite.local 这种地址，
    # 认不出是谁。这里按邮箱批量查一次 Mongo 的 users，把 name 带上。
    # ★ 只查 actor='user' 的行：管理员那几行的 email 列存的是**用户名**，
    #   拿它去 Mongo 里当邮箱查只会白跑一趟。
    if mg.ready() and events:
        emails = sorted({e["email"] for e in events if e.get("actor") == "user" and e.get("email")})
        if emails:
            try:
                names = {
                    d.get("email"): (d.get("name") or d.get("username") or "")
                    for d in mg.col("users").find(
                        {"email": {"$in": emails}}, {"email": 1, "name": 1, "username": 1}
                    )
                }
                for e in events:
                    if e.get("actor") == "user":
                        e["name"] = names.get(e.get("email") or "", "")
            except Exception as exc:  # noqa: BLE001
                log.warning("login name lookup failed: %s", exc)

    return {"events": events, "ima": {"available": False}}


@router.post("/api/ops/logins")
async def log_user_login(request: Request):
    """给 LibreChat 侧回填用户登录记录用（内部调用，需 admin token）。

    为什么不直接读 Mongo：LibreChat 的登录不走我们的库，
    要让"登录记录"完整，只能两边都记。这个接口由 Caddy 在 /api/auth/login
    成功响应后由前端脚本回填（见 umf-ui.js）。
    """
    body = await request.json()
    await auth.log_login(
        "user",
        bool(body.get("ok", True)),
        str(body.get("email") or ""),
        str(body.get("reason") or ""),
        _ip(request),
        request.headers.get("user-agent", ""),
        str(body.get("user_id") or ""),
    )
    # 顺手把 user_id 补上：后台要能从一条登录记录直接跳到那个人。
    # 用子查询定位刚插入的那行，避免并发下错行。
    email = str(body.get("email") or "")[:120]
    if mg.ready() and email:
        try:
            u = mg.col("users").find_one({"email": email}, {"_id": 1})
            if u:
                await db.execute(
                    """UPDATE login_events SET user_id = $1
                       WHERE id = (SELECT id FROM login_events
                                   WHERE email = $2 ORDER BY id DESC LIMIT 1)""",
                    str(u["_id"]),
                    email,
                )
        except Exception as exc:  # noqa: BLE001
            log.debug("backfill user_id failed: %s", exc)
    return {"ok": True}


# ---------------------------------------------------------------- AI 管理（IMA）
#
# 站长的诉求：把站内数据（用户数据 + 运维数据）同步进 IMA 知识库，
# 然后提问时走 IMA 检索、由它在 IMA 侧命中后交回答案。
# 凭证通过环境变量给（IMA_CLIENT_ID / IMA_API_KEY），不在界面上存明文。

@router.get("/api/ops/ima/status")
async def ima_status(request: Request):
    await _me(request)
    out: dict[str, Any] = {"configured": ima.configured()}
    if not ima.configured():
        return out
    try:
        kbs = await ima.list_kbs()
        out["knowledge_bases"] = [
            {"kb_id": k.get("kb_id"), "name": k.get("kb_name"), "count": k.get("content_count")}
            for k in kbs
        ]
        # 默认选中的知识库：按 IMA_KB_NAME 精确匹配，匹配不到就取第一个。
        # 前端不再要求用户每次手动挑——他已经建好了 chat.example.com 这一个。
        want = (os.getenv("IMA_KB_NAME") or "").strip().lower()
        pick = ""
        for k in out["knowledge_bases"]:
            if want and (k.get("name") or "").strip().lower() == want:
                pick = k["kb_id"]
                break
        out["default_kb_id"] = pick or (out["knowledge_bases"][0]["kb_id"] if out["knowledge_bases"] else "")
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["ok"] = False
        out["error"] = str(exc)[:300]
    try:
        await ima_sync.ensure_schema()
        rows = await db.fetch(
            """SELECT count(*) AS n, coalesce(sum(bytes),0) AS bytes, max(synced_at) AS last
               FROM ima_sync_state WHERE media_id IS NOT NULL"""
        )
        out["synced_docs"] = int(rows[0]["n"])
        out["synced_bytes"] = int(rows[0]["bytes"])
        out["last_sync"] = rows[0]["last"]
    except Exception:  # noqa: BLE001
        pass
    return out


@router.post("/api/ops/ima/sync")
async def ima_sync_now(request: Request):
    """把数据库整理成文档推到 IMA。立刻返回，后台跑。"""
    await _me(request)
    body = await request.json() if await request.body() else {}
    kb_id = str(body.get("kb_id") or "").strip()
    if not kb_id:
        raise HTTPException(400, "先选一个知识库")
    if not ima.configured():
        raise HTTPException(400, "还没配置 IMA 的 ClientID / APIKey")

    only_user = body.get("user_id") or None
    job_id = "ima_" + uuid.uuid4().hex[:10]
    await db.execute(
        """INSERT INTO memory_jobs (id, user_id, kind, status, stage, total, done)
           VALUES ($1,$2,'ima_sync','running','准备中',0,0)""",
        job_id,
        only_user or "__site__",
    )

    async def _run():
        try:
            def prog(i, n, name):
                asyncio.create_task(
                    db.execute(
                        "UPDATE memory_jobs SET stage=$2, done=$3, total=$4, updated_at=now() WHERE id=$1",
                        job_id, f"上传 {name}", i, n,
                    )
                )

            stats = await ima_sync.sync(
                kb_id,
                only_user=only_user,
                force=bool(body.get("force")),
                on_progress=prog,
            )
            await db.execute(
                """UPDATE memory_jobs SET status=$2, stage='完成', stats=$3::jsonb, updated_at=now()
                   WHERE id=$1""",
                job_id,
                "done" if not stats.get("failed") else "failed",
                json.dumps(stats, ensure_ascii=False),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("ima sync failed: %s", exc)
            await db.execute(
                "UPDATE memory_jobs SET status='failed', error=$2, updated_at=now() WHERE id=$1",
                job_id, str(exc)[:300],
            )

    asyncio.create_task(_run())
    return {"job_id": job_id, "running": True}


@router.get("/api/ops/ima/job/{job_id}")
async def ima_job(job_id: str, request: Request):
    await _me(request)
    row = await db.fetchrow(
        "SELECT id, status, stage, done, total, stats, error FROM memory_jobs WHERE id = $1", job_id
    )
    if not row:
        raise HTTPException(404, "任务不存在")
    out = dict(row)
    if isinstance(out.get("stats"), str):
        try:
            out["stats"] = json.loads(out["stats"])
        except Exception:  # noqa: BLE001
            out["stats"] = {}
    return {"job": out}


@router.post("/api/ops/ima/ask")
async def ima_ask(request: Request):
    """问 IMA。scope=site 问全站，scope=user 问某个人。"""
    await _me(request)
    body = await request.json()
    kb_id = str(body.get("kb_id") or "").strip()
    q = str(body.get("q") or "").strip()
    if not kb_id:
        raise HTTPException(400, "先选一个知识库")
    if len(q) < 2:
        raise HTTPException(400, "问题太短")
    if not ima.configured():
        raise HTTPException(400, "还没配置 IMA 的 ClientID / APIKey")
    try:
        return await ima_sync.ask(kb_id, q)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"IMA 请求失败：{str(exc)[:200]}") from exc


@router.get("/api/ops/ima/docs")
async def ima_docs(request: Request):
    """已同步文档清单，用于看"哪些传上去了、哪些失败了"。"""
    await _me(request)
    await ima_sync.ensure_schema()
    rows = await db.fetch(
        """SELECT doc_key, kb_id, title, media_id, bytes, synced_at, error
           FROM ima_sync_state ORDER BY updated_at DESC LIMIT 120"""
    )
    return {"docs": [dict(r) for r in rows]}


# ---- 问答会话（后台「问 AI」是能连续聊的聊天区，历史要能翻回去）----

@router.get("/api/ops/ima/chats")
async def ima_chats(request: Request):
    await _me(request)
    return {"chats": await ima_sync.list_chats()}


@router.post("/api/ops/ima/chats")
async def ima_chat_new(request: Request):
    await _me(request)
    body = await request.json() if await request.body() else {}
    kb_id = str(body.get("kb_id") or "").strip()
    if not kb_id:
        raise HTTPException(400, "先选一个知识库")
    return {"chat": await ima_sync.create_chat(kb_id, str(body.get("title") or ""))}


@router.get("/api/ops/ima/chats/{chat_id}")
async def ima_chat_get(chat_id: str, request: Request):
    await _me(request)
    chat = await ima_sync.get_chat(chat_id)
    if not chat:
        raise HTTPException(404, "会话不存在")
    return {"chat": chat, "messages": await ima_sync.chat_messages(chat_id)}


@router.delete("/api/ops/ima/chats/{chat_id}")
async def ima_chat_delete(chat_id: str, request: Request):
    await _me(request)
    await ima_sync.delete_chat(chat_id)
    return {"ok": True}


@router.post("/api/ops/ima/chats/{chat_id}/ask")
async def ima_chat_ask(chat_id: str, request: Request):
    """在会话里问一句。返回这一轮的回答，历史由前端自己往上叠。"""
    await _me(request)
    body = await request.json() if await request.body() else {}
    q = str(body.get("q") or "").strip()
    if len(q) < 2:
        raise HTTPException(400, "问题太短")
    if not ima.configured():
        raise HTTPException(400, "还没配置 IMA 的 ClientID / APIKey")
    try:
        return await ima_sync.chat_ask(chat_id, q)
    except KeyError as exc:
        raise HTTPException(404, "会话不存在") from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"IMA 请求失败：{str(exc)[:200]}") from exc


# ============================================================================
# 2026-12 新增：登录态时长 / 只读代登 / 留言 / 数据统计
# ============================================================================

from . import sess, stats  # noqa: E402  （放这里是为了不改文件顶部的 import 段）


def _cookie_of(request: Request, name: str) -> str:
    """从 Cookie 头里取一个值（不依赖 Starlette 的 cookie 解析，Caddy 的
    forward_auth 转发过来时它可能没有按常规走）。"""
    raw = request.headers.get("cookie") or ""
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return ""


@router.post("/api/ops/public/session-ttl")
async def session_ttl(request: Request):
    """登录成功后用户选「这次登录态维持多久」。不需要后台 token：
    凭据就是浏览器里那张 httpOnly 的 refreshToken 本身。"""
    rt = _cookie_of(request, "refreshToken")
    if not rt:
        raise HTTPException(401, "没有登录态")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    ttl = str(body.get("ttl") or "").strip()
    if ttl not in sess.TTL_CHOICES:
        raise HTTPException(400, "时长选项只能是 1h / 1d / 7d / 1m / forever")
    got = await asyncio.to_thread(sess.apply_ttl, rt, ttl)
    if not got:
        raise HTTPException(401, "登录态已失效，请重新登录")
    try:
        await db.execute(
            """INSERT INTO session_ttl (user_id, ttl_seconds, updated_at)
               VALUES ($1, $2, now())
               ON CONFLICT (user_id) DO UPDATE SET ttl_seconds = EXCLUDED.ttl_seconds, updated_at = now()""",
            got["user_id"],
            got["ttl_seconds"],
        )
    except Exception as exc:  # noqa: BLE001
        log.debug("save session_ttl failed: %s", exc)
    resp = JSONResponse(
        {
            "ok": True,
            "ttl": ttl,
            "ttl_label": sess.TTL_LABELS.get(ttl, ttl),
            "expires_at": got["expires_ts"],
        }
    )
    resp.headers.append("set-cookie", sess.cookie_header("refreshToken", got["refresh_token"], got["expires_ts"]))
    resp.headers.append("set-cookie", sess.cookie_header("token_provider", "librechat", got["expires_ts"]))
    return resp


# ---------------------------------------------------------------- 只读代登（进入用户账户）

def _jwt_uid(authorization: str) -> str:
    """校验 access token（与 main.verify_token 同口径），返回 uid；不行返回空串。"""
    if not authorization.lower().startswith("bearer "):
        return ""
    token = authorization.split(" ", 1)[1].strip()
    try:
        head, body, sig = token.split(".")
        expected = hmac.new(settings.jwt_secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
        import base64 as _b64mod

        pad = "=" * (-len(sig) % 4)
        if not hmac.compare_digest(_b64mod.urlsafe_b64decode(sig + pad), expected):
            return ""
        payload = json.loads(_b64mod.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except Exception:  # noqa: BLE001
        return ""
    exp = payload.get("exp") or 0
    if exp and float(exp) < time.time():
        return ""
    return str(payload.get("id") or payload.get("userId") or payload.get("sub") or "")


async def _is_readonly(uid: str) -> dict[str, Any] | None:
    if not uid:
        return None
    try:
        row = await db.fetchrow(
            """SELECT id, admin, expires_at FROM impersonations
               WHERE user_id = $1 AND ended_at IS NULL AND (expires_at IS NULL OR expires_at > now())
               ORDER BY created_at DESC LIMIT 1""",
            uid,
        )
        return dict(row) if row else None
    except Exception as exc:  # noqa: BLE001
        log.warning("readonly check failed: %s", exc)
        return None


@router.get("/api/ops/public/ro-guard")
async def ro_guard(request: Request):
    """Caddy 的 forward_auth 调这里：只读模式下的写请求一律 403。

    ★ 为什么在网关拦而不是只在界面上藏按钮：界面是给好人看的，
      只读要真的"只能看不能动"，必须在请求层挡（对话、归档、改头像、
      改密码、撤回……全是 POST/PUT/PATCH/DELETE）。
    """
    method = (request.headers.get("x-forwarded-method") or request.method or "GET").upper()
    uri = (request.headers.get("x-forwarded-uri") or "").split("?", 1)[0]
    if method in ("GET", "HEAD", "OPTIONS"):
        return {"ok": True}
    # 认证/登出必须放行：不然进得去出不来，连只读页都刷不动
    if uri.startswith("/api/auth/") or uri.startswith("/api/ops/"):
        return {"ok": True}
    uid = _jwt_uid(request.headers.get("authorization") or "")
    imp = await _is_readonly(uid)
    if imp:
        raise HTTPException(403, "只读模式：当前是「进入用户账户」通道，只能查看，不能修改")
    return {"ok": True}


@router.post("/api/ops/users/{uid}/impersonate")
async def impersonate(uid: str, request: Request):
    """后台「进入用户账户」：拿一张该用户的**只读**会话。

    做法（★ 不再碰用户密码）：
      ① 确认用户在 Mongo 里存在
      ② 直接给这个用户在 Mongo sessions 里建一行会话，用 JWT_REFRESH_SECRET
         签一个到期时间按管理员所选时长的 refreshToken
      ③ 记一条 impersonation（网关据此放行 GET、拦截写），并把管理员原来的
         Cookie 存进 return_cookie，退出时原样还原

    ★ 为什么不用「临时改密码 → 调 /api/auth/login」的老办法：
      LibreChat 的 users.password 存的是 bcrypt 哈希，必须 bcrypt 才能哈希；
      而且改密码期间一旦进程挂掉，用户自己的登录就废了。直接建会话既安全
      又不依赖 LibreChat 的登录接口。
    """
    me = await _me(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    ttl = str(body.get("ttl") or "1h").strip()
    if ttl not in sess.TTL_CHOICES:
        ttl = "1h"
    ttl_seconds = int(sess.TTL_CHOICES[ttl])

    if not mg.ready():
        raise HTTPException(503, "数据库暂不可用")
    u = await asyncio.to_thread(mg.get_user, uid) or {}
    email = u.get("email") or ""
    if not email:
        raise HTTPException(404, "找不到这个账号")

    import bson  # 局部导入：只有这里直接造 ObjectId

    sid = bson.ObjectId()
    exp_ts = time.time() + ttl_seconds
    when = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
    rt = sess.sign_refresh(uid, str(sid), exp_ts)
    if not await asyncio.to_thread(mg.create_session, str(sid), uid, rt, when):
        raise HTTPException(502, "创建只读会话失败")
    session_id = str(sid)

    imp_id = "imp_" + uuid.uuid4().hex[:14]
    await db.execute(
        """INSERT INTO impersonations (id, session_id, user_id, admin, expires_at, return_cookie)
           VALUES ($1, $2, $3, $4, now() + ($5 || ' seconds')::interval, $6)""",
        imp_id,
        session_id,
        uid,
        me["username"],
        str(ttl_seconds),
        request.headers.get("cookie", "")[:4000],
    )
    await auth.log_login(
        "admin",
        True,
        username=f"代登 {email}",
        reason=f"只读进入 by {me['username']}",
        ip=_ip(request),
        ua=request.headers.get("user-agent", ""),
    )
    resp = JSONResponse(
        {
            "ok": True,
            "id": imp_id,
            "uid": uid,
            "email": email,
            "name": u.get("name") or "",
            "ttl": ttl,
            "ttl_label": sess.TTL_LABELS.get(ttl, ttl),
            "expires_at": exp_ts,
        }
    )
    resp.headers.append("set-cookie", sess.cookie_header("refreshToken", rt, exp_ts))
    resp.headers.append("set-cookie", sess.cookie_header("token_provider", "librechat", exp_ts))
    # 给前端看的标记（非 httpOnly），用来显示"只读模式"横幅
    resp.headers.append(
        "set-cookie",
        f"umf_ro={imp_id}; Path=/; Expires={formatdate(exp_ts, usegmt=True)}; Secure; SameSite=Lax",
    )
    log.info("impersonate %s as %s (%s)", me["username"], uid, email)
    return resp


@router.post("/api/ops/public/ro-exit")
async def ro_exit(request: Request):
    """退出只读模式：结束 impersonation，还原管理员自己的 Cookie。"""
    imp_id = _cookie_of(request, "umf_ro")
    rt = _cookie_of(request, "refreshToken")
    row = None
    if imp_id:
        row = await db.fetchrow("SELECT * FROM impersonations WHERE id = $1 AND ended_at IS NULL", imp_id)
    if not row and rt:
        info = await asyncio.to_thread(mg.session_info, rt)
        if info:
            row = await db.fetchrow(
                """SELECT * FROM impersonations WHERE session_id = $1 AND ended_at IS NULL
                   ORDER BY created_at DESC LIMIT 1""",
                info["session_id"],
            )
    if row:
        await db.execute("UPDATE impersonations SET ended_at = now() WHERE id = $1", row["id"])
        # 顺手注销这个只读会话（删 sessions 行）
        try:
            await asyncio.to_thread(mg.delete_session, row["session_id"])
        except Exception as exc:  # noqa: BLE001
            log.debug("delete readonly session failed: %s", exc)

    resp = JSONResponse({"ok": True})
    resp.headers.append("set-cookie", "umf_ro=; Path=/; Max-Age=0; Secure; SameSite=Lax")
    # 还原管理员进只读模式前的登录态（Cookie 头里的每一对原样回写）
    saved = (row["return_cookie"] if row else "") or ""
    restored = set()
    for part in saved.split(";"):
        k, _, v = part.strip().partition("=")
        if not k or not v or k == "umf_ro":
            continue
        restored.add(k)
        resp.headers.append("set-cookie", f"{k}={v}; Path=/; HttpOnly; Secure; SameSite=Strict")
    # 进去之前浏览器里没有站点登录态：把只读会话的 refreshToken 清掉，
    # 否则退出后会"半登录"在一个已经删掉的会话上（下一次刷新才被踢）。
    if "refreshToken" not in restored:
        resp.headers.append(
            "set-cookie", "refreshToken=; Path=/; Max-Age=0; Secure; SameSite=Strict; HttpOnly"
        )
    if "token_provider" not in restored:
        resp.headers.append(
            "set-cookie", "token_provider=; Path=/; Max-Age=0; Secure; SameSite=Strict"
        )
    return resp


# ---------------------------------------------------------------- 留言

@router.post("/api/ops/messages")
async def send_message(request: Request):
    """给一个或多个用户留言。用户下次进站会弹一次窗展示。"""
    me = await _me(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    text = str(body.get("body") or "").strip()[:2000]
    uids = [str(x) for x in (body.get("user_ids") or []) if str(x).strip()]
    if not text:
        raise HTTPException(400, "留言内容不能为空")
    if not uids:
        raise HTTPException(400, "先至少选一个人")
    sent = 0
    for uid in uids:
        await db.execute(
            "INSERT INTO user_messages (user_id, body, created_by) VALUES ($1, $2, $3)",
            uid,
            text,
            me["username"],
        )
        sent += 1
    return {"ok": True, "sent": sent}


@router.get("/api/ops/messages")
async def list_messages(request: Request, limit: int = 200):
    await _me(request)
    rows = await db.fetch(
        """SELECT id, user_id, body, created_by, created_at, read_at
           FROM user_messages ORDER BY created_at DESC LIMIT $1""",
        min(max(limit, 1), 500),
    )
    out = [dict(r) for r in rows]
    if mg.ready() and out:
        ids = sorted({r["user_id"] for r in out})
        try:
            import bson

            oids = []
            for i in ids:
                try:
                    oids.append(bson.ObjectId(i))
                except Exception:  # noqa: BLE001
                    pass
            names = {
                str(u["_id"]): (u.get("name") or u.get("email") or "")
                for u in mg.col("users").find({"_id": {"$in": oids}}, {"name": 1, "email": 1})
            }
            for r in out:
                r["name"] = names.get(r["user_id"], "")
        except Exception as exc:  # noqa: BLE001
            log.debug("messages name lookup failed: %s", exc)
    return {"messages": out}


# ---------------------------------------------------------------- 数据统计（后台）

@router.get("/api/ops/stats")
async def ops_stats(request: Request, uid: str = "", source: str = "all"):
    await _me(request)
    data = await asyncio.to_thread(stats.overview, uid.strip() or None, 365, source)
    if mg.ready():
        people = await asyncio.to_thread(mg.list_users, 300, "")
        data["users"] = [
            {"id": p["id"], "name": p["name"], "email": p["email"]} for p in people
        ]
    return data
