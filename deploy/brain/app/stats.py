"""数据统计（后台 + 主站共用）。

## 口径（2026-12 重写，务必先读完再改）

1. **站内对话的 token 是"每一轮真实用量"**，来自 LibreChat 助手消息上的
   `metadata.usage`：
     · input   —— 这一轮发给模型的全部输入（含历史上下文、系统提示、记忆召回）
     · output  —— 这一轮模型实际生成的输出
   `tokenCount` 只是"这一条消息本身的输出 token"，绝不能当作整轮消耗 ——
   一轮对话的输入往往是输出的几十上百倍。
   网关（/v1/chat/completions）另外把每一轮的 input/output 记进 Postgres
   的 token_usage 表，作为流水账备查。

2. **导入的历史聊天 + 部署这个口径之前的老消息**没有逐轮 usage，用数学方法估：
   按时间顺序把这通对话里"这一轮之前所有消息的估算 token 之和"当作输入，
   把"这一条助手回复的估算 token"当作输出，每一轮相加。
   估算单条消息 token：tokenCount（导入器 / LibreChat 已写）或 文本长度 // 2。

3. **来源三分**：all = 全部聊天记录；site = 在本网站消费的聊天（非 umfImport）；
   import = 导入的历史聊天（umfImport=true）。

4. **导入记录的模型/厂商不能一律当 DeepSeek**：导入器当时把 model 统一写成
   deepseek，但每条消息都保留了 `umfImportPlatform`（deepseek / gemini /
   chatgpt / doubao / generic / text），统计按这个平台归属厂商与模型卡。

5. 价格从 librechat.yaml 的模型卡描述里解析（"… · ¥0.65/1.3" → 输入 / 输出
   每百万 token）。导入记录按"同厂商模型卡"的价格做等价折算（没有对应卡则 0）。
"""

from __future__ import annotations

import logging
import os
import re
from collections import defaultdict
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

# 导入平台 → (厂商图标代号, 展示名, 对应模型卡 name)
_PLATFORM_INFO: dict[str, tuple[str, str, str]] = {
    "deepseek": ("deepseek", "DeepSeek（历史导入）", "deepseek"),
    "gemini": ("gemini", "Gemini（历史导入）", "gemini"),
    "chatgpt": ("openai", "ChatGPT（历史导入）", "gpt"),
    "doubao": ("doubao", "豆包（历史导入）", ""),
    "generic": ("", "通用格式（历史导入）", ""),
    "text": ("", "纯文本（历史导入）", ""),
}
# 平台别名 → 规范平台（导入器可能写出 chatgpt / openai 之类）
_PLATFORM_ALIAS = {
    "openai": "chatgpt",
    "gpt": "chatgpt",
    "google": "gemini",
    "claude": "deepseek",  # 导入器目前没有 claude 平台；防御性兜底
}


