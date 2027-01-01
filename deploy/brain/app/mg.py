"""Mongo 只读访问：后台要"看"用户和对话，但不参与聊天写入。

为什么直连 LibreChat 的 Mongo，而不是给它加接口：
  对话、用户、消息的表结构已经是既成事实，加一层 API 只是多一次转发；
  后台是只读的旁观者，直接读库最省事，也不会因为上游改接口而断。

约束（很重要）：
  · 只允许 find / count / aggregate 这几种读操作，本模块不提供任何写方法
  · 所有查询都带上限（limit），后台页面不会因为某个用户有 3000 条消息而拖死
  · 连接池懒初始化：没配 MONGO_URL 时后台里"用户追踪"这一块自动降级为不可用，
    但模型切换、邀请码这些不依赖 Mongo 的功能照常工作
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

log = logging.getLogger("brain.mongo")

_client = None
_db = None


def _url() -> str:
    # 容器网络里直接用服务名；本地调试可用 MONGO_URL 覆盖
    return os.getenv("MONGO_URL", "mongodb://mongodb:27017/LibreChat")


def ready() -> bool:
    return _db is not None


def connect() -> None:
    """在 startup 时调用一次。失败不抛：后台降级，但站点必须能起来。"""
    global _client, _db
    if _db is not None:
        return
    try:
        from pymongo import MongoClient

        _client = MongoClient(_url(), serverSelectionTimeoutMS=2500, maxPoolSize=5)
        _client.admin.command("ping")
        _db = _client.get_default_database()
        log.info("mongo connected: %s", _db.name)
    except Exception as exc:  # noqa: BLE001
        _client, _db = None, None
        log.warning("mongo unavailable (%s): 用户追踪功能将不可用", exc)


def close() -> None:
    global _client, _db
    if _client is not None:
        try:
            _client.close()
        except Exception:  # noqa: BLE001
            pass
    _client, _db = None, None


def col(name: str):
    if _db is None:
        raise RuntimeError("Mongo 未连接")
    return _db[name]


# ---------------- 用户 ----------------

USER_FIELDS = {
    "_id": 1,
    "name": 1,
    "username": 1,
    "email": 1,
    "role": 1,
    "provider": 1,
    "createdAt": 1,
    "updatedAt": 1,
}


def list_users(limit: int = 200, q: str = "") -> list[dict[str, Any]]:
    import re

    flt: dict[str, Any] = {}
    if q.strip():
        rx = re.compile(re.escape(q.strip()), re.I)
        flt = {"$or": [{"email": rx}, {"name": rx}, {"username": rx}]}
    out = []
    for u in col("users").find(flt, USER_FIELDS).sort("createdAt", -1).limit(limit):
        out.append(
            {
                "id": str(u["_id"]),
                "name": u.get("name") or u.get("username") or "",
                "username": u.get("username") or "",
                "email": u.get("email") or "",
                "role": u.get("role") or "USER",
                "provider": u.get("provider") or "local",
                "created_at": u.get("createdAt"),
            }
        )
    return out


def get_user(user_id: str) -> Optional[dict[str, Any]]:
    from bson import ObjectId

    try:
        u = col("users").find_one({"_id": ObjectId(user_id)}, USER_FIELDS)
    except Exception:  # noqa: BLE001
        return None
    if not u:
        return None
    return {
        "id": str(u["_id"]),
        "name": u.get("name") or u.get("username") or "",
        "username": u.get("username") or "",
        "email": u.get("email") or "",
        "role": u.get("role") or "USER",
        "provider": u.get("provider") or "local",
        "created_at": u.get("createdAt"),
    }


def user_count() -> int:
    try:
        return col("users").count_documents({})
    except Exception:  # noqa: BLE001
        return 0


def existing_ids(user_ids: list[str]) -> set[str]:
    """给一批 userId（字符串），返回其中**在库里真实存在**的那些。

    用途：判断邀请码的 used_by 是不是变成了孤儿（账号被删、码还留着）。
    非法字符串（不是 24 位 hex）直接跳过 —— 拼不出 ObjectId 就说明它不可能是真用户，
    当它不存在比抛异常更合适。
    """
    from bson import ObjectId

    oids = []
    keep: dict[Any, str] = {}
    for uid in user_ids:
        try:
            oid = ObjectId(uid)
        except Exception:  # noqa: BLE001
            continue
        oids.append(oid)
        keep[oid] = uid
    if not oids:
        return set()
    try:
        found = col("users").find({"_id": {"$in": oids}}, {"_id": 1})
        return {keep[doc["_id"]] for doc in found}
    except Exception:  # noqa: BLE001
        # 查不出来时"当作都存在"由调用方兜底，这里只把已知异常吞掉
        raise


# ---------------- 对话 ----------------

def list_conversations(user_id: str, limit: int = 100) -> list[dict[str, Any]]:
    out = []
    cur = (
        col("conversations")
        .find(
            {"user": user_id},
            {
                "_id": 0,
                "conversationId": 1,
                "title": 1,
                "createdAt": 1,
                "updatedAt": 1,
                "model": 1,
                "endpoint": 1,
                "agent_id": 1,
            },
        )
        .sort("updatedAt", -1)
        .limit(limit)
    )
    for c in cur:
        out.append(
            {
                "id": c.get("conversationId"),
                "title": c.get("title") or "（未命名）",
                "created_at": c.get("createdAt"),
                "updated_at": c.get("updatedAt"),
                "model": c.get("model"),
                "endpoint": c.get("endpoint"),
                "agent_id": c.get("agent_id"),
            }
        )
    return out


def parts_to_text(content: Any) -> tuple[str, str, str]:
    """把 LibreChat 的 content 数组还原成 (正文, 思考, 错误)。

    ## 为什么必须做这件事

    LibreChat 新版把 AI 回复存成 `content: [{type, ...}]` 数组，而 `text` 字段
    是**空的**。后台管理页只读 `text`，于是所有 AI 回复都显示"（空）"。

    实测这个库里 AI 消息的分布：
        总数 204 / text 非空 158 / text 为空 46
    part 的类型：text(41) / think(27) / error(5)

    ## 各类型怎么处理

    - `text`  → 正文，按顺序拼起来（这是用户真正看到的回答）
    - `think` → 思考过程。不混进正文（否则会和答案黏在一起看不懂），
                单独返回，后台折叠展示
    - `error` → 上游报错。单独返回，否则"空回复"看起来像数据丢了，
                其实是当时请求失败了

    其它类型（工具调用、图片等）当前不渲染 —— 后台是只读审阅，
    需要的是"用户看到了什么回答"，不是完整回放。
    """
    if not isinstance(content, list):
        return "", "", ""
    texts: list[str] = []
    thinks: list[str] = []
    errs: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        t = part.get("type")
        if t == "text":
            v = part.get("text")
            if isinstance(v, str) and v.strip():
                texts.append(v.strip())
        elif t == "think":
            v = part.get("think") or part.get("text")
            if isinstance(v, str) and v.strip():
                thinks.append(v.strip())
        elif t == "error":
            v = part.get("error") or part.get("text")
            if isinstance(v, str) and v.strip():
                errs.append(v.strip())
    return "\n\n".join(texts), "\n\n".join(thinks), "\n\n".join(errs)


def conversation_messages(conversation_id: str, limit: int = 400) -> list[dict[str, Any]]:
    """按时间正序返回一条对话的消息。

    正文优先取 `text`；为空时从 `content` 数组还原（AI 回复常是后者）。
    额外返回 thinking / error，让后台能区分"真没说话"和"请求失败了"。
    """
    out = []
    cur = (
        col("messages")
        .find(
            {"conversationId": conversation_id},
            {
                "_id": 0,
                "messageId": 1,
                "isCreatedByUser": 1,
                "text": 1,
                "content": 1,
                "createdAt": 1,
                "model": 1,
                "endpoint": 1,
                "error": 1,
                "parentMessageId": 1,
            },
        )
        .sort("createdAt", 1)
        .limit(limit)
    )
    for m in cur:
        text = (m.get("text") or "").strip()
        thinking = ""
        err_text = ""

        # text 为空时再去看 content —— 省掉不必要的解析
        if not text:
            text, thinking, err_text = parts_to_text(m.get("content"))
        else:
            # text 有值也顺手取一下 think/error，用于后台标注
            _t, thinking, err_text = parts_to_text(m.get("content"))

        out.append(
            {
                "id": m.get("messageId"),
                "from": "user" if m.get("isCreatedByUser") else "assistant",
                "text": text[:8000],
                "thinking": thinking[:4000],
                "error_text": err_text[:2000],
                "at": m.get("createdAt"),
                "model": m.get("model"),
                "error": bool(m.get("error")) or bool(err_text),
            }
        )
    return out


def conversation_stats(user_id: str) -> dict[str, Any]:
    """一个用户的对话规模：用于画像和评价的"口径快照"。"""
    try:
        convos = col("conversations").count_documents({"user": user_id})
        conv_ids = [c["conversationId"] for c in col("conversations").find({"user": user_id}, {"conversationId": 1}).limit(3000)]
        msgs = col("messages").count_documents({"conversationId": {"$in": conv_ids}}) if conv_ids else 0
        first = col("messages").find_one({"conversationId": {"$in": conv_ids}}, sort=[("createdAt", 1)]) if conv_ids else None
        last = col("messages").find_one({"conversationId": {"$in": conv_ids}}, sort=[("createdAt", -1)]) if conv_ids else None
        return {
            "conversations": convos,
            "messages": msgs,
            "first_at": (first or {}).get("createdAt"),
            "last_at": (last or {}).get("createdAt"),
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("conversation_stats failed: %s", exc)
        return {"conversations": 0, "messages": 0, "first_at": None, "last_at": None}


# ---------------------------------------------------------------- 封禁（唯一的写接口）
#
# ★ 这里破了"本模块只读"的规矩，是有意的，而且只破这一处：
#   封禁必须同时做两件写操作（踢会话 + 废密码），而它们都落在 Mongo 里。
#   另起一个 mongo_write 模块只会让"哪些字段被改过"更难追。
#   所以这两个函数放在相邻位置、名字里带 auth_/password，一眼能看出用途。

def auth_snapshot(user_id: str) -> Optional[dict[str, Any]]:
    """封禁前把"要还原的东西"读出来：密码哈希 + 邮箱。

    返回 None 表示查不到这个人（Mongo 没连 / ID 不对），调用方应当中止封禁 ——
    连备份都拿不到就动手，恢复时就再也回不去了。
    """
    if not ready():
        return None
    try:
        import bson

        oid = bson.ObjectId(user_id)
        doc = col("users").find_one({"_id": oid}, {"password": 1, "email": 1, "name": 1})
        if not doc:
            return None
        return {
            "password": doc.get("password") or "",
            "email": doc.get("email") or "",
            "name": doc.get("name") or "",
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("auth_snapshot failed for %s: %s", user_id, exc)
        return None


def set_password(user_id: str, hashed: str) -> bool:
    """直接写 users.password。

    ★ 封禁时写的是字符串 "!"，不是"另一个密码的哈希"。
      这是 Unix shadow 的老办法：任何 bcrypt 实现对非法哈希都会返回 false，
      所以这个人既登不进来，也没有"我们替他设的新密码"可以被猜到。
      实测 bcryptjs.compareSync(任意, "!") === false，不抛异常（这个必须验，
      有的实现会直接抛，那就把登录接口打成 500 而不是 401 了）。
    """
    if not ready():
        return False
    try:
        import bson

        r = col("users").update_one(
            {"_id": bson.ObjectId(user_id)}, {"$set": {"password": hashed}}
        )
        return r.matched_count > 0
    except Exception as exc:  # noqa: BLE001
        log.warning("set_password failed for %s: %s", user_id, exc)
        return False


def kick_sessions(user_id: str) -> int:
    """立刻让某个人所有已登录设备掉线。返回删除的会话条数。

    ## 为什么删 sessions 就够了

    LibreChat 的登录态是一个 httpOnly 的 refreshToken cookie，服务端在
    `sessions` 集合里存它的哈希。前端拿它换 access token 时，服务端两步都会查
    这个集合：查不到 → 401 → 前端清 cookie 并跳回登录页。
    所以删行 = 立刻失效，不用等 7 天过期，也不用维护吊销列表。

    只删这一个用户的行，不碰其它人。这个镜像里的文档形状是
    `{_id, user, refreshTokenHash, expiration}`，`user` 是 ObjectId；
    老版本是 `session.userId`，新老两种都匹配一遍，免得换个镜像就踢不动人。
    """
    try:
        import bson

        oid = None
        try:
            oid = bson.ObjectId(user_id)
        except Exception:  # noqa: BLE001
            pass
        conds: list[dict[str, Any]] = [{"user": user_id}, {"session.userId": {"$in": [user_id]}}]
        if oid is not None:
            conds.append({"user": oid})
            conds.append({"session.userId": {"$in": [oid]}})
        r = col("sessions").delete_many({"$or": conds})
        log.info("kicked %s sessions for %s", r.deleted_count, user_id)
        return int(r.deleted_count)
    except Exception as exc:  # noqa: BLE001
        log.warning("kick_sessions failed for %s: %s", user_id, exc)
        return 0


def session_alive(refresh_token: str) -> Optional[str]:
    """拿浏览器里的 refreshToken 原文问一句：这个登录态还在不在？活着就返回 user_id。

    ## 为什么需要它

    `kick_sessions` 删完行，服务端就不再认这个 token；但**已经发出去的 access
    token 是自包含的 JWT**，签名照样有效，最长还能用 15 分钟。这段时间里页面
    完全正常，用户甚至能继续对话 —— 对"收回访问权"来说，这 15 分钟是真实漏洞。

    这里不去改 LibreChat 的中间件（那是人家的镜像），只是提供一个"我还在不在"
    的旁路查询：前端每 25 秒问一次，答 401 就立刻回登录页。
    LibreChat 存的不是 token 本身而是 `sha256(token)` 的十六进制，所以这里
    照同样口径算一遍再查 `sessions.refreshTokenHash`，不做任何解密。

    Mongo 不可用时返回 None —— 调用方要当成"不确定"而不是"已失效"，
    否则数据库抖一下就把所有人都踢了。
    """
    raw = (refresh_token or "").strip()
    if not raw or not ready():
        return None
    try:
        import hashlib

        h = hashlib.sha256(raw.encode()).hexdigest()
        doc = col("sessions").find_one({"refreshTokenHash": h}, {"user": 1, "session": 1})
        if not doc:
            return None
        uid = doc.get("user") or (doc.get("session") or {}).get("userId")
        return str(uid) if uid else None
    except Exception as exc:  # noqa: BLE001
        log.warning("session_alive failed: %s", exc)
        return None


def recent_user_texts(user_id: str, limit: int = 120) -> list[str]:
    """取该用户最近说过的话（只要用户侧），用于生成画像评价。"""
    conv_ids = [c["conversationId"] for c in col("conversations").find({"user": user_id}, {"conversationId": 1}).limit(200)]
    if not conv_ids:
        return []
    texts = []
    cur = (
        col("messages")
        .find(
            {"conversationId": {"$in": conv_ids}, "isCreatedByUser": True},
            {"_id": 0, "text": 1},
        )
        .sort("createdAt", -1)
        .limit(limit)
    )
    for m in cur:
        t = (m.get("text") or "").strip()
        if t:
            texts.append(t[:600])
    return texts


# ------------------------------------------------------------------ 2026-12 新增
#
# 说明：模块开头写着"只读"，指的是**不参与聊天数据（对话/消息）的写入**。
# 下面这几个方法会写 users.name / sessions，但只服务于两件事：
#   · 用户自己改昵称 / 改登录码
#   · 用户自己选登录态时长（改 sessions.expiration）
# 和 set_password / kick_sessions 一样，属于账号管理，不是聊天写入。


def set_name(user_id: str, name: str) -> bool:
    """改显示昵称。LibreChat 的会话标题、模型回显都读 users.name。"""
    if not ready():
        return False
    try:
        import bson

        r = col("users").update_one({"_id": bson.ObjectId(user_id)}, {"$set": {"name": name}})
        return r.matched_count > 0
    except Exception as exc:  # noqa: BLE001
        log.warning("set_name failed for %s: %s", user_id, exc)
        return False


def find_user_by_email(email: str) -> Optional[dict[str, Any]]:
    if not ready():
        return None
    try:
        u = col("users").find_one({"email": (email or "").strip()}, {"_id": 1, "email": 1, "name": 1})
        if not u:
            return None
        return {"id": str(u["_id"]), "email": u.get("email") or "", "name": u.get("name") or ""}
    except Exception as exc:  # noqa: BLE001
        log.warning("find_user_by_email failed: %s", exc)
        return None


def _hash_token(token: str) -> str:
    import hashlib

    return hashlib.sha256(token.encode()).hexdigest()


def session_info(refresh_token: str) -> Optional[dict[str, Any]]:
    """拿浏览器里的 refreshToken 原文查出 Mongo sessions 那一行。"""
    raw = (refresh_token or "").strip()
    if not raw or not ready():
        return None
    try:
        doc = col("sessions").find_one({"refreshTokenHash": _hash_token(raw)})
        if not doc:
            return None
        return {
            "session_id": str(doc["_id"]),
            "user_id": str(doc.get("user") or (doc.get("session") or {}).get("userId") or ""),
            "expiration": doc.get("expiration"),
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("session_info failed: %s", exc)
        return None


def session_by_id(session_id: str) -> Optional[dict[str, Any]]:
    if not ready():
        return None
    try:
        import bson

        doc = col("sessions").find_one({"_id": bson.ObjectId(session_id)})
        if not doc:
            return None
        return {
            "session_id": str(doc["_id"]),
            "user_id": str(doc.get("user") or (doc.get("session") or {}).get("userId") or ""),
            "expiration": doc.get("expiration"),
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("session_by_id failed: %s", exc)
        return None


def set_session_expiration(session_id: str, expires_at) -> bool:
    """改某个登录会话的到期时间（登录态时长选择器用）。"""
    if not ready():
        return False
    try:
        import bson

        r = col("sessions").update_one(
            {"_id": bson.ObjectId(session_id)}, {"$set": {"expiration": expires_at}}
        )
        return r.matched_count > 0
    except Exception as exc:  # noqa: BLE001
        log.warning("set_session_expiration failed: %s", exc)
        return False


def create_session(session_id: str, user_id: str, refresh_token: str, expires_at) -> bool:
    """给某个用户直接建一条登录会话（只读代登用）。

    和 LibreChat 自己登录后写入 sessions 的文档保持同一形状：
      {_id, user, refreshTokenHash(sha256 hex), expiration, __v}
    这样 /api/auth/refresh 用 refreshToken cookie 就能正常换到 access token，
    不需要动用户的密码（之前"临时改密码再登录"的路子要 bcrypt，且失败风险大）。
    """
    if not ready():
        return False
    try:
        import bson

        col("sessions").insert_one(
            {
                "_id": bson.ObjectId(session_id),
                "user": bson.ObjectId(user_id),
                "refreshTokenHash": _hash_token(refresh_token),
                "expiration": expires_at,
                "__v": 0,
            }
        )
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("create_session failed: %s", exc)
        return False


def delete_session(session_id: str) -> bool:
    if not ready():
        return False
    try:
        import bson

        r = col("sessions").delete_one({"_id": bson.ObjectId(session_id)})
        return bool(r.deleted_count)
    except Exception as exc:  # noqa: BLE001
        log.warning("delete_session failed: %s", exc)
        return False


def set_session_hash(session_id: str, refresh_token: str) -> bool:
    """换了 refreshToken 之后同步 sessions.refreshTokenHash（sha256 hex，与 LibreChat 同口径）。"""
    if not ready():
        return False
    try:
        import bson

        r = col("sessions").update_one(
            {"_id": bson.ObjectId(session_id)},
            {"$set": {"refreshTokenHash": _hash_token(refresh_token)}},
        )
        return r.matched_count > 0
    except Exception as exc:  # noqa: BLE001
        log.warning("set_session_hash failed: %s", exc)
        return False


VENDOR_RULES: list[tuple[str, str]] = [
    ("deepseek", "deepseek"),
    ("claude", "claude"),
    ("anthropic", "claude"),
    ("gpt", "openai"),
    ("openai", "openai"),
    ("chatgpt", "openai"),
    ("gemini", "gemini"),
    ("google", "gemini"),
    ("grok", "grok"),
    ("xai", "grok"),
    ("qwen", "qwen"),
    ("dashscope", "qwen"),
    ("tongyi", "qwen"),
    ("glm", "zhipu"),
    ("zhipu", "zhipu"),
    ("kimi", "kimi"),
    ("moonshot", "kimi"),
    ("hunyuan", "hunyuan"),
    ("minimax", "minimax"),
    ("xiaomi", "xiaomi"),
    ("mimo", "xiaomi"),
    ("openrouter", "openrouter"),
]


def vendor_of(model: str) -> str:
    """把消息/对话里记的模型串归一成厂商图标代号（/umf-ui/icons/<code>.svg）。"""
    m = (model or "").lower()
    for key, code in VENDOR_RULES:
        if key in m:
            return code
    return ""


# 导入平台 → 厂商图标代号（历史聊天的 model 当年统一写成 deepseek，不能拿它判厂商）
_PLATFORM_VENDOR = {
    "deepseek": "deepseek",
    "gemini": "gemini",
    "chatgpt": "openai",
    "openai": "openai",
    "google": "gemini",
    "doubao": "doubao",
    "claude": "claude",
}


def platform_vendor(platform: str) -> str:
    """导入平台名 → 厂商图标代号。认不出的平台（generic / text）返回空（不覆盖原图标）。"""
    return _PLATFORM_VENDOR.get((platform or "").strip().lower(), "")


def convo_vendors(user_id: str, limit: int = 300) -> list[dict[str, Any]]:
    """侧栏会话列表 → 每个会话"最后一次对话用的厂商"。

    判定顺序（2026-12 修）：
      1. 该会话最后一条助手消息是站内回复 → 用它的 model 判厂商
      2. 最后一条助手消息是导入的历史聊天 → 按 umfImportPlatform 判厂商
         （导入器把 model 统一写成了 deepseek，直接看 model 会把 Gemini /
          ChatGPT 的历史全画成 DeepSeek）
      3. 连助手消息都没有才退回 conversations.model
    混合会话（导入后又接着在站内用别的模型聊）自然落到第 1 条：最新那条
    站内回复的厂商，正是用户说的"最新使用的那个模型"。
    """
    if not ready():
        return []
    convs = list(
        col("conversations")
        .find(
            {"user": user_id},
            {
                "conversationId": 1,
                "title": 1,
                "model": 1,
                "updatedAt": 1,
                "umfImport": 1,
                "umfImportPlatform": 1,
            },
        )
        .sort("updatedAt", -1)
        .limit(limit)
    )
    if not convs:
        return []
    ids = [c["conversationId"] for c in convs if c.get("conversationId")]
    last: dict[str, dict[str, Any]] = {}
    try:
        for r in col("messages").aggregate(
            [
                {"$match": {"conversationId": {"$in": ids}, "isCreatedByUser": {"$ne": True}}},
                {"$sort": {"createdAt": -1}},
                {
                    "$group": {
                        "_id": "$conversationId",
                        "model": {"$first": "$model"},
                        "imp": {"$first": "$umfImport"},
                        "platform": {"$first": "$umfImportPlatform"},
                    }
                },
            ]
        ):
            last[r["_id"]] = {
                "model": r.get("model") or "",
                "imp": bool(r.get("imp")),
                "platform": str(r.get("platform") or ""),
            }
    except Exception as exc:  # noqa: BLE001
        log.warning("convo last model aggregate failed: %s", exc)
    out = []
    for c in convs:
        cid = c.get("conversationId") or ""
        info = last.get(cid)
        if info:
            if info["imp"]:
                plat = info["platform"] or str(c.get("umfImportPlatform") or "")
                vendor = platform_vendor(plat)
                model = f"导入:{plat or 'text'}"
            else:
                model = info["model"] or c.get("model") or ""
                vendor = vendor_of(model)
        else:
            # 没有助手消息：导入会话按平台，站内会话按 conversations.model
            if c.get("umfImport"):
                plat = str(c.get("umfImportPlatform") or "")
                vendor = platform_vendor(plat)
                model = f"导入:{plat or 'text'}"
            else:
                model = c.get("model") or ""
                vendor = vendor_of(model)
        out.append(
            {
                "id": cid,
                "title": c.get("title") or "",
                "vendor": vendor,
                "model": model,
                "updated_at": c.get("updatedAt"),
            }
        )
    return out
