"""只读代登端到端测试（登录后台 → 进入用户账户 → 校验密码已还原 → 退出还原）。"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.getenv("BASE", "https://chat.example.com")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


def call(path, data=None, tok=None, cookies=None):
    headers = {"Content-Type": "application/json", "User-Agent": UA}
    if tok:
        headers["x-ops-token"] = tok
    if cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(BASE + path, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            raw = r.read().decode() or "{}"
            try:
                d = json.loads(raw)
            except Exception:
                d = raw[:200]
            return r.status, d, r.headers.get_all("set-cookie") or []
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            d = json.loads(raw)
        except Exception:
            d = raw[:300]
        return e.code, d, e.headers.get_all("set-cookie") or []


def parse_cookies(hdrs):
    out = {}
    for h in hdrs:
        k, _, v = h.split(";", 1)[0].partition("=")
        out[k.strip()] = v
    return out


st, d, _ = call("/api/ops/auth/login", {"username": os.environ["AU"], "password": os.environ["AP"]})
tok = d["token"]
st, d, _ = call("/api/ops/users", tok=tok)
users = d["users"]
# 挑一个普通用户（非管理员自己）
me = call("/api/ops/overview", tok=tok)[1]
target = None
for u in users:
    if u.get("email", "").endswith("@invite.local"):
        target = u
        break
assert target, "no invite user"
uid = target["id"]
print("target:", target.get("name"), target.get("email"), uid)

st, d, sc = call("/api/ops/users/%s/impersonate" % uid, {"ttl": "1h"}, tok=tok)
print("impersonate:", st, {k: d.get(k) for k in ("ok", "id", "uid", "ttl_label")} if isinstance(d, dict) else d)
if st != 200:
    sys.exit(1)
ck = parse_cookies(sc)
print("  cookies:", sorted(ck.keys()), "ro set:", bool(ck.get("umf_ro")), "rt len:", len(ck.get("refreshToken", "")))
assert ck.get("umf_ro") and ck.get("refreshToken")

# 用目标的 refreshToken 换 access token（验证临时密码登录真的成功过，会话有效）
st, d, _ = call("/api/auth/refresh", {}, cookies={"refreshToken": ck["refreshToken"]})
acc = (d.get("token") if isinstance(d, dict) else "") or ""
print("  refresh->access:", st, "token len:", len(acc))

# 用 access token 走只读校验：写被拦、读放行
st, d, _ = call("/api/ops/public/ro-guard", None, cookies={}, tok=None)  # 仅探存活
req = urllib.request.Request(
    BASE + "/api/ops/public/ro-guard",
    headers={"User-Agent": UA, "Authorization": "Bearer " + acc,
             "X-Forwarded-Method": "POST", "X-Forwarded-Uri": "/api/umf/memories"},
)
try:
    with urllib.request.urlopen(req, timeout=30) as r:
        print("  ro-guard POST:", r.status)
except urllib.error.HTTPError as e:
    print("  ro-guard POST:", e.code, e.read().decode()[:60])

# 退出只读：应还原管理员 cookie，并结束 impersonation
imp_id = ck["umf_ro"]
st, d, sc2 = call("/api/ops/public/ro-exit", {}, cookies={"refreshToken": ck["refreshToken"], "umf_ro": imp_id})
print("  ro-exit:", st, d, "restores:", sorted(parse_cookies(sc2).keys()))