def specs() -> list[dict[str, Any]]:
    """解析 librechat.yaml 里的 modelSpecs.list。

    不引 PyYAML：这个文件是我们自己按固定格式写的，只需要读几个键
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
    """消息里的 model 串 → 对应的模型卡。

    匹配优先级（2026-12 修）：
      1. 名字或卡片 preset.model 完全相等 —— 例如 gpt-4.1-nano 必须落到
         「ChatGPT」卡（preset.model 就是 gpt-4.1-nano），而不是因为
         gpt-god-max 的 preset.model "gpt" 是它的前缀就被最贵那张卡吃掉。
      2. 卡片 name 是 model 的前缀 / 子串（最长优先）。
      3. preset.model 与 model 互相包含（最长优先）。
      4. 同厂商模型卡兜底。
    """
    all_specs = all_specs if all_specs is not None else specs()
    m = (model or "").lower().strip()
    if not m:
        return None
    # 1) 精确：name 或 preset.model
    for s in all_specs:
        if m == s["name"].lower() or (s.get("model") and m == s["model"].lower()):
            return s
    # 2) 卡片 name 前缀 / 子串
    best: Optional[dict[str, Any]] = None
    for s in all_specs:
        n = s["name"].lower()
        if n and (m.startswith(n) or n in m):
            if best is None or len(n) > len(best["name"]):
                best = s
    if best is not None:
        return best
    # 3) preset.model 互相包含
    best = None
    best_len = -1
    for s in all_specs:
        sm = (s.get("model") or "").lower()
        if sm and (sm in m or m in sm):
            if len(sm) > best_len:
                best, best_len = s, len(sm)
    if best is not None:
        return best
    # 4) 同厂商兜底
    vendor = mg.vendor_of(model)
    fb = _VENDOR_FALLBACK.get(vendor)
    if fb:
        for s in all_specs:
            if s["name"].lower() == fb:
                return s
    for s in all_specs:
        if s.get("icon") == vendor:
            return s
    return None


def _spec_by_name(name: str, all_specs: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not name:
        return None
    for s in all_specs:
        if s["name"].lower() == name.lower():
            return s
    return None


def _import_meta(platform: str, all_specs: list[dict[str, Any]]) -> dict[str, Any]:
    """导入平台 → 模型归属（展示名 / 厂商图标 / 等价单价）。"""
    p = (platform or "").strip().lower() or "text"
    p = _PLATFORM_ALIAS.get(p, p)
    vendor, label, spec_name = _PLATFORM_INFO.get(p, ("", f"{p}（历史导入）", ""))
    spec = _spec_by_name(spec_name, all_specs)
    if spec is None and vendor:
        spec = _spec_by_name(_VENDOR_FALLBACK.get(vendor, vendor), all_specs)
        if spec is None:
            for s in all_specs:
                if s.get("icon") == vendor:
                    spec = s
                    break
    return {
        "key": "import:" + p,
        "model": "导入:" + p,
        "label": (label if p in _PLATFORM_INFO else f"{p}（历史导入）"),
        "vendor": vendor,
        "icon": (spec or {}).get("icon") or vendor,
        "price_in": spec["price_in"] if spec else 0.0,
        "price_out": spec["price_out"] if spec else 0.0,
    }


def _match_user(uid: Optional[str]) -> dict[str, Any]:
    return {"user": uid} if uid else {}


def _aware(ts: Any) -> Optional[datetime]:
    if not isinstance(ts, datetime):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _est_tokens(msg: dict[str, Any]) -> float:
    """单条消息的估算 token：tokenCount → len(text)//2 → 1。"""
    tc = msg.get("tokenCount")
    if isinstance(tc, (int, float)) and tc > 0:
        return float(tc)
    tlen = msg.get("_tlen")
    if isinstance(tlen, (int, float)) and tlen > 0:
        return max(1.0, float(tlen) // 2)
    return 1.0


def _num(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _build_rounds(uid: Optional[str], all_specs: list[dict[str, Any]]) -> dict[str, Any]:
    """把消息还原成"一轮轮助手回复"，每轮带真实的（或估算的）输入/输出 token。"""
    base = _match_user(uid)
    pipe = [
        {"$match": base},
        {"$addFields": {"_tlen": {"$strLenCP": {"$ifNull": ["$text", ""]}}}},
        {"$sort": {"createdAt": 1, "_id": 1}},
        {
            "$project": {
                "_id": 0,
                "conversationId": 1,
                "isCreatedByUser": 1,
                "model": 1,
                "tokenCount": 1,
                "promptTokens": 1,
                "completionTokens": 1,
                "umfImport": 1,
                "umfImportPlatform": 1,
                "createdAt": 1,
                "usage": "$metadata.usage",
                "_tlen": 1,
            }
        },
    ]
    msgs = list(mg.col("messages").aggregate(pipe, allowDiskUse=True))

    convs = list(
        mg.col("conversations").find(
            base, {"conversationId": 1, "umfImport": 1, "umfImportPlatform": 1, "model": 1, "createdAt": 1}
        )
    )
    conv_plat: dict[str, str] = {}
    conv_flag: dict[str, bool] = {}
    for c in convs:
        cid = c.get("conversationId") or ""
        if not cid:
            continue
        conv_flag[cid] = bool(c.get("umfImport"))
        if c.get("umfImportPlatform"):
            conv_plat[cid] = str(c.get("umfImportPlatform"))

    by_conv: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in msgs:
        by_conv[m.get("conversationId") or ""].append(m)

    rows: list[dict[str, Any]] = []
    user_counts = {"all": 0, "site": 0, "import": 0}
    conv_src: dict[str, dict[str, bool]] = {}
    # 没有消息的会话也要计入对话数
    for cid, is_imp in conv_flag.items():
        conv_src.setdefault(cid, {"site": not is_imp, "import": is_imp})

    first_at = last_at = None
    for m in msgs:
        ts = _aware(m.get("createdAt"))
        if ts:
            if first_at is None or ts < first_at:
                first_at = ts
            if last_at is None or ts > last_at:
                last_at = ts

    for cid, arr in by_conv.items():
        flags = conv_src.setdefault(cid, {"site": False, "import": bool(conv_flag.get(cid))})
        running = 0.0  # 这一轮之前，整通对话累计的上下文 token（估算口径）
        for m in arr:
            is_user = bool(m.get("isCreatedByUser"))
            is_imp = bool(m.get("umfImport"))
            src = "import" if is_imp else "site"
            est = _est_tokens(m)
            if is_imp:
                flags["import"] = True
            else:
                flags["site"] = True
            if is_user:
                user_counts["all"] += 1
                user_counts[src] += 1
                running += est
                continue

            platform = str(m.get("umfImportPlatform") or conv_plat.get(cid) or "")
            model_raw = str(m.get("model") or "")
            usage = m.get("usage") if isinstance(m.get("usage"), dict) else {}
            uin, uout = _num(usage.get("input")), _num(usage.get("output"))
            real = False
            if src == "site" and (uin is not None or uout is not None) and ((uin or 0) + (uout or 0) > 0):
                prompt = float(uin or 0)
                completion = float(uout) if (uout is not None and uout > 0) else est
                real = True
            elif src == "site" and _num(m.get("promptTokens")) is not None and (
                (_num(m.get("promptTokens")) or 0) + (_num(m.get("completionTokens")) or 0) > 0
            ):
                prompt = float(_num(m.get("promptTokens")) or 0)
                completion = float(_num(m.get("completionTokens")) or 0) or est
                real = True
            else:
                # 导入历史 / 老数据：输入 = 本轮之前所有消息估算 token 之和，输出 = 本条回复估算
                prompt = running
                completion = est

            running += max(est, completion if real else est)

            if src == "import":
                meta = _import_meta(platform, all_specs)
            else:
                spec = resolve_spec(model_raw, all_specs)
                vendor = mg.vendor_of(model_raw)
                meta = {
                    "key": (spec or {}).get("name") or model_raw or "(未记录)",
                    "model": model_raw or "(未记录)",
                    "label": (spec or {}).get("label") or model_raw or "未记录",
                    "vendor": vendor,
                    "icon": (spec or {}).get("icon") or vendor,
                    "price_in": spec["price_in"] if spec else 0.0,
                    "price_out": spec["price_out"] if spec else 0.0,
                }
            total = prompt + completion
            cost = (prompt / 1e6) * meta["price_in"] + (completion / 1e6) * meta["price_out"]
            rows.append(
                {
                    "src": src,
                    "key": meta["key"],
                    "model": meta["model"],
                    "label": meta["label"],
                    "vendor": meta["vendor"],
                    "icon": meta["icon"],
                    "price_in": meta["price_in"],
                    "price_out": meta["price_out"],
                    "prompt": prompt,
                    "completion": completion,
                    "tokens": total,
                    "cost": cost,
                    "real": real,
                    "ts": _aware(m.get("createdAt")),
                    "conv": cid,
                }
            )

    return {
        "rows": rows,
        "convs": conv_src,
        "user_counts": user_counts,
        "first_at": first_at,
        "last_at": last_at,
    }


def _pick(rows: list[dict[str, Any]], source: str) -> list[dict[str, Any]]:
    if source == "all":
        return rows
    return [r for r in rows if r["src"] == source]


def overview(uid: Optional[str] = None, days: int = 365, source: str = "all") -> dict[str, Any]:
    if not mg.ready():
        return {"ok": False, "hint": "Mongo 未连接，统计暂不可用"}
    src = (source or "all").strip().lower()
    if src not in ("all", "site", "import"):
        src = "all"

    all_specs = specs()
    built = _build_rounds(uid, all_specs)
    rows = built["rows"]
    conv_map = built["convs"]

    def count_convs(want: str) -> int:
        if want == "all":
            return len(conv_map)
        return sum(1 for f in conv_map.values() if f.get(want))

    # ---------- 按来源汇总 ----------
    def summarize(s: str) -> dict[str, Any]:
        rr = _pick(rows, s)
        by_model: dict[str, dict[str, Any]] = {}
        total_tokens = 0.0
        total_cost = 0.0
        tot_prompt = 0.0
        tot_completion = 0.0
        for r in rr:
            m = by_model.get(r["key"])
            if m is None:
                m = by_model[r["key"]] = {
                    "model": r["model"],
                    "label": r["label"],
                    "vendor": r["vendor"],
                    "icon": r["icon"],
                    "price_in": r["price_in"],
                    "price_out": r["price_out"],
                    "messages": 0,
                    "tokens": 0.0,
                    "prompt": 0.0,
                    "completion": 0.0,
                    "cost": 0.0,
                    "first": r["ts"],
                    "last": r["ts"],
                }
            m["messages"] += 1
            m["tokens"] += r["tokens"]
            m["prompt"] += r["prompt"]
            m["completion"] += r["completion"]
            m["cost"] += r["cost"]
            if r["ts"]:
                if m["first"] is None or r["ts"] < m["first"]:
                    m["first"] = r["ts"]
                if m["last"] is None or r["ts"] > m["last"]:
                    m["last"] = r["ts"]
            total_tokens += r["tokens"]
            total_cost += r["cost"]
            tot_prompt += r["prompt"]
            tot_completion += r["completion"]
        models = []
        for m in sorted(by_model.values(), key=lambda x: -x["tokens"]):
            models.append(
                {
                    "model": m["model"],
                    "label": m["label"],
                    "vendor": m["vendor"],
                    "icon": m["icon"],
                    "price_in": m["price_in"],
                    "price_out": m["price_out"],
                    "messages": int(m["messages"]),
                    "tokens": int(round(m["tokens"])),
                    "prompt": int(round(m["prompt"])),
                    "completion": int(round(m["completion"])),
                    "cost": round(m["cost"], 4),
                    "first": m["first"],
                    "last": m["last"],
                }
            )
        return {
            "conversations": int(count_convs(s)),
            "assistant_messages": len(rr),
            "user_messages": int(built["user_counts"].get(s, 0)),
            "tokens": int(round(total_tokens)),
            "prompt": int(round(tot_prompt)),
            "completion": int(round(tot_completion)),
            "cost": round(total_cost, 4),
            "models": models,
        }

    picked = _pick(rows, src)
    summary = summarize(src)

    # ---------- 按日 / 按小时的用量（热力图，跟随来源筛选） ----------
    since = datetime.now(timezone.utc) - timedelta(days=days)
    day_acc: dict[str, list[float]] = defaultdict(lambda: [0, 0.0])
    hour_acc: dict[tuple[int, int], list[float]] = defaultdict(lambda: [0, 0.0])
    try:
        from zoneinfo import ZoneInfo

        tzinfo = ZoneInfo(TZ)
    except Exception:  # noqa: BLE001
        tzinfo = timezone(timedelta(hours=8))
    for r in picked:
        ts = r["ts"]
        if not ts or ts < since:
            continue
        local = ts.astimezone(tzinfo)
        d = day_acc[local.strftime("%Y-%m-%d")]
        d[0] += 1
        d[1] += r["tokens"]
        # 前端要 0=周一 ... 6=周日
        row = local.weekday()
        key = (row, local.hour)
        h = hour_acc[key]
        h[0] += 1
        h[1] += r["tokens"]

    by_day = [
        {"date": k, "messages": int(int(v[0])), "tokens": int(round(v[1]))}
        for k, v in sorted(day_acc.items())
    ]
    matrix = [[0 for _ in range(24)] for _ in range(7)]
    matrix_tokens = [[0 for _ in range(24)] for _ in range(7)]
    for (row, hour), v in hour_acc.items():
        matrix[row][hour] = int(v[0])
        matrix_tokens[row][hour] = int(round(v[1]))

    # 三种来源的小计（切换按钮上显示条数/用量，也方便一眼核对）
    sources = {}
    for s in ("all", "site", "import"):
        v = summary if s == src else summarize(s)
        sources[s] = {
            "conversations": v["conversations"],
            "assistant_messages": v["assistant_messages"],
            "user_messages": v["user_messages"],
            "tokens": v["tokens"],
            "prompt": v["prompt"],
            "completion": v["completion"],
            "cost": v["cost"],
        }

    return {
        "ok": True,
        "scope": uid or "all",
        "source": src,
        "conversations": summary["conversations"],
        "assistant_messages": summary["assistant_messages"],
        "user_messages": summary["user_messages"],
        "tokens": summary["tokens"],
        "prompt": summary["prompt"],
        "completion": summary["completion"],
        "cost": summary["cost"],
        "currency": "¥",
        "models": summary["models"],
        "sources": sources,
        "by_day": by_day,
        "by_hour": {"messages": matrix, "tokens": matrix_tokens},
        "first_at": built["first_at"],
        "last_at": built["last_at"],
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
