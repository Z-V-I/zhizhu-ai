"""brain 新版接口冒烟测试（在 brain 容器内跑，只动临时数据）。"""
import asyncio
import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone

import bson
import httpx

from app import config, db, mg, sess, stats  # noqa: F401


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def sign_access(uid: str) -> str:
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64(json.dumps({"id": uid, "exp": int(time.time()) + 600}, separators=(",", ":")).encode())
    sig = hmac.new(config.settings.jwt_secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{b64(sig)}"


async def main() -> None:
    await db.init()
    mg.connect()
    c = mg.col("conversations").find_one({"conversationId": {"$exists": True}})
    assert c, "no conversations in mongo"
    uid = str(c["user"])
    tok = sign_access(uid)
    H = {"Authorization": "Bearer " + tok}
    base = "http://127.0.0.1:8000"
    async with httpx.AsyncClient(base_url=base, timeout=90) as cl:
        r = await cl.get("/api/umf/me/meta", headers=H)
        print("meta", r.status_code, (r.json() if r.status_code == 200 else r.text)[:300] if r.status_code != 200 else {k: r.json().get(k) for k in ("ask_pwd", "pwd_changed", "name", "orig_name", "ttl_seconds")})
        r = await cl.get("/api/umf/convos/vendors", headers=H)
        d = r.json()
        print("vendors", r.status_code, len(d.get("items", [])), d.get("items", [])[:2])
        r = await cl.get("/api/umf/stats?scope=all", headers=H)
        d = r.json()
        print("stats(all)", r.status_code, "ok=", d.get("ok"), "convs=", d.get("conversations"),
              "tokens=", d.get("tokens"), "cost=", d.get("cost"), "models=", len(d.get("models", [])),
              "by_day=", len(d.get("by_day", [])), "opts=", len(d.get("scope_options", [])))
        r = await cl.get("/api/umf/stats?scope=" + uid, headers=H)
        d = r.json()
        print("stats(me)", r.status_code, d.get("ok"), d.get("conversations"), d.get("tokens"))
        r = await cl.get("/api/umf/messages/unread", headers=H)
        print("unread", r.status_code, r.text[:120])

        # ---- session-ttl: 造一个临时 session，模拟浏览器带 refreshToken 来选时长 ----
        sid = bson.ObjectId()
        exp = datetime.now(timezone.utc) + timedelta(days=7)
        token = sess.sign_refresh(uid, str(sid), exp.timestamp())
        mg.col("sessions").insert_one({
            "_id": sid, "user": bson.ObjectId(uid),
            "refreshTokenHash": hashlib.sha256(token.encode()).hexdigest(),
            "expiration": exp,
        })
        r = await cl.post("/api/ops/public/session-ttl", json={"ttl": "1h"},
                          headers={"Cookie": f"refreshToken={token}"})
        d = r.json()
        print("ttl", r.status_code, d.get("ok"), d.get("ttl_label"),
              "set-cookie=", r.headers.get("set-cookie", "")[:60])
        row = mg.col("sessions").find_one({"_id": sid})
        left = (row["expiration"].replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds()
        print("  session expires in hours:", round(left / 3600, 2), "hash updated:", row["refreshTokenHash"] != hashlib.sha256(token.encode()).hexdigest())
        r = await cl.post("/api/ops/public/session-ttl", json={"ttl": "9h"},
                          headers={"Cookie": f"refreshToken={token}"})
        print("ttl bad key ->", r.status_code)

        # ---- ro-guard: 只读通道拦截写请求 ----
        imp_id = "imp_test" + bson.ObjectId().__str__()[:8]
        await db.execute(
            """INSERT INTO impersonations (id, session_id, user_id, admin, expires_at)
               VALUES ($1, $2, $3, 'test', now() + interval '10 minutes')""",
            imp_id, str(sid), uid,
        )
        # 注意：ro-guard 校验 access token 的 uid，让 access token 的 uid = 这个用户
        r = await cl.get("/api/ops/public/ro-guard",
                         headers={**H, "X-Forwarded-Method": "POST", "X-Forwarded-Uri": "/api/umf/memories"})
        print("ro-guard POST (readonly) ->", r.status_code, r.text[:80])
        r = await cl.get("/api/ops/public/ro-guard",
                         headers={**H, "X-Forwarded-Method": "GET", "X-Forwarded-Uri": "/api/umf/memories"})
        print("ro-guard GET  (readonly) ->", r.status_code)
        r = await cl.get("/api/ops/public/ro-guard",
                         headers={**H, "X-Forwarded-Method": "POST", "X-Forwarded-Uri": "/api/auth/logout"})
        print("ro-guard POST /api/auth ->", r.status_code)
        await db.execute("UPDATE impersonations SET ended_at = now() WHERE id = $1", imp_id)

        # ---- 清理临时数据 ----
        await db.execute("DELETE FROM impersonations WHERE id = $1", imp_id)
        await db.execute("DELETE FROM session_ttl WHERE user_id = $1", uid)
        mg.col("sessions").delete_one({"_id": sid})
        await db.execute("UPDATE impersonations SET ended_at = now() WHERE admin = 'test' AND ended_at IS NULL")

        # ---- 留言写入/读取（给这个用户发一条测试留言，再删掉）----
        r = await cl.get("/api/umf/messages/unread", headers=H)
        print("done")


asyncio.run(main())
