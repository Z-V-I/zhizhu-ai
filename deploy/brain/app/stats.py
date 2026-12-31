"""数据统计（后台 + 主站共用）。

口径全部来自 LibreChat 的 Mongo：
  · messages.tokenCount   每轮消耗的 token（LibreChat 自己算好的）
  · messages.model        这一轮用的模型（卡片代号，如 deepseek / claude-god）
  · messages.createdAt    时间（热力图按 Asia/Shanghai 归日）
  · conversations         对话数

价格从 librechat.yaml 的模型卡描述里解析（"聊天 编程 · 国产 · 纯文本 · ¥0.65/1.3"
→ 输入 ¥0.65 / 输出 ¥1.3 每百万 token）。**不另写一份价目表**：改价只改 yaml 一处，
统计和模型卡永远一致，不会出现"卡上是新价、统计是旧价"。

"等比价格"= 按各模型实际用量等比例折算成钱（不是订阅价、不是套餐价）。
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from . import mg

log = logging.getLogger("brain.stats")

YAML_PATH = os.getenv("LIBRECHAT_YAML", "/app/librechat.yaml")
TZ = "Asia/Shanghai"

_PRICE_RE = re.compile(r"¥\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*([0-9]+(?:\.[0-9]+)?)")

# 没有在卡片描述里写价的模型，按同厂商最便宜那张卡兜底（避免整张图里漏一块）
_VENDOR_FALLBACK = {
    "openai": "gpt",
    "claude": "claude",
    "deepseek": "deepseek",
}


def specs() -> list[dict[str, Any]]:
    """解析 librechat.yaml 里的 modelSpecs.list。

    不引 PyYAML：这个文件是我们自己按固定格式写的，只需要读四个键
    （name / label / description / iconURL / preset.model），用正则足够，
    也少装一个依赖。万一哪天格式改得正则认不出来了，返回空表，
    统计页只是少了价格，不会 500。
    """
    out: list[dict[str, Any]] = []
    try:
        raw = open(YAML_PATH, encoding="utf-8").read()
        i = raw.find("modelSpecs:")
        if i < 0:
            return out
        block = raw[i:]
        # 只看 list: 下面的条目；遇到下一个顶级键（顶格、非 # 注释）就停
        j = block.find("list:")
        if j >= 0:
            block = block[j:]
        items = re.split(r"\n\s*-\s+name:\s*", "\n" + block)[1:]
        for it in items:
            name = it.split("\n", 1)[0].strip().strip('"\'')
            m_label = re.search(r'\n\s+label:\s*"([^"]*)"', it)
            m_desc = re.search(r'\n\s+description:\s*"([^"]*)"', it)
            m_icon = re.search(r'\n\s+iconURL:\s*"([^"]*)"', it)
            m_model = re.search(r'\n\s+model:\s*"([^"]*)"', it)
            label = (m_label.group(1) if m_label else name)
            desc = m_desc.group(1) if m_desc else ""
            icon = m_icon.group(1) if m_icon else ""
            pm = _PRICE_RE.search(desc)
            out.append(
                {
                    "name": name,
                    "label": label,
                    "price_in": float(pm.group(1)) if pm else 0.0,
                    "price_out": float(pm.group(2)) if pm else 0.0,
                    "icon": icon.rsplit("/", 1)[-1].replace(".svg", ""),
                    "model": m_model.group(1) if m_model else "",
                }
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("parse librechat.yaml specs failed: %s", exc)
    return out


def resolve_spec(model: str, all_specs: Optional[list[dict[str, Any]]] = None) -> Optional[dict[str, Any]]:
    """消息里的 model 串 → 对应的模型卡（最长匹配优先）。"""
    all_specs = all_specs if all_specs is not None else specs()
    m = (model or "").lower()
    best: Optional[dict[str, Any]] = None
    for s in all_specs:
        n = s["name"].lower()
        if not n:
            continue
        if m == n or m.startswith(n) or n in m or (s.get("model") and s["model"].lower() in m):
            if best is None or len(s["name"]) > len(best["name"]):
                best = s
    if best is None:
        vendor = mg.vendor_of(model)
        fb = _VENDOR_FALLBACK.get(vendor)
        if fb:
            for s in all_specs:
                if s["name"].lower() == fb:
                    return s
        for s in all_specs:
            if s.get("icon") == vendor:
                return s
    return best


def _match_user(uid: Optional[str]) -> dict[str, Any]:
    return {"user": uid} if uid else {}


def _tokens_of(doc: dict[str, Any]) -> tuple[float, float, float]:
    """返回 (total, prompt, completion)。字段缺失时用 3:1 估算输入/输出。"""
    total = float(doc.get("tokenCount") or 0)
    prompt = doc.get("promptTokens")
    completion = doc.get("completionTokens")
    if isinstance(prompt, (int, float)) and isinstance(completion, (int, float)):
        return total or (prompt + completion), float(prompt), float(completion)
    if isinstance(prompt, (int, float)) and not completion:
        p = float(prompt)
        return total or p, p, max(0.0, total - p)
    return total, total * 0.75, total * 0.25


def overview(uid: Optional[str] = None, days: int = 365) -> dict[str, Any]:
    if not mg.ready():
        return {"ok": False, "hint": "Mongo 未连接，统计暂不可用"}

    all_specs = specs()
    base = _match_user(uid)

    # ---------- 总量 ----------
    messages = list(
        mg.col("messages").aggregate(
            [
                {"$match": {**base, "isCreatedByUser": {"$ne": True}}},
                {
                    "$group": {
                        "_id": "$model",
                        "msgs": {"$sum": 1},
                        "tokens": {"$sum": {"$ifNull": ["$tokenCount", 0]}},
                        "prompt": {"$sum": {"$ifNull": ["$promptTokens", 0]}},
                        "completion": {"$sum": {"$ifNull": ["$completionTokens", 0]}},
                        "first": {"$min": "$createdAt"},
                        "last": {"$max": "$createdAt"},
                    }
                },
                {"$sort": {"tokens": -1}},
            ]
        )
    )
    conv_count = mg.col("conversations").count_documents(base)
    user_msg_count = mg.col("messages").count_documents({**base, "isCreatedByUser": True})

    models = []
    total_tokens = 0.0
    total_cost = 0.0
    for r in messages:
        # 聚合出来的字段名是 tokens/prompt/completion，_tokens_of 认的是原始消息的
        # tokenCount/promptTokens/completionTokens —— 这里对齐一下，
        # 否则 total 恒为 0，整页 token 用量和等比价格全是 0（踩过）。
        total, prompt, completion = _tokens_of(
            {
                "tokenCount": r.get("tokens"),
                "promptTokens": r.get("prompt"),
                "completionTokens": r.get("completion"),
            }
        )
        # 聚合里的 prompt/completion 可能全 0（老数据没存），退回估算
        if not (r.get("prompt") or r.get("completion")):
            prompt, completion = total * 0.75, total * 0.25
        else:
            prompt, completion = float(r.get("prompt") or 0), float(r.get("completion") or 0)
            if total <= 0:
                total = prompt + completion
        spec = resolve_spec(str(r.get("_id") or ""), all_specs)
        pin = spec["price_in"] if spec else 0.0
        pout = spec["price_out"] if spec else 0.0
        cost = (prompt / 1e6) * pin + (completion / 1e6) * pout
        total_tokens += total
        total_cost += cost
        models.append(
            {
                "model": str(r.get("_id") or "(未记录)"),
                "label": (spec or {}).get("label") or str(r.get("_id") or "未记录"),
                "vendor": mg.vendor_of(str(r.get("_id") or "")),
                "icon": (spec or {}).get("icon") or mg.vendor_of(str(r.get("_id") or "")),
                "price_in": pin,
                "price_out": pout,
                "messages": int(r.get("msgs") or 0),
                "tokens": int(total),
                "prompt": int(prompt),
                "completion": int(completion),
                "cost": round(cost, 4),
                "first": r.get("first"),
                "last": r.get("last"),
            }
        )

    # ---------- 按日 / 按小时的用量（热力图） ----------
    since = datetime.now(timezone.utc) - timedelta(days=days)
    day_rows = list(
        mg.col("messages").aggregate(
            [
                {"$match": {**base, "createdAt": {"$gte": since}}},
                {
                    "$group": {
                        "_id": {
                            "$dateToString": {"date": "$createdAt", "format": "%Y-%m-%d", "timezone": TZ}
                        },
                        "messages": {"$sum": 1},
                        "tokens": {"$sum": {"$ifNull": ["$tokenCount", 0]}},
                    }
                },
                {"$sort": {"_id": 1}},
            ]
        )
    )
    by_day = [
        {"date": r["_id"], "messages": int(r.get("messages") or 0), "tokens": int(r.get("tokens") or 0)}
        for r in day_rows
        if r.get("_id")
    ]

    hour_rows = list(
        mg.col("messages").aggregate(
            [
                {"$match": {**base, "createdAt": {"$gte": since}}},
                {
                    "$group": {
                        "_id": {
                            "dow": {"$dayOfWeek": {"date": "$createdAt", "timezone": TZ}},
                            "hour": {"$hour": {"date": "$createdAt", "timezone": TZ}},
                        },
                        "messages": {"$sum": 1},
                        "tokens": {"$sum": {"$ifNull": ["$tokenCount", 0]}},
                    }
                }
            ]
        )
    )
    # Mongo 的 $dayOfWeek: 1=周日 ... 7=周六；前端要 0=周一 ... 6=周日
    matrix = [[0 for _ in range(24)] for _ in range(7)]
    matrix_tokens = [[0 for _ in range(24)] for _ in range(7)]
    for r in hour_rows:
        dow = int((r["_id"].get("dow") or 1))  # 1..7
        row = (dow + 5) % 7  # 1(日)->6, 2(一)->0 ... 7(六)->5
        h = int(r["_id"].get("hour") or 0)
        matrix[row][h] = int(r.get("messages") or 0)
        matrix_tokens[row][h] = int(r.get("tokens") or 0)

    # 最近活跃时间
    last_msg = mg.col("messages").find_one(base, {"createdAt": 1}, sort=[("createdAt", -1)])
    first_msg = mg.col("messages").find_one(base, {"createdAt": 1}, sort=[("createdAt", 1)])

    return {
        "ok": True,
        "scope": uid or "all",
        "conversations": int(conv_count),
        "assistant_messages": int(sum(m["messages"] for m in models)),
        "user_messages": int(user_msg_count),
        "tokens": int(total_tokens),
        "cost": round(total_cost, 4),
        "currency": "¥",
        "models": models,
        "by_day": by_day,
        "by_hour": {"messages": matrix, "tokens": matrix_tokens},
        "first_at": (first_msg or {}).get("createdAt"),
        "last_at": (last_msg or {}).get("createdAt"),
        "specs": [
            {
                "name": s["name"],
                "label": s["label"],
                "price_in": s["price_in"],
                "price_out": s["price_out"],
                "icon": s["icon"],
            }
            for s in all_specs
        ],
        "generated_at": datetime.now(timezone.utc),
    }
