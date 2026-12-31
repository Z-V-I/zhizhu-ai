"""后台接口冒烟：用 .env 里的管理员账号登录，然后查几个新接口。"""
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.getenv("BASE", "https://chat.example.com")


def call(path, data=None, tok=None):
    headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
    if tok:
        headers["x-ops-token"] = tok
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(BASE + path, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode() or "{}"
            return r.status, json.loads(raw)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]


st, d = call("/api/ops/auth/login", {"username": os.environ["AU"], "password": os.environ["AP"]})
print("login", st, type(d).__name__)
if st != 200:
    print(d)
    sys.exit(1)
tok = d["token"]

st, d = call("/api/ops/users", tok=tok)
print("users", st, "n=", len(d.get("users", [])) if isinstance(d, dict) else d)
if isinstance(d, dict) and d.get("users"):
    u = d["users"][0]
    print("  keys:", sorted(u.keys()))
    print("  sample:", {k: u.get(k) for k in ("name", "orig_name", "code", "last_login", "changes")})

st, d = call("/api/ops/invites", tok=tok)
print("invites", st, "n=", len(d.get("items", d.get("invites", []))) if isinstance(d, dict) else d)
if isinstance(d, dict):
    items = d.get("items") or d.get("invites") or []
    if items:
        print("  keys:", sorted(items[0].keys()))

st, d = call("/api/ops/stats", tok=tok)
print("ops stats", st, "ok=", d.get("ok") if isinstance(d, dict) else d,
      "convs=", d.get("conversations") if isinstance(d, dict) else "", "tokens=", d.get("tokens") if isinstance(d, dict) else "")

st, d = call("/api/ops/messages", tok=tok)
print("ops messages", st, str(d)[:150])

st, d = call("/api/ops/logins?limit=5", tok=tok)
print("logins", st, "n=", len(d.get("items", d.get("events", []))) if isinstance(d, dict) else d)
if isinstance(d, dict):
    items = d.get("events") or d.get("items") or []
    if items:
        print("  sample:", {k: items[0].get(k) for k in ("actor", "user_id", "email", "ok", "reason")})
