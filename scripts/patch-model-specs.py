#!/usr/bin/env python3
"""批量改写 librechat.yaml 里 modelSpecs 的 description / iconURL。

为什么用脚本而不是手改 15 处：
  这段格式是**约定**，前端（umf-ui.js 的 parseModelDesc）按 ` · ` 严格解析，
  少一个空格、写成"图像"而不是"图片"，那行就不会被重绘成胶囊，直接显示原文。
  集中在一张表里改，比在 300 行 yaml 里逐个找更不容易漏。

用法：
    python scripts/patch-model-specs.py            # 就地改
    python scripts/patch-model-specs.py --dry-run  # 只看会改成什么
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

YAML = Path(__file__).resolve().parent.parent / "deploy" / "librechat" / "librechat.yaml"

# code → (能力, 国别, 是否支持图片, 图标名)
#
# ★ 能力只允许 "聊天" / "编程" / "聊天 编程"。前端词表写死这两个词，
#   出现别的词就整行不重绘（宁可显示原文，也不要把原文藏掉又画不出来）。
# ★ 国别只允许 "国产" / "进口"。它是给人看的，也是给"要不要在意数据出境"看的，
#   所以按**模型归属**判，不按接入方式判：Kimi / MiniMax 走 OpenRouter 中转，
#   但模型是国产的，仍然标"国产"。
# ★ 图片支持按"这张卡实际能不能收图"填，不是按上游模型能力填。
#   LibreChat 只把图片发给它认得的视觉型号（validateVisionModel 里那张
#   visionModels 表，靠型号名子串匹配），而我们的卡名是代号（qwen / kimi …），
#   不含 gpt-4.1 / gemini-2.5 / claude-3 这类关键字，图片会被当成普通附件丢掉。
#   所以"上游收图"≠"这张卡能收图"，这里一律以后者为准。
SPECS: dict[str, tuple[str, str, bool, str]] = {
    "claude-god":    ("聊天 编程", "进口", True,  "claude"),
    "gpt-god":       ("聊天 编程", "进口", True,  "openai"),
    "deepseek":      ("聊天 编程", "国产", False, "deepseek"),
    "deepseek-lite": ("聊天",     "国产", False, "deepseek"),
    "gpt":           ("聊天 编程", "进口", True,  "openai"),
    "xiaomi":        ("聊天",     "国产", False, "xiaomi"),
    "kimi":          ("聊天 编程", "国产", False, "kimi"),
    "qwen":          ("聊天 编程", "国产", False, "qwen"),
    "glm":           ("聊天 编程", "国产", False, "zhipu"),
    "hunyuan":       ("聊天",     "国产", False, "hunyuan"),
    "minimax":       ("聊天",     "国产", False, "minimax"),
    "gemini":        ("聊天 编程", "进口", True,  "gemini"),
    "grok":          ("聊天",     "进口", True,  "grok"),
    "claude":        ("聊天 编程", "进口", True,  "claude"),
    # 纯展示卡（前端 pointer-events:none，永远选不到）。价格取 OpenRouter 上
    # 最贵的 OpenAI 型号 gpt-5.5-pro，就是要让人看见"还有更贵的"。
    "gpt-god-max":   ("聊天 编程", "进口", True,  "openai"),
}

# 价格：¥ / 百万 tokens，先入后出。
#
# 来源与口径（很重要，别凭印象填）：
#   · 走 OpenRouter 的卡：取 openrouter.ai/api/v1/models 的 pricing.prompt / pricing.completion，
#     每 token 美元价 × 1e6 × 7.2（汇率按 7.2 折算，只作展示参考）。
#   · 直连的卡（DeepSeek 官方 / MiniMax 官方）：OpenRouter 上没有我们的直连价，
#     这里填的是同型号在 OpenRouter 的挂牌价，**只作参考**，实际以厂商账单为准。
#   · 一律不含缓存命中价、不含阶梯价，也不含 OpenRouter 的手续费差异。
#
# ★ 为什么价格不再写进 yaml 的 description 里、而是单独一张表：
#   型号一换价格就变，而这张表跟 SPECS 挨着，换型号时不容易漏改价格。
#   写进 description 只是**输出**，源头在这里。
PRICE: dict[str, tuple[float, float]] = {
    "claude-god":    (57.6,  288.0),
    "gpt-god":       (57.6,  288.0),
    "deepseek":      (0.65,  1.30),
    "deepseek-lite": (0.37,  4.08),
    "gpt":           (0.72,  2.88),
    "xiaomi":        (1.01,  2.02),
    "kimi":          (4.68,  24.55),
    "qwen":          (0.22,  0.94),
    "glm":           (0.44,  2.88),
    "hunyuan":       (0.25,  1.01),
    "minimax":       (0.54,  2.16),
    "gemini":        (0.72,  2.88),
    "grok":          (9.0,   18.0),
    "claude":        (0.72,  3.60),
    "gpt-god-max":   (216.0, 1296.0),
}


def money(v: float) -> str:
    """57.60 → "57.6"，0.94 → "0.94"，288.0 → "288"。
    卡片上空间极窄，多余的小数位必须砍掉，否则价格会把整行挤断。"""
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return s or "0"


BLOCK = re.compile(r'^    - name: "([^"]+)"\s*$')


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    lines = YAML.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    cur: str | None = None
    seen: set[str] = set()
    changed = 0

    for line in lines:
        m = BLOCK.match(line)
        if m:
            cur = m.group(1)
            out.append(line)
            continue

        if cur and cur in SPECS:
            caps, country, vision, icon = SPECS[cur]
            pin, pout = PRICE.get(cur, (0.0, 0.0))
            price = f"¥{money(pin)}/{money(pout)}"
            want_desc = (
                f'      description: "{caps} · {country} · '
                f'{"图片" if vision else "纯文本"} · {price}"'
            )
            want_icon = f'      iconURL: "/umf-ui/icons/{icon}.svg"'

            if line.strip().startswith("description:"):
                if line != want_desc:
                    print(f"  {cur:14s} desc  {line.strip()[13:]!r} -> {want_desc.strip()[13:]!r}")
                    changed += 1
                out.append(want_desc)
                seen.add(cur)
                continue

            # iconURL 插在 preset 之前；如果已经有就跳过
            if line.strip() == "preset:":
                if f'iconURL: "/umf-ui/icons/{icon}.svg"' not in "\n".join(out[-6:]):
                    out.append(want_icon)
                out.append(line)
                continue

        out.append(line)

    missing = [c for c in SPECS if c not in seen]
    text = "\n".join(out) + "\n"

    if args.dry_run:
        print(f"\n[dry-run] 会改 {changed} 行；没找到 description 的：{missing or '无'}")
        return 0

    YAML.write_text(text, encoding="utf-8")
    print(f"\n已写回 {YAML}（改动 {changed} 行，缺失 {missing or '无'}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
