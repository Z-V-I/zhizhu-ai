-- ============================================================
-- 后台管理：账号 / 邀请码 / 登录记录
-- ------------------------------------------------------------
-- 设计原则与 umf_* 一致：这里存"事实"，不存"视图"。
--   · 管理员账号独立于用户体系（朋友是用户，你是管理员，两套权限）
--   · 邀请码一人一个、一次性，绑定期望昵称，注册后回填 used_by
--   · 登录记录只追加不修改，是审计底稿
-- ============================================================

-- 后台管理员。密码用 PBKDF2-HMAC-SHA256（标准库实现，不引 bcrypt 依赖）。
-- salt 与 hash 分开存，迭代次数写进列里：以后调高迭代数不需要迁移旧记录。
CREATE TABLE IF NOT EXISTS admin_users (
    username    TEXT PRIMARY KEY,
    pw_salt     TEXT NOT NULL,
    pw_hash     TEXT NOT NULL,
    iterations  INT  NOT NULL DEFAULT 260000,
    display_name TEXT NOT NULL DEFAULT '',
    is_owner    BOOLEAN NOT NULL DEFAULT false,
    disabled    BOOLEAN NOT NULL DEFAULT false,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at TIMESTAMPTZ
);

-- 后台会话。不放 JWT：这是单人后台，服务端记住一个随机串最省事，
-- 也能"一键踢下线"（删行即可），比吊销列表简单。
CREATE TABLE IF NOT EXISTS admin_sessions (
    token       TEXT PRIMARY KEY,
    username    TEXT NOT NULL,
    ip          TEXT,
    user_agent  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_admin_sessions_exp ON admin_sessions (expires_at);

-- 邀请码：一人一个。
--   nickname 是"这个人来了应该叫什么"，注册时用来对照，防止码被转发给陌生人。
--   used_by 存最终注册成功的 user_id（Mongo 的 _id），方便后台跳到该用户。
CREATE TABLE IF NOT EXISTS invites (
    code        TEXT PRIMARY KEY,
    nickname    TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    created_by  TEXT NOT NULL DEFAULT 'admin',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ,
    used_at     TIMESTAMPTZ,
    used_by     TEXT,
    used_email  TEXT,
    revoked     BOOLEAN NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS idx_invites_state ON invites (revoked, used_at);

-- 登录记录：用户与管理员共用一张表，actor 区分。
--   为什么不只解析 Caddy 日志：日志会轮转、字段是文本、查起来要 grep；
--   这里写成结构化行，后台能直接按人/按时间/按结果筛。
CREATE TABLE IF NOT EXISTS login_events (
    id         BIGSERIAL PRIMARY KEY,
    actor      TEXT NOT NULL DEFAULT 'user',   -- user | admin
    user_id    TEXT,
    email      TEXT,
    ok         BOOLEAN NOT NULL DEFAULT true,
    reason     TEXT NOT NULL DEFAULT '',
    ip         TEXT,
    user_agent TEXT,
    at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_login_at ON login_events (at DESC);
CREATE INDEX IF NOT EXISTS idx_login_email ON login_events (email, at DESC);

-- 用户画像评价缓存：对一个人的整体判断（由便宜模型生成，按需刷新）
--   放这里而不是每次现算，是因为"评价"要稳定——同一份数据看两次给出两种判断没有意义。
CREATE TABLE IF NOT EXISTS user_reviews (
    user_id     TEXT PRIMARY KEY,
    summary     TEXT NOT NULL DEFAULT '',
    tags        JSONB NOT NULL DEFAULT '[]'::jsonb,
    model       TEXT,
    based_on    JSONB NOT NULL DEFAULT '{}'::jsonb,  -- 统计口径快照，便于判断是否过期
    generated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ----------------------------------------------------------------------------
-- 2026-11 改版：邀请码从"注册门票"变成"通行证"
--   · 第一次使用时由服务端建号，之后凭同一个码登录
--   · 账号的邮箱是生成的（auto_email），密码随机生成后加密回存（pw_enc）
--     否则第二次登录时拿不到密码 —— 朋友那边只有一个码，没有密码可记
--   · 这两列只对新流程有意义；老码（used_at 有值但这两列为空）走邮箱密码登录
-- ----------------------------------------------------------------------------
ALTER TABLE invites ADD COLUMN IF NOT EXISTS auto_email TEXT;
ALTER TABLE invites ADD COLUMN IF NOT EXISTS pw_enc TEXT;

-- ----------------------------------------------------------------------------
-- 2026-11 改版：二维码通行证
--   · 邀请码是"凭据"，但让朋友在手机上敲 10 位码很难受，所以再发一张卡片：
--     扫码 → 打开带 token 的链接 → 直接进站。
--   · **token 不是邀请码本身**。它是另生成的一段 32 字节随机串，与 code 分开存，
--     理由有三个：
--       ① 邀请码会写在纸上/聊天记录里长期存在，扫码链接必须能单独作废、单独过期
--       ② 链接会被转发，转发出去的那一份必须能"掐掉"而不影响原码
--       ③ token 一旦泄漏，泄露的是"这一张卡片"，不是"这个人的账号"
--   · expires_at 为空 = 永久有效（站长自己用），一般发给朋友都设 24h ~ 7d。
--   · used_at 只记第一次，用来回答"这张卡到底有没有人扫过"。
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS invite_links (
    token       TEXT PRIMARY KEY,
    code        TEXT NOT NULL REFERENCES invites(code) ON DELETE CASCADE,
    note        TEXT NOT NULL DEFAULT '',
    created_by  TEXT NOT NULL DEFAULT 'admin',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ,
    revoked     BOOLEAN NOT NULL DEFAULT false,
    used_at     TIMESTAMPTZ,
    hits        INT NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_invite_links_code ON invite_links (code);
CREATE INDEX IF NOT EXISTS idx_invite_links_exp ON invite_links (expires_at);

-- ----------------------------------------------------------------------------
-- 2026-11 新增：账号封禁（"删除账号"其实是不许访问，不真删内容）
--
-- ★ 站长的原话是"删除账号，但不是真把账号内容删掉，可以理解是禁止访问"。
--   所以这里没有任何 DELETE：对话、记忆、画像全留着，只是这个人进不来。
--   这样恢复按钮才有意义 —— 真删了就没法恢复。
--
-- ★ 一件事必须同时做到，缺一条就等于没封住：
--     ① 踢掉所有已登录设备（sessions 删行）
--     ② 废掉密码（改成 "!"：bcryptjs 对非法哈希恒返回 false，登不进来）
--     ③ 作废他手上的邀请码（否则换个浏览器扫一下又进来了）
--     ④ 网关按用户 ID 拒绝模型请求（access token 最长还能活 15 分钟）
--   ④ 是唯一能盖住"已经发出去的 JWT"的那一层，见 main.py 的 chat_completions。
--
-- ★ snapshot 存的是"封禁前长什么样"：密码哈希、邀请码原来的 revoked 值。
--   存 JSONB 而不是开一堆列，是因为以后可能还要备份别的字段（比如 emailVerified），
--   加字段不该再改一次表结构。
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS user_bans (
    user_id     TEXT PRIMARY KEY,
    email       TEXT NOT NULL DEFAULT '',
    name        TEXT NOT NULL DEFAULT '',
    banned_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    banned_by   TEXT NOT NULL DEFAULT 'admin',
    note        TEXT NOT NULL DEFAULT '',
    released_at TIMESTAMPTZ,                     -- 有值 = 已恢复（保留行，作为审计）
    snapshot    JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_user_bans_active ON user_bans (released_at) WHERE released_at IS NULL;

-- ----------------------------------------------------------------------------
-- 2026-12 新增
-- ----------------------------------------------------------------------------

-- 用户自助变更日志（改昵称 / 改登录码）。后台用户管理里单独一栏显示。
CREATE TABLE IF NOT EXISTS user_changes (
    id         BIGSERIAL PRIMARY KEY,
    user_id    TEXT NOT NULL DEFAULT '',
    email      TEXT NOT NULL DEFAULT '',
    kind       TEXT NOT NULL,                   -- nickname | password
    old_value  TEXT NOT NULL DEFAULT '',
    new_value  TEXT NOT NULL DEFAULT '',
    actor      TEXT NOT NULL DEFAULT 'user',    -- user | admin
    ip         TEXT NOT NULL DEFAULT '',
    at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_user_changes_uid ON user_changes (user_id, at DESC);

-- 后台留言（管理员 → 用户）。主站登录后会弹出一次展示。
CREATE TABLE IF NOT EXISTS user_messages (
    id         BIGSERIAL PRIMARY KEY,
    user_id    TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT 'admin',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    read_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_user_messages_uid ON user_messages (user_id, created_at DESC);

-- 登录态时长偏好：用户每次登录成功后自己选（1h / 1d / 7d / 1m / 永久）
CREATE TABLE IF NOT EXISTS session_ttl (
    user_id     TEXT PRIMARY KEY,
    ttl_seconds BIGINT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 管理后台「进入用户账户」只读通道。
--   session_id 对应 LibreChat sessions._id；只读判定按 user_id 生效（access token 里
--   没有 sessionId，无法更细粒度），观察期间该用户本人也会被挡在写操作外（可接受）。
--   return_cookie 保存管理员进只读模式前的 Cookie 头，退出时原样还原。
CREATE TABLE IF NOT EXISTS impersonations (
    id            TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL DEFAULT '',
    user_id       TEXT NOT NULL,
    admin         TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at    TIMESTAMPTZ,
    ended_at      TIMESTAMPTZ,
    return_cookie TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_impersonations_uid ON impersonations (user_id) WHERE ended_at IS NULL;

-- 每用户一次性提醒状态（首次登录改密提醒的「稍后」时间）
CREATE TABLE IF NOT EXISTS user_meta (
    user_id          TEXT PRIMARY KEY,
    pwd_snooze_until TIMESTAMPTZ,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 邀请码上的「当前昵称」（原始昵称仍在 nickname 列，注册后不改）
ALTER TABLE invites ADD COLUMN IF NOT EXISTS nickname_now TEXT NOT NULL DEFAULT '';

-- 网关逐轮 token 流水（2026-12）：/v1/chat/completions 每完成一轮写入一条。
--   输入/输出取自上游响应的 usage（流式取最后一个带 usage 的 SSE 块），
--   是"这一轮真实发给模型的输入 + 这一轮真实生成的输出"，不是消息本身长度。
--   聊天记录里 LibreChat 也会把同一份用量写进 messages.metadata.usage，
--   统计以后者为主；这张表是网关侧的原始流水账，便于核对/审计。
CREATE TABLE IF NOT EXISTS token_usage (
    id                BIGSERIAL PRIMARY KEY,
    user_id           TEXT NOT NULL DEFAULT '',
    conversation_id   TEXT NOT NULL DEFAULT '',
    model             TEXT NOT NULL DEFAULT '',
    prompt_tokens     INT NOT NULL DEFAULT 0,
    completion_tokens INT NOT NULL DEFAULT 0,
    total_tokens      INT NOT NULL DEFAULT 0,
    cache_read        INT NOT NULL DEFAULT 0,
    stream            BOOLEAN NOT NULL DEFAULT false,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_token_usage_uid ON token_usage (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_token_usage_conv ON token_usage (conversation_id);
