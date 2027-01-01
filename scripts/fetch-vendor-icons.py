#!/usr/bin/env python3
"""把各家厂商的图标抓下来，改写成"两套主题都看得清"的固定色 SVG。

## 为什么要改色

LobeHub 的图标是 `fill="currentColor"` 的单色路径 —— 设计上是给内联 SVG 用的，
`currentColor` 会继承外层文字颜色。但模型卡上的图标是 `<img src>` 加载的，
`currentColor` 没有继承对象，浏览器按默认黑色处理：浅色主题勉强能看，
深色主题直接消失在背景里。

线上没有条件做"图标跟着主题变色"（<img> 读不到外部 CSS），所以折中：
每家用一个**中等明度、饱和度足够**的品牌色，在 #fff 和 #18181b 上都能辨认。
比纯黑/纯白更耐看，也比强行跟随主题稳。

## 为什么不用 base64 内嵌

12 个图标，每个 1~4KB，走静态文件能被浏览器缓存一天，
换图标也不用重新发前端（前端是构建产物，动一次要重新打版本号）。

用法：
    python scripts/fetch-vendor-icons.py            # 输出到 deploy/brain/app/static/icons
    python scripts/fetch-vendor-icons.py --check    # 只检查本地缺哪些
"""

from __future__ import annotations

import argparse
import re
import sys
import urllib.request
from pathlib import Path

# 代号 → (显示名, 品牌色, 来源)
# 来源形如 ("lobehub", "deepseek") 或 ("simpleicons", "xiaomi")
# 这些代号与 providers.py 的厂商 code 一一对应（gpt/gpt-god 共用 openai 的图标）。
ICONS = {
    "deepseek": ("DeepSeek", "#4D6BFE", ("lobehub", "deepseek")),
    "claude": ("Claude", "#D97757", ("lobehub", "claude")),
    "xiaomi": ("小米", "#FF6900", ("simpleicons", "xiaomi")),
    "kimi": ("Kimi", "#7C5CFF", ("lobehub", "kimi")),
    "qwen": ("通义千问", "#615CED", ("lobehub", "qwen")),
    "zhipu": ("智谱", "#3859FF", ("lobehub", "zhipu")),
    "hunyuan": ("腾讯混元", "#2F7BFF", ("lobehub", "hunyuan")),
    "minimax": ("MiniMax", "#F23F5D", ("lobehub", "minimax")),
    "grok": ("xAI", "#6B7280", ("lobehub", "grok")),
    "openrouter": ("OpenRouter", "#6466F1", ("lobehub", "openrouter")),
}

# 手工维护、不参与自动抓取的图标（2026-12 换新）：
#   openai.svg —— OpenAI 2025 新花结（站长指定白色 #FFFFFF），来源 Wikimedia
#                 "OpenAI_logo_2025_(symbol).svg" / 官方 OpenAI-Logos-2025.zip
#   gemini.svg —— Google Gemini 2025 四色圆角四角星（带渐变与柔光滤镜），
#                 来源 Wikimedia "Google_Gemini_icon_2025.svg"
# 这两个是多色/带滤镜的官方标，lobehub 上的还是旧版，自动抓取会把它盖回旧图标，
# 所以这里显式跳过；需要更新时直接替换 deploy/brain/app/static/icons/ 下的文件。
MANUAL = {"openai", "gemini"}

LOBEHUB = "https://cdn.jsdelivr.net/npm/@lobehub/icons-static-svg@1/icons/{slug}.svg"
SIMPLE = "https://cdn.jsdelivr.net/npm/simple-icons@15/icons/{slug}.svg"

OUT = Path(__file__).resolve().parent.parent / "deploy" / "brain" / "app" / "static" / "icons"

_UA = {"User-Agent": "Mozilla/5.0 (compatible; zhizhu-icon-fetch/1.0)"}


def _download(url: str) -> str:
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - 固定白名单域名
        return r.read().decode("utf-8", "ignore")


def _normalize(svg: str, name: str, color: str) -> str:
    """去掉尺寸/style 之类的"内联 SVG 专用"属性，补一个固定填充色。

    保留 viewBox 就够缩放；删掉 height/width/style 让 <img> 按容器大小自适应。
    绝大多数源文件是单 path 或 path 组，把 fill 提到 <svg> 上让子元素继承。
    """
    body = re.search(r"<svg[^>]*>(.*)</svg>", svg, re.S)
    inner = body.group(1) if body else svg

    # 源文件里的 currentColor 一律换成品牌色
    inner = inner.replace('fill="currentColor"', f'fill="{color}"')
    inner = inner.replace("fill:currentColor", f"fill:{color}")
    # 去掉内联 style 里的 flex/line-height（那是给 React 内联用的）
    inner = re.sub(r'\s*style="[^"]*"', "", inner)
    # <title> 对 <img> 无意义，且会让某些浏览器把 SVG 当作文本渲染
    inner = re.sub(r"<title>.*?</title>", "", inner, flags=re.S)

    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f'fill="{color}" role="img" aria-label="{name}">{inner.strip()}</svg>'
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只检查缺失，不下载")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    missing = []

    for code, (name, color, (src, slug)) in ICONS.items():
        if code in MANUAL:
            continue
        dst = OUT / f"{code}.svg"
        if args.check:
            if not dst.exists():
                missing.append(code)
            continue
        url = (LOBEHUB if src == "lobehub" else SIMPLE).format(slug=slug)
        try:
            raw = _download(url)
        except Exception as exc:  # noqa: BLE001
            print(f"  !! {code}: {exc}", file=sys.stderr)
            missing.append(code)
            continue
        out = _normalize(raw, name, color)
        dst.write_text(out, encoding="utf-8")
        print(f"  {code:11s} {name:10s} {color}  {len(out):5d} B")

    if args.check:
        print("缺失:", ", ".join(missing) if missing else "无")
        return 1 if missing else 0
    print(f"\n输出目录：{OUT}")
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
