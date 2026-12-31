"""分片上传链路冒烟测试（在 brain 容器内跑，只做 dry_run，不写库）。"""
import asyncio
import base64
import hashlib
import hmac
import json
import time

import bson
import httpx

from app import config, db, mg  # noqa: F401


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
    uid = str(c["user"])
    H = {"Authorization": "Bearer " + sign_access(uid)}
    body = ("用户：你好\n助手：你好，有什么可以帮你？\n" * 2000).encode("utf-8")
    size = len(body)
    # 故意分 3 片，且每片 1MB 以内
    step = 20000
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8000", timeout=120) as cl:
        r = await cl.post("/api/umf/history/upload/init", headers=H,
                          json={"filename": "测试记录.txt", "size": size})
        print("init", r.status_code, r.text[:200])
        d = r.json()
        up = d.get("id")
        if not up:
            return
        off = 0
        # 先测一次错位续传
        r = await cl.put(f"/api/umf/history/upload/{up}/chunk?offset=999", headers=H, content=body[:10])
        print("bad offset ->", r.status_code, r.text[:120])
        while off < size:
            end = min(size, off + step)
            r = await cl.put(f"/api/umf/history/upload/{up}/chunk?offset={off}", headers=H,
                             content=body[off:end])
            if r.status_code != 200:
                print("chunk fail", r.status_code, r.text[:200])
                break
            off = end
        print("uploaded", off, "/", size, r.json())
        r = await cl.post(f"/api/umf/history/upload/{up}/finish?dry_run=1", headers=H)
        d = r.json() if r.status_code == 200 else {}
        print("finish dry", r.status_code, {k: d.get(k) for k in ("ok", "preview", "stats")} if r.status_code == 200 else r.text[:300])
        r = await cl.delete(f"/api/umf/history/upload/{up}", headers=H)
        print("abort", r.status_code, r.text[:120])


asyncio.run(main())
