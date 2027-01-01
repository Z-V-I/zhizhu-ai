  /* ================================================================
   * 13. 主站增强（2026-12）
   * ----------------------------------------------------------------
   *   · 侧栏会话头像 → 该会话最后一次对话的厂商
   *   · 设置→账户：修改昵称 / 修改登录码
   *   · 登录成功后选择「登录态维持时间」
   *   · 首次登录改码提醒；后台留言弹窗（一次）
   *   · 数据统计面板（token 用量 / 热力图 / 等比价格 / 模型分布 / 对话数）
   *   · 只读代登（进入用户账户）横幅
   *
   * 所有节点都直接挂在 body 下（弹窗/面板/小条），不往 React 树里插东西；
   * 唯一改的是已有节点的 data-* 属性 + CSS（厂商头像），React 不认识这些属性，
   * 重绘也不会把它们抹掉，万一节点被换掉下一轮轮询会补上。
   * ================================================================ */

  var UMF_VENDORS = ['deepseek', 'claude', 'openai', 'gemini', 'grok', 'qwen', 'zhipu',
    'kimi', 'hunyuan', 'minimax', 'xiaomi', 'openrouter', 'doubao'];

  /* 数据统计图标：iconfont 合集 cid=55031「询价列表」（四宫格看板形），和后台同一个图标 */
  var UMF_STATS_SVG =
    '<svg viewBox="0 0 1024 1024" width="20" height="20" fill="currentColor" aria-hidden="true">' +
    '<path d="M320 128c35.346 0 64 28.654 64 64v192c0 35.346-28.654 64-64 64H128l-0.827-0.005C92.208 447.552 64 419.07 64 384V192c0-35.346 28.654-64 64-64h192zM128 384h192V192H128v192zM320 576c35.346 0 64 28.654 64 64v192c0 35.346-28.654 64-64 64H128l-0.827-0.005C92.208 895.552 64 867.07 64 832V640c0-35.346 28.654-64 64-64h192zM128 832h192V640H128v192zM928 160c17.673 0 32 14.327 32 32 0 17.673-14.327 32-32 32H512c-17.673 0-32-14.327-32-32 0-17.673 14.327-32 32-32h416zM928 373c17.673 0 32 14.327 32 32 0 17.673-14.327 32-32 32H512c-17.673 0-32-14.327-32-32 0-17.673 14.327-32 32-32h416zM928 799c17.673 0 32 14.327 32 32 0 17.673-14.327 32-32 32H512c-17.673 0-32-14.327-32-32 0-17.673 14.327-32 32-32h416zM928 586c17.673 0 32 14.327 32 32 0 17.673-14.327 32-32 32H512c-17.673 0-32-14.327-32-32 0-17.673 14.327-32 32-32h416z"/></svg>';

  var UMF_TTL = [
    ['1h', '1 小时'], ['1d', '1 天'], ['7d', '7 天'], ['1m', '1 个月'], ['forever', '永久']
  ];

  var ums = {
    tok: '', tokAt: 0,
    vendors: {}, vByTitle: {},
    meta: null,
    statsOpen: false, statsBox: null, statsSrc: 'all', statsData: null,
    charts: [], chartThemeSig: '',
    echartsP: null,
    ttlOpen: false, acctBusy: false
  };

  function umfEsc(s) {
    return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }

  /* ---------------- 接口：带 access token（和记忆面板同一套换票口径） ---------------- */
  function umfTok(force) {
    if (!force && ums.tok && Date.now() - ums.tokAt < 600000) return Promise.resolve(ums.tok);
    return fetch('/api/auth/refresh', { method: 'POST', credentials: 'same-origin' })
      .then(function (r) { if (!r.ok) throw new Error('未登录'); return r.json(); })
      .then(function (d) {
        ums.tok = (d && d.token) || '';
        ums.tokAt = Date.now();
        return ums.tok;
      });
  }

  function umfApi(path, opts) {
    opts = opts || {};
    return umfTok().then(function (tk) {
      opts.credentials = 'same-origin';
      opts.headers = Object.assign({}, opts.headers || {}, { Authorization: 'Bearer ' + tk });
      return fetch(path, opts);
    }).then(function (r) {
      if (r.status === 401) { ums.tok = ''; throw new Error('登录已过期，请刷新页面'); }
      return r.text().then(function (t) {
        var d = null;
        try { d = t ? JSON.parse(t) : {}; } catch (e) { d = null; }
        if (!r.ok) {
          var msg = (d && (d.detail || d.message)) || t.slice(0, 200) || ('请求失败 ' + r.status);
          throw new Error(msg);
        }
        return d === null ? t : d;
      });
    });
  }

  function umfToast(msg) {
    try { if (typeof toast === 'function') toast(msg); } catch (e) { /* ignore */ }
  }

  /* ---------------- 样式（全部取原站 CSS 变量，明暗主题自动跟随） ---------------- */
  function umfMainStyle() {
    if (document.getElementById('umf-main-style')) return;
    var css = [
      /* ---- 会话厂商头像：给原图标容器盖上背景，把里面的 svg/img 藏掉 ---- */
      '[data-testid="convo-icon"][data-umf-vend]{background-position:center;background-repeat:no-repeat;background-size:contain}',
      '[data-testid="convo-icon"][data-umf-vend]>*{visibility:hidden !important}'
    ];
    for (var i = 0; i < UMF_VENDORS.length; i++) {
      css.push('[data-testid="convo-icon"][data-umf-vend="' + UMF_VENDORS[i] + '"]{background-image:url(/umf-ui/icons/' + UMF_VENDORS[i] + '.svg?v=4)}');
    }
    css = css.concat([
      /* ---- 数据统计面板：骨架沿用记忆面板（.um-head/.um-card/.um-btn…） ---- */
      '#umf-stats{position:fixed;top:0;right:0;bottom:0;z-index:120;display:flex;flex-direction:column;',
      'overflow:hidden;background:rgb(var(--presentation,33 33 33));color:rgb(var(--text-primary,236 236 236));',
      'font-size:14px;line-height:1.55;-webkit-font-smoothing:antialiased}',
      '#umf-stats .ums-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}',
      '#umf-stats .ums-kv{background:rgb(var(--surface-secondary,33 33 33));border:1px solid rgb(var(--border-light,47 47 47));',
      '  border-radius:12px;padding:14px}',
      '#umf-stats .ums-kv b{display:block;font-size:22px;font-weight:600;line-height:1.25}',
      '#umf-stats .ums-kv span{font-size:12px;color:rgb(var(--text-tertiary,153 150 150))}',
      '#umf-stats .ums-chart{width:100%;height:260px}',
      '#umf-stats .ums-tbl{width:100%;border-collapse:collapse;font-size:13px}',
      '#umf-stats .ums-tbl th{text-align:left;font-weight:500;color:rgb(var(--text-tertiary,153 150 150));padding:6px 8px 6px 0;',
      '  border-bottom:1px solid rgb(var(--border-light,47 47 47));white-space:nowrap}',
      '#umf-stats .ums-tbl td{padding:7px 8px 7px 0;border-bottom:1px solid rgb(var(--border-light,47 47 47));vertical-align:middle}',
      '#umf-stats .ums-tbl img{width:16px;height:16px;vertical-align:-3px;margin-right:6px}',
      '#umf-stats .ums-tbl .muted{color:rgb(var(--text-tertiary,153 150 150));font-size:12px}',
      '#umf-stats .ums-tbl tfoot td{border-top:1px solid rgb(var(--border-medium,66 66 66));border-bottom:none;',
      '  font-weight:600;padding-top:9px;white-space:nowrap}',
      '#umf-stats .ums-tbl tfoot td.muted{font-weight:400}',
      '#umf-stats .ums-scope{width:auto;min-width:140px;max-width:200px;height:32px;padding:0 10px;font-size:13px}',
      '#umf-stats .ums-seg{display:flex;align-items:center;gap:4px;flex-wrap:wrap}',
      '#umf-stats .ums-seg .um-btn{height:30px;padding:0 10px;font-size:12.5px;border-radius:999px;white-space:nowrap}',
      '#umf-stats .ums-seg .um-btn.on{background:rgb(var(--surface-tertiary,47 47 47));border-color:rgb(var(--text-primary,236 236 236))}',
      '#umf-stats .ums-empty{padding:24px 0;text-align:center;color:rgb(var(--text-tertiary,153 150 150));font-size:13px}',

      /* ---- 通用弹窗 ---- */
      '.umf-mask{position:fixed;inset:0;z-index:2000;background:rgba(0,0,0,.55);display:flex;align-items:center;',
      '  justify-content:center;padding:18px;backdrop-filter:blur(2px)}',
      '.umf-pop{width:min(460px,100%);max-height:86vh;overflow:auto;box-sizing:border-box;',
      '  background:rgb(var(--surface-primary,13 13 13));color:rgb(var(--text-primary,236 236 236));',
      '  border:1px solid rgb(var(--border-light,47 47 47));border-radius:16px;padding:22px;',
      '  box-shadow:0 18px 50px rgba(0,0,0,.45);font-size:14px;line-height:1.6}',
      '.umf-pop h3{margin:0 0 6px;font-size:16px;font-weight:600}',
      '.umf-pop p{margin:0 0 14px;color:rgb(var(--text-secondary,205 205 205));font-size:13.5px}',
      '.umf-pop .umf-err{color:rgb(var(--text-destructive,248 113 113));font-size:12.5px;min-height:18px;margin:8px 0 0;word-break:break-word}',
      '.umf-pop .umf-msg{white-space:pre-wrap;word-break:break-word;background:rgb(var(--surface-secondary,33 33 33));',
      '  border:1px solid rgb(var(--border-light,47 47 47));border-radius:12px;padding:12px 14px;font-size:14px;margin-bottom:6px}',
      '.umf-pop .umf-actions{display:flex;justify-content:flex-end;align-items:center;gap:8px;margin-top:16px;flex-wrap:wrap}',
      '.umf-pop code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:15px;letter-spacing:1px;',
      '  background:rgb(var(--surface-tertiary,47 47 47));border-radius:8px;padding:3px 8px}',
      '.umf-ttl{display:flex;flex-wrap:wrap;gap:8px;margin-top:4px}',
      '.umf-ttl .um-btn{flex:1 1 28%;height:38px}',
      '.umf-ttl .um-btn.on{border-color:rgb(var(--text-primary,236 236 236))}',

      /* ---- 只读模式小胶囊（右下角，固定定位自适应，不挡顶部工具栏） ---- */
      '#umf-ro-pill{position:fixed;right:14px;bottom:14px;left:auto;z-index:1500;display:flex;align-items:center;gap:8px;',
      '  max-width:calc(100vw - 28px);box-sizing:border-box;padding:6px 8px 6px 13px;border-radius:999px;',
      '  background:rgb(var(--surface-tertiary,47 47 47));border:1px solid rgb(var(--border-medium,66 66 66));',
      '  color:rgb(var(--text-primary,236 236 236));font-size:12.5px;white-space:nowrap;box-shadow:0 6px 20px rgba(0,0,0,.35)}',
      '#umf-ro-pill .um-btn{height:26px;padding:0 12px;font-size:12px;border-radius:999px;flex:none}',

      /* ---- 设置→账户页的「账户安全」板块 ----
       * 不再悬浮：直接插进账户内容列、紧跟在「个人资料头像 / 修改头像」
       * 那一行的 section 后面，样式照抄原站 section（h3 + 圆角边框盒），
       * 所以位置、间距、主题、手机断点都跟原生设置项一致。 */
      '#umf-acct-more{margin:0 0 28px;padding:0}',
      '#umf-acct-more .umf-acct-h{margin:0 0 8px;padding:0 4px;font-size:12px;font-weight:600;line-height:1.33;',
      '  letter-spacing:.025em;text-transform:uppercase;color:rgb(var(--text-secondary,205 205 205))}',
      '#umf-acct-more .umf-acct-box{border:1px solid rgb(var(--border-light,47 47 47));border-radius:12px;',
      '  overflow:hidden;font-size:14px;line-height:1.5;color:rgb(var(--text-primary,236 236 236))}',
      '#umf-acct-more .umf-acct-row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 16px}',
      '#umf-acct-more .umf-acct-row + .umf-acct-row{border-top:1px solid rgb(var(--border-light,47 47 47))}',
      '#umf-acct-more .umf-acct-lb{min-width:0}',
      '#umf-acct-more .um-btn{height:36px;padding:0 14px;font-size:14px;border-radius:10px;flex:none;',
      '  background:transparent;border-color:rgb(var(--border-light,47 47 47))}',

      /* ---- 小屏 ---- */
      '@media (max-width:768px){',
      '  #umf-stats{left:0 !important;width:100%;right:0}',
      '  #umf-stats .ums-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}',
      '  #umf-stats .ums-chart{height:220px}',
      '  #umf-stats .ums-scope{max-width:150px}',
      '  #umf-stats .ums-seg{width:100%}',
      '  #umf-stats .ums-seg .um-btn{flex:1 1 auto;padding:0 8px}',
      '  #umf-ro-pill{right:10px;bottom:10px;max-width:calc(100vw - 20px)}',
      '  .umf-pop{padding:18px;border-radius:14px}',
      '  .umf-ttl .um-btn{flex:1 1 44%;height:42px;font-size:14px}',
      '  #umf-acct-more .umf-acct-row{padding:11px 14px;gap:8px}',
      '  #umf-acct-more .um-btn{padding:0 12px;font-size:13.5px;height:34px}',
      '}'
    ]);
    var st = document.createElement('style');
    st.id = 'umf-main-style';
    st.textContent = css.join('\n');
    document.head.appendChild(st);
  }

  /* ---------------- 通用弹窗 ---------------- */
  function umfCloseModal(id) {
    var el = document.getElementById(id);
    if (el && el.parentNode) el.parentNode.removeChild(el);
  }

  function umfModal(id, html, opt) {
    umfCloseModal(id);
    opt = opt || {};
    var mask = document.createElement('div');
    mask.className = 'umf-mask';
    mask.id = id;
    mask.innerHTML = '<div class="umf-pop" role="dialog" aria-modal="true">' + html + '</div>';
    document.body.appendChild(mask);
    mask.addEventListener('click', function (e) {
      if (e.target !== mask) return;
      if (opt.sticky) return;
      if (opt.onClose) { try { opt.onClose(); } catch (x) { /* ignore */ } }
      umfCloseModal(id);
    });
    return mask;
  }

  /* ================================================================
   * 13.1 会话列表：厂商头像
   * ================================================================ */
  function umfVendorRefresh() {
    if (isLoginPage()) return;
    umfApi('/api/umf/convos/vendors').then(function (d) {
      var map = {}, byT = {};
      var items = (d && d.items) || [];
      for (var i = 0; i < items.length; i++) {
        var it = items[i];
        if (it.id) map[it.id] = it.vendor || '';
        if (it.title && !(it.title in byT)) byT[it.title] = it.vendor || '';
      }
      ums.vendors = map;
      ums.vByTitle = byT;
      umfVendorTag();
    }).catch(function () { /* 没登录 / 网络抖动：保持原样 */ });
  }

  function umfConvoId(item) {
    try {
      var hk = '';
      for (var k in item) if (k.indexOf('__reactFiber$') === 0 || k.indexOf('__reactInternalInstance$') === 0) hk = k;
      if (hk) {
        var f = item[hk];
        for (var d = 0; d < 8 && f; d++, f = f.return) {
          var p = f.memoizedProps;
          if (p && p.conversation && p.conversation.conversationId) return p.conversation.conversationId;
        }
      }
    } catch (e) { /* fiber 拿不到就跳过 */ }
    try {
      var href = item.getAttribute ? (item.getAttribute('href') || '') : '';
      if (!href) {
        var a0 = item.querySelector ? item.querySelector('a[href^="/c/"]') : null;
        href = a0 ? (a0.getAttribute('href') || '') : '';
      }
      var m = /\/c\/([A-Za-z0-9_-]{8,})/.exec(href);
      return m ? m[1] : '';
    } catch (e2) { return ''; }
  }

  function umfVendorTag() {
    if (isLoginPage()) return;
    try {
      var items = document.querySelectorAll('[data-testid="convo-item"]');
      for (var i = 0; i < items.length; i++) {
        var item = items[i];
        var icon = item.querySelector('[data-testid="convo-icon"]');
        if (!icon) continue;
        /* 会话 id 怎么拿：React 的 convo-item 上没有 href，只有 onClick，
         * 所以顺着 fiber 往上找带 conversation 的 props（同一标题的多个会话
         * 也能分清）；找不到再退回 href / 标题猜。 */
        var cid = umfConvoId(item) || '';
        var t = (item.textContent || '').trim();
        var v = (cid && ums.vendors[cid]) || ums.vByTitle[t] || ums.vByTitle[t.replace(/\s+/g, ' ')] || '';
        if (v) {
          if (icon.getAttribute('data-umf-vend') !== v) icon.setAttribute('data-umf-vend', v);
        } else if (icon.hasAttribute('data-umf-vend')) {
          icon.removeAttribute('data-umf-vend');
        }
      }
      /* 当前对话页面里的消息头像：用这个会话最后一次对话的厂商 */
      var m = /^\/c\/([A-Za-z0-9_-]{6,})/.exec(location.pathname);
      var cv = m ? (ums.vendors[m[1]] || '') : '';
      var all = document.querySelectorAll('[data-testid="convo-icon"]');
      for (var j = 0; j < all.length; j++) {
        var el = all[j];
        if (el.closest('[data-testid="convo-item"]')) continue;
        if (cv) {
          if (el.getAttribute('data-umf-vend') !== cv) el.setAttribute('data-umf-vend', cv);
        } else if (el.hasAttribute('data-umf-vend')) {
          el.removeAttribute('data-umf-vend');
        }
      }
    } catch (e) { /* ignore */ }
  }

  /* ================================================================
   * 13.2 登录态维持时间（每次登录成功后弹一次）
   * ================================================================ */
  function umfAskTtl() {
    if (ums.ttlOpen || isLoginPage()) return;
    ums.ttlOpen = true;
    var html =
      '<h3>登录态维持时间</h3>' +
      '<p>这次登录后，在选定的时间内无需重新登录。主动退出登录会立即失效。</p>' +
      '<div class="umf-ttl" id="umf-ttl-opts">' +
        UMF_TTL.map(function (x) {
          return '<button type="button" class="um-btn" data-ttl="' + x[0] + '">' + x[1] + '</button>';
        }).join('') +
      '</div>' +
      '<div class="umf-err" id="umf-ttl-err"></div>';
    var m = umfModal('umf-ttl-modal', html, { sticky: true });
    m.addEventListener('click', function (e) {
      var b = e.target.closest ? e.target.closest('[data-ttl]') : null;
      if (!b || b.disabled) return;
      var ttl = b.getAttribute('data-ttl');
      var label = b.textContent;
      var all = m.querySelectorAll('[data-ttl]');
      for (var i = 0; i < all.length; i++) all[i].disabled = true;
      b.classList.add('on');
      fetch('/api/ops/public/session-ttl', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ttl: ttl })
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, d: d }; });
      }).then(function (res) {
        if (!res.ok) throw new Error((res.d && (res.d.detail || res.d.message)) || '保存失败');
        ums.ttlOpen = false;
        umfCloseModal('umf-ttl-modal');
        umfToast('登录态维持时间：' + label);
        umfAfterTtl();
      }).catch(function (err) {
        for (var j = 0; j < all.length; j++) all[j].disabled = false;
        b.classList.remove('on');
        var e2 = document.getElementById('umf-ttl-err');
        if (e2) e2.textContent = (err && err.message) || '保存失败，请重试';
      });
    });
  }

  /* 选完时长后：先确认登录态真的还在，再看要不要提醒改码，再弹留言 */
  function umfAfterTtl() {
    if (isLoginPage()) return;
    /* 必须先过登录态：以前这里直接调 /api/umf/me/meta，页面若在未登录/已退出
     * 状态下（例如旧标签页、退出后 SPA 跳回登录页的过渡期）也会排一个 900ms
     * 的定时器；再加上 access token 缓存 10 分钟，就会出现"还没登录就弹改码
     * 弹窗、甚至还能改成功"。现在强制刷一次票 + 每个弹窗落地前再核一次路由。 */
    umfTok(true).then(function () {
      if (isLoginPage()) return null;
      return umfApi('/api/umf/me/meta').then(function (meta) {
        if (isLoginPage()) return;
        ums.meta = meta || {};
        if (meta && meta.uid && meta.ask_pwd) umfAskPwd(umfAskMessages);
        else if (meta && meta.uid) umfAskMessages();
      });
    }).catch(function () { /* 未登录 / 已退出：什么都不弹 */ });
  }

  /* ================================================================
   * 13.3 首次登录：修改登录码提醒（只主动弹一次）
   * ================================================================ */
  function umfAskPwd(after) {
    if (isLoginPage()) return;
    if (!ums.meta || !ums.meta.uid) return;
    /* 弹出来就算"已提醒过"：立刻落一次记录，之后无论用户点更换还是暂不修改、
     * 甚至直接关页面，下次登录都不再主动弹（想改只能自己去设置里改）。 */
    umfApi('/api/umf/me/pwd-remind', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
    }).catch(function () {});
    var html =
      '<h3>更换登录码</h3>' +
      '<p>你现在用的还是初始邀请码（后台能看到，不安全）。换成只有你自己知道的登录码，换完后原邀请码立即作废。</p>' +
      '<input class="um-input" id="umf-pwd-new" placeholder="新登录码：6–24 位字母或数字" autocomplete="off" ' +
      '  autocapitalize="characters" spellcheck="false" maxlength="24">' +
      '<div class="umf-err" id="umf-pwd-err"></div>' +
      '<div class="umf-actions">' +
        '<button type="button" class="um-btn" id="umf-pwd-later">暂不修改</button>' +
        '<button type="button" class="um-btn pri" id="umf-pwd-ok">更换</button>' +
      '</div>';
    var m = umfModal('umf-pwd-modal', html, { sticky: true });
    var inp = m.querySelector('#umf-pwd-new');
    var err = m.querySelector('#umf-pwd-err');
    try { inp.focus(); } catch (e) { /* ignore */ }
    function done() {
      ums.meta = ums.meta || {};
      ums.meta.ask_pwd = false;
      umfCloseModal('umf-pwd-modal');
      if (after) { try { after(); } catch (e) { /* ignore */ } }
    }
    m.querySelector('#umf-pwd-later').onclick = function () {
      umfToast('好的，需要改的话可在 设置 → 账户 里修改登录码');
      done();
    };
    function submit() {
      if (isLoginPage() || !ums.meta || !ums.meta.uid) { err.textContent = '请先登录'; return; }
      var v = (inp.value || '').trim();
      if (v.length < 6) { err.textContent = '新登录码至少 6 位'; inp.focus(); return; }
      var btn = m.querySelector('#umf-pwd-ok');
      btn.disabled = true;
      err.textContent = '';
      umfApi('/api/umf/me/password', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code: v })
      }).then(function (d) {
        umfCloseModal('umf-pwd-modal');
        umfOkPwd(d && d.code, d && d.old, after);
      }).catch(function (e) {
        btn.disabled = false;
        err.textContent = (e && e.message) || '修改失败';
      });
    }
    m.querySelector('#umf-pwd-ok').onclick = submit;
    inp.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); submit(); }
    });
  }

  function umfOkPwd(code, oldCode, after) {
    var html =
      '<h3>登录码已更换</h3>' +
      '<p>以后请用新的登录码登录。旧的登录码（含对应的二维码卡片）已经作废。</p>' +
      '<div class="umf-msg">新登录码：<code>' + umfEsc(code || '') + '</code></div>' +
      '<p style="margin:10px 0 0">请自己记牢，不要发给别人。</p>' +
      '<div class="umf-actions"><button type="button" class="um-btn pri" id="umf-pwd-fin">知道了</button></div>';
    var m = umfModal('umf-pwdok-modal', html, { sticky: true });
    m.querySelector('#umf-pwd-fin').onclick = function () {
      umfCloseModal('umf-pwdok-modal');
      if (after) { try { after(); } catch (e) { /* ignore */ } }
    };
  }

  /* ================================================================
   * 13.4 后台留言：进站弹一次
   * ================================================================ */
  function umfAskMessages() {
    umfApi('/api/umf/messages/unread').then(function (d) {
      umfShowMsg((d && d.messages) || [], 0);
    }).catch(function () { /* ignore */ });
  }

  function umfShowMsg(list, i) {
    if (!list || i >= list.length) return;
    var m0 = list[i];
    var more = list.length - i - 1;
    var html =
      '<h3>站长留言</h3>' +
      '<div class="umf-msg">' + umfEsc(m0.body || '') + '</div>' +
      '<div class="umf-actions">' +
        (more ? '<span class="um-hint" style="margin:0 auto 0 0">还有 ' + more + ' 条</span>' : '') +
        '<button type="button" class="um-btn pri" id="umf-msg-ok">知道了</button>' +
      '</div>';
    var mod = umfModal('umf-msg-modal', html, { sticky: true });
    mod.querySelector('#umf-msg-ok').onclick = function () {
      umfApi('/api/umf/messages/' + encodeURIComponent(m0.id) + '/read', { method: 'POST' })
        .catch(function () {});
      umfCloseModal('umf-msg-modal');
      umfShowMsg(list, i + 1);
    };
  }

  /* ================================================================
   * 13.5 只读代登（后台「进入用户账户」）小条
   * ================================================================ */
  function umfRoCheck() {
    if (document.getElementById('umf-ro-pill')) return;
    if (document.cookie.indexOf('umf_ro=') < 0) return;
    var el = document.createElement('div');
    el.id = 'umf-ro-pill';
    el.innerHTML =
      '<span>只读模式</span>' +
      '<button type="button" class="um-btn" id="umf-ro-exit" title="退出只读模式，返回后台">退出</button>';
    document.body.appendChild(el);
    el.querySelector('#umf-ro-exit').onclick = function () {
      this.disabled = true;
      fetch('/api/ops/public/ro-exit', { method: 'POST', credentials: 'same-origin' })
        .then(function () { location.href = '/console'; })
        .catch(function () { location.reload(); });
    };
  }

  function umfIsRo() {
    return document.cookie.indexOf('umf_ro=') >= 0;
  }

  /* ================================================================
   * 13.6 设置 → 账户：修改昵称 / 修改登录码
   * ----------------------------------------------------------------
   * 直接做成一个「原生样式」的 section 插进账户内容列，紧跟在
   * 「个人资料头像 / 修改头像」那一行所在的 section 后面 —— 它就在
   * 那一行正下方，随弹窗一起滚动，宽屏/手机断点全交给原站布局。
   *
   * 以前用「[role=tab] 账户是否选中」判断账户页：手机端（<768px）
   * 点进某个 tab 后原站会把左侧 tab 列整列卸载，DOM 里根本没有
   * [role="tab"]，旧逻辑就判定「不在账户页」→ 板块直接消失。
   * 现在改成按文本锚点找「个人资料头像 / Profile picture」那一行：
   * 找得到就说明当前是账户页，顺便拿它当插入位置。
   * React 重渲染把节点冲掉也没关系，300ms 轮询会重新插回去。
   * ================================================================ */
  function umfAcctLabelOk(t) {
    /* 中文 / 英文 / 大小写都认；有的移动端会把标签拼成「个人资料 头像」之类带空格的形态 */
    var s = String(t || '').replace(/\s+/g, '');
    return s === '个人资料头像' || s === '头像' || s === 'Profilepicture' || s === 'ProfilePicture';
  }

  function umfAcctAnchor(root) {
    /* 不限定标签名：原站现在用 <span>，哪天改成 <div>/<p> 也不会失配 */
    var all = root.querySelectorAll('*');
    for (var i = 0; i < all.length; i++) {
      var el = all[i];
      if (el.children.length) continue;
      if (el.id === 'umf-acct-more') continue;
      if (!umfAcctLabelOk(textOf(el))) continue;
      var row = el.parentElement;
      for (var k = 0; k < 4 && row && row !== root; k++) {
        var cls = (row.className || '') + '';
        if (cls.indexOf('justify-between') > -1) break;
        row = row.parentElement;
      }
      if (!row || row === root) continue;
      var sec = row.closest ? row.closest('section') : null;
      if (sec && root.contains(sec) && sec.parentNode) return { sec: sec };
      /* 没有 section 包裹的版本：把这一行所在的圆角盒子当作锚点 */
      var box = row.parentElement;
      if (box && box !== root && box.parentNode) return { box: box };
      return { row: row };
    }
    return null;
  }

  /* 当前是否停在设置弹窗的「账户」页：
   *   PC：左侧 tab 里有「账户」且 aria-selected=true
   *   手机（<768px）：点进 tab 后左侧 tab 列整列卸载，只能看头部标题
   *   （返回按钮旁边那个 span.text-lg 的文案就是「账户」） */
  function umfOnAccountPage(root) {
    var tabs = root.querySelectorAll('[role="tab"]');
    for (var i = 0; i < tabs.length; i++) {
      var tt = textOf(tabs[i]);
      if (tt !== '账户' && tt !== 'Account') continue;
      if (tabs[i].getAttribute('aria-selected') === 'true' ||
          tabs[i].getAttribute('data-state') === 'active') return true;
    }
    var heads = root.querySelectorAll('span,h2,h1');
    for (var j = 0; j < heads.length; j++) {
      if (heads[j].children.length) continue;
      var ht = textOf(heads[j]);
      if (ht === '账户' || ht === 'Account') return true;
    }
    return false;
  }

  function umfAcctCard() {
    var card = document.getElementById('umf-acct-more');
    if (card) return card;
    card = document.createElement('section');
    card.id = 'umf-acct-more';
    card.innerHTML =
      '<h3 class="umf-acct-h">账户安全</h3>' +
      '<div class="umf-acct-box">' +
        '<div class="umf-acct-row">' +
          '<span class="umf-acct-lb">昵称</span>' +
          '<button type="button" class="um-btn" data-umf-acct="nick">修改昵称</button>' +
        '</div>' +
        '<div class="umf-acct-row">' +
          '<span class="umf-acct-lb">登录码</span>' +
          '<button type="button" class="um-btn" data-umf-acct="code">修改登录码</button>' +
        '</div>' +
      '</div>';
    return card;
  }

  function umfAcctSync() {
    var old = document.getElementById('umf-acct-more');
    function drop() { if (old && old.parentNode) old.parentNode.removeChild(old); }
    if (isLoginPage()) { drop(); return; }
    try {
      var root = modalRoot();
      if (!root || isAboutPage(root)) { drop(); return; }
      var anchor = umfAcctAnchor(root);
      var host = null, before = null;
      if (anchor && anchor.sec) {
        host = anchor.sec.parentNode;
        before = anchor.sec.nextSibling;
      } else if (anchor && anchor.box) {
        host = anchor.box.parentNode;
        before = anchor.box.nextSibling;
      } else if (anchor && anchor.row) {
        host = anchor.row.parentNode;
        before = anchor.row.nextSibling;
      } else {
        /* 兜底：DOM 结构又变了（找不到头像行），但确认在「账户」页时，
         * 至少贴到内容列顶部 —— 有总比没有强 */
        var col = contentColumn(root);
        if (!col || !umfOnAccountPage(root)) { drop(); return; }
        host = col;
        before = col.firstChild;
      }
      var card = umfAcctCard();
      if (card.parentNode !== host || card.nextSibling !== before) {
        host.insertBefore(card, before);
      }
    } catch (e) {
      drop();
    }
  }

  function umfNeedMeta() {
    if (ums.meta && ums.meta.uid) return Promise.resolve(ums.meta);
    return umfApi('/api/umf/me/meta').then(function (d) { ums.meta = d || {}; return ums.meta; });
  }

  function umfEditNick() {
    umfNeedMeta().then(function (meta) {
      var html =
        '<h3>修改昵称</h3>' +
        '<p>当前昵称：<b>' + umfEsc(meta.name || '（未设置）') + '</b>' +
          (meta.orig_name ? '　原始昵称：' + umfEsc(meta.orig_name) : '') + '</p>' +
        '<input class="um-input" id="umf-nick-input" placeholder="新昵称：3–24 个字符" maxlength="24" ' +
          '  value="' + umfEsc(meta.name || '') + '">' +
        '<div class="umf-err" id="umf-nick-err"></div>' +
        '<div class="umf-actions">' +
          '<button type="button" class="um-btn" id="umf-nick-cancel">取消</button>' +
          '<button type="button" class="um-btn pri" id="umf-nick-ok">保存</button>' +
        '</div>';
      var m = umfModal('umf-nick-modal', html);
      var inp = m.querySelector('#umf-nick-input');
      var err = m.querySelector('#umf-nick-err');
      m.querySelector('#umf-nick-cancel').onclick = function () { umfCloseModal('umf-nick-modal'); };
      try { inp.focus(); } catch (e) { /* ignore */ }
      m.querySelector('#umf-nick-ok').onclick = function () {
        var btn = this;
        var v = (inp.value || '').trim();
        if (v.length < 3) { err.textContent = '昵称至少 3 个字符'; return; }
        btn.disabled = true;
        err.textContent = '';
        umfApi('/api/umf/me/nickname', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: v })
        }).then(function (d) {
          if (ums.meta) ums.meta.name = (d && d.name) || v;
          umfCloseModal('umf-nick-modal');
          umfToast('昵称已修改');
          setTimeout(function () { try { location.reload(); } catch (e) {} }, 500);
        }).catch(function (e) {
          btn.disabled = false;
          err.textContent = (e && e.message) || '保存失败';
        });
      };
    }).catch(function (e) { umfToast((e && e.message) || '读取账户信息失败'); });
  }

  function umfEditCode() {
    umfNeedMeta().then(function (meta) {
      var html =
        '<h3>修改登录码</h3>' +
        '<p>登录码就是登录时输入的「邀请码」。修改后，原来的登录码和它的二维码卡片立即作废，只能用新登录码登录。</p>' +
        (meta.code ? '<p>当前登录码：<code>' + umfEsc(meta.code) + '</code></p>' : '') +
        '<input class="um-input" id="umf-code-input" placeholder="新登录码：6–24 位字母或数字" maxlength="24" ' +
          '  autocomplete="off" autocapitalize="characters" spellcheck="false">' +
        '<div class="umf-err" id="umf-code-err"></div>' +
        '<div class="umf-actions">' +
          '<button type="button" class="um-btn" id="umf-code-cancel">取消</button>' +
          '<button type="button" class="um-btn pri" id="umf-code-ok">修改</button>' +
        '</div>';
      var m = umfModal('umf-code-modal', html);
      var inp = m.querySelector('#umf-code-input');
      var err = m.querySelector('#umf-code-err');
      m.querySelector('#umf-code-cancel').onclick = function () { umfCloseModal('umf-code-modal'); };
      try { inp.focus(); } catch (e) { /* ignore */ }
      m.querySelector('#umf-code-ok').onclick = function () {
        var btn = this;
        var v = (inp.value || '').trim().toUpperCase();
        if (v.length < 6) { err.textContent = '新登录码至少 6 位'; return; }
        btn.disabled = true;
        err.textContent = '';
        umfApi('/api/umf/me/password', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code: v })
        }).then(function (d) {
          umfCloseModal('umf-code-modal');
          var html2 =
            '<h3>登录码已更换</h3>' +
            '<p>以后请用新的登录码登录。旧的登录码（含对应的二维码卡片）已经作废。</p>' +
            '<div class="umf-msg">新登录码：<code>' + umfEsc((d && d.code) || v) + '</code></div>' +
            '<div class="umf-actions"><button type="button" class="um-btn pri" id="umf-code-fin">知道了</button></div>';
          var m2 = umfModal('umf-codeok-modal', html2, { sticky: true });
          m2.querySelector('#umf-code-fin').onclick = function () { umfCloseModal('umf-codeok-modal'); };
        }).catch(function (e) {
          btn.disabled = false;
          err.textContent = (e && e.message) || '修改失败';
        });
      };
    }).catch(function (e) { umfToast((e && e.message) || '读取账户信息失败'); });
  }

  /* ================================================================
   * 13.7 数据统计面板
   * ================================================================ */
  function umfCssVar(name) {
    try {
      var v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
      if (!v) v = getComputedStyle(document.body).getPropertyValue(name).trim();
      return v || '';
    } catch (e) { return ''; }
  }

  function umfColor(name, fb) {
    var v = umfCssVar(name);
    if (!v) return fb;
    var parts = v.split(/[\s,]+/).filter(Boolean);
    if (parts.length === 3) return 'rgb(' + parts.join(',') + ')';
    return v;
  }

  function umfRgba(color, a) {
    var m = /rgba?\(([^)]+)\)/.exec(color);
    if (!m) return color;
    var p = m[1].split(',').map(function (x) { return parseFloat(x); });
    if (p.length < 3) return color;
    return 'rgba(' + p[0] + ',' + p[1] + ',' + p[2] + ',' + a + ')';
  }

  function umfFmtTok(n) {
    n = Number(n || 0);
    if (n >= 1e9) return (n / 1e9).toFixed(2) + 'B';
    if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M';
    if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
    return String(n);
  }

  function umfNeedEcharts() {
    if (window.echarts) return Promise.resolve(window.echarts);
    if (ums.echartsP) return ums.echartsP;
    ums.echartsP = new Promise(function (resolve, reject) {
      var sc = document.createElement('script');
      sc.src = '/umf-ui/vendor/echarts.min.js';
      sc.async = true;
      sc.onload = function () { resolve(window.echarts); };
      sc.onerror = function () { ums.echartsP = null; reject(new Error('图表库加载失败')); };
      document.head.appendChild(sc);
    });
    return ums.echartsP;
  }

  function umsDisposeCharts() {
    for (var i = 0; i < ums.charts.length; i++) {
      try { ums.charts[i].dispose(); } catch (e) { /* ignore */ }
    }
    ums.charts = [];
  }

  function umsSyncRect() {
    if (!ums.statsBox) return;
    var left = 0;
    if (!isMobileMem()) {
      var aside = document.querySelector('aside');
      if (aside) {
        var r = aside.getBoundingClientRect();
        if (r.width > 0 && r.width < window.innerWidth * 0.8) left = Math.max(0, r.right);
      }
    }
    if (ums.lastLeft !== left) {
      ums.lastLeft = left;
      ums.statsBox.style.left = left + 'px';
    }
  }

  function umfStatNavEnsure() {
    if (isLoginPage()) return;
    var mine = document.querySelector('[data-umf-statsbtn]');
    var anchor = document.querySelector('[data-umf-mem][data-umf-mem-mobile]') ||
      document.querySelector('[data-umf-mem]');
    if (!anchor || !anchor.parentNode) {
      if (mine && mine.parentNode) mine.parentNode.removeChild(mine);
      return;
    }
    if (!mine || mine.parentNode !== anchor.parentNode) {
      if (mine && mine.parentNode) mine.parentNode.removeChild(mine);
      mine = document.createElement('button');
      mine.type = 'button';
      mine.className = 'um-nav-mem';
      mine.setAttribute('data-umf-statsbtn', '1');
      mine.setAttribute('aria-label', '数据统计');
      mine.setAttribute('title', '数据统计');
      mine.innerHTML = UMF_STATS_SVG;
      anchor.parentNode.insertBefore(mine, anchor.nextSibling);
    } else if (anchor.nextSibling !== mine) {
      anchor.parentNode.insertBefore(mine, anchor.nextSibling);
    }
    if (ums.statsOpen) mine.setAttribute('data-umf-sel', '1');
    else mine.removeAttribute('data-umf-sel');
  }

  function umfToggleStats() {
    var box = document.getElementById('umf-stats');
    if (box) { hideStats(); return; }
    if (memOpen) { try { hideMemory(true); } catch (e) { /* ignore */ } }
    showStats();
  }

  function showStats() {
    if (ums.statsOpen) return;
    memStyle();                     /* 复用 .um-head/.um-card/.um-btn 这些公共样式 */
    umfMainStyle();
    ums.statsOpen = true;
    var stale = document.querySelectorAll('#umf-stats');
    for (var i = 0; i < stale.length; i++) {
      if (stale[i].parentNode) stale[i].parentNode.removeChild(stale[i]);
    }
    var box = document.createElement('div');
    box.id = 'umf-stats';
    box.innerHTML =
      '<div class="um-head">' +
        '<div class="um-title">数据统计</div>' +
        '<div class="um-sub">我的 token 用量 · 使用时间热力图 · 等比价格 · 模型分布 · 对话数</div>' +
        '<div class="um-tabs"><div class="ums-seg" id="ums-src" role="tablist">' +
          '<button type="button" class="um-btn on" data-ums-src="all">全部聊天记录</button>' +
          '<button type="button" class="um-btn" data-ums-src="site">在本网站消费的聊天</button>' +
          '<button type="button" class="um-btn" data-ums-src="import">历史聊天记录</button>' +
        '</div></div>' +
        '<button class="um-btn um-x" data-act="stats-close" title="返回对话（Esc）">关闭</button>' +
      '</div>' +
      '<div class="um-body"><div class="um-wrap" id="ums-content">' +
        '<div class="um-card"><div class="ums-empty">加载中…</div></div>' +
      '</div></div>';
    document.body.appendChild(box);
    ums.statsBox = box;
    ums.lastLeft = -1;
    umsSyncRect();
    ums.statsBox.addEventListener('click', function (e) {
      if (!e.target.closest) return;
      var b = e.target.closest('[data-act="stats-close"]');
      if (b) { hideStats(); return; }
      var s = e.target.closest('[data-ums-src]');
      if (s) {
        var v = s.getAttribute('data-ums-src') || 'all';
        if (v === ums.statsSrc) return;
        ums.statsSrc = v;
        umsMarkSrc();
        umsLoadStats();
      }
    });
    umsMarkSrc();
    umsLoadStats();
    umfVendorTag();
  }

  function umsMarkSrc() {
    var btns = document.querySelectorAll('#ums-src [data-ums-src]');
    for (var i = 0; i < btns.length; i++) {
      btns[i].classList.toggle('on', btns[i].getAttribute('data-ums-src') === (ums.statsSrc || 'all'));
    }
  }

  function hideStats() {
    if (!ums.statsOpen) return;
    ums.statsOpen = false;
    umsDisposeCharts();
    var left = document.querySelectorAll('#umf-stats');
    for (var i = 0; i < left.length; i++) {
      if (left[i].parentNode) left[i].parentNode.removeChild(left[i]);
    }
    ums.statsBox = null;
    var b = document.querySelector('[data-umf-statsbtn]');
    if (b) b.removeAttribute('data-umf-sel');
  }

  function umsLoadStats() {
    var content = document.getElementById('ums-content');
    if (!content) return;
    content.innerHTML = '<div class="um-card"><div class="ums-empty">加载中…</div></div>';
    umfApi('/api/umf/stats?source=' + encodeURIComponent(ums.statsSrc || 'all')).then(function (d) {
      if (!d || d.ok === false) {
        content.innerHTML = '<div class="um-card"><div class="ums-empty">' +
          umfEsc((d && (d.hint || d.detail)) || '统计暂不可用') + '</div></div>';
        return;
      }
      ums.statsData = d;
      umsRenderStats(d);
      umfStatsCharts(d);
    }).catch(function (e) {
      content.innerHTML = '<div class="um-card"><div class="ums-empty">' +
        umfEsc((e && e.message) || '加载失败') + '</div></div>';
    });
  }

  function umsRenderStats(d) {
    var content = document.getElementById('ums-content');
    if (!content) return;
    var sumCost = 0, sumTok = 0, sumMsg = 0;
    var rows = (d.models || []).map(function (m) {
      sumCost += Number(m.cost || 0);
      sumTok += Number(m.tokens || 0);
      sumMsg += Number(m.messages || 0);
      return '<tr>' +
        '<td>' + (m.icon ? '<img src="/umf-ui/icons/' + umfEsc(m.icon) + '.svg?v=4" alt="" onerror="this.style.display=\'none\'">' : '') +
          umfEsc(m.label || m.model) + ' <span class="muted">' + umfEsc(m.model) + '</span></td>' +
        '<td>' + (m.messages || 0) + '</td>' +
        '<td>' + umfFmtTok(m.tokens) + '</td>' +
        '<td>¥' + (m.price_in || 0) + ' / ¥' + (m.price_out || 0) + '</td>' +
        '<td>¥' + Number(m.cost || 0).toFixed(2) + '</td>' +
      '</tr>';
    }).join('');
    /* 合计行：总支出 = 各模型折算之和（与上面的「等比价格」同口径） */
    var footRow = rows ? ('<tfoot><tr class="ums-sum">' +
        '<td>总支出</td>' +
        '<td>' + sumMsg + '</td>' +
        '<td>' + umfFmtTok(sumTok) + '</td>' +
        '<td class="muted">共 ' + (d.models || []).length + ' 个模型</td>' +
        '<td>¥' + sumCost.toFixed(2) + '</td>' +
      '</tr></tfoot>') : '';

    var srcTxt = (d.source === 'import') ? '当前：历史聊天记录（导入；没有逐轮用量，按每轮上下文估算输入 + 回复估算输出）'
      : (d.source === 'site') ? '当前：在本网站消费的聊天（站内每一轮的真实输入 / 输出 token）'
      : '当前：全部聊天记录（站内按逐轮真实用量，历史导入按每轮估算）';
    content.innerHTML =
      '<div class="um-card">' +
        '<div class="um-hint" style="margin:0 0 12px">' + umfEsc(srcTxt) +
        '；<b>等比价格</b> = 按各模型实际 token 用量折算成钱（不是套餐价）。</div>' +
        '<div class="ums-grid">' +
          '<div class="ums-kv"><b>' + (d.conversations || 0) + '</b><span>对话数</span></div>' +
          '<div class="ums-kv"><b>' + ((d.assistant_messages || 0) + (d.user_messages || 0)) + '</b><span>消息数</span></div>' +
          '<div class="ums-kv"><b>' + umfFmtTok(d.tokens) + '</b><span>Token 用量</span></div>' +
          '<div class="ums-kv"><b>¥' + Number(d.cost || 0).toFixed(2) + '</b><span>等比价格</span></div>' +
        '</div>' +
      '</div>' +
      '<div class="um-card">' +
        '<h3>每日 usage 热力图</h3>' +
        '<div class="um-hint">按自然日统计（北京时间），颜色越深用得越多。</div>' +
        '<div id="ums-cal" class="ums-chart"></div>' +
      '</div>' +
      '<div class="um-card">' +
        '<h3>使用时间热力图</h3>' +
        '<div class="um-hint">一周里哪天的哪个时段最常用（横轴 0–23 时）。</div>' +
        '<div id="ums-hour" class="ums-chart"></div>' +
      '</div>' +
      '<div class="um-card">' +
        '<h3>Token 用量的模型分布</h3>' +
        '<div class="um-hint">按各模型 token 占比。</div>' +
        '<div id="ums-pie" class="ums-chart"></div>' +
      '</div>' +
      '<div class="um-card">' +
        '<h3>模型用量与单价</h3>' +
        '<div class="um-hint">单价单位：元 / 百万 token（输入 / 输出）。</div>' +
        (rows ? '<div style="overflow-x:auto"><table class="ums-tbl"><thead><tr><th>模型</th><th>消息</th><th>Tokens</th>' +
          '<th>输入 / 输出</th><th>折算</th></tr></thead><tbody>' + rows + '</tbody>' + footRow + '</table></div>'
          : '<div class="ums-empty">还没有用量记录</div>') +
      '</div>';
  }

  function umfStatsCharts(d) {
    umfNeedEcharts().then(function () {
      if (!ums.statsOpen || ums.statsData !== d) return;
      umsDrawCharts(d);
    }).catch(function () { /* 图表库加载失败：数据卡片和表格仍然可用 */ });
  }

  function umsDrawCharts(d) {
    umsDisposeCharts();
    if (!window.echarts) return;
    var fg = umfColor('--text-primary', '#ececec');
    var muted = umfColor('--text-tertiary', '#999696');
    var border = umfColor('--border-light', '#2f2f2f');
    var card = umfColor('--surface-secondary', '#212121');
    var brand = '#2f9e74';
    var palette = ['#2f9e74', '#3b82f6', '#f59e0b', '#ef4444', '#8b5cf6', '#10b981',
      '#ec4899', '#14b8a6', '#eab308', '#6366f1', '#f97316', '#84cc16'];

    function mk(id, opt) {
      var el = document.getElementById(id);
      if (!el) return null;
      var c = window.echarts.init(el);
      c.setOption(opt);
      ums.charts.push(c);
      return c;
    }

    /* ① 日历热力图（近一年） */
    var days = d.by_day || [];
    var maxV = 1;
    var calData = [];
    for (var i = 0; i < days.length; i++) {
      var x = days[i];
      if ((x.messages || 0) > maxV) maxV = x.messages || 0;
      calData.push([x.date, x.messages || 0, x.tokens || 0]);
    }
    var now = new Date();
    var start = new Date(now.getTime() - 364 * 86400000);
    function iso(y) {
      var p = function (n) { return String(n).padStart(2, '0'); };
      return y.getFullYear() + '-' + p(y.getMonth() + 1) + '-' + p(y.getDate());
    }
    mk('ums-cal', {
      tooltip: {
        formatter: function (p) {
          return p.value[0] + '<br>' + p.value[1] + ' 条消息 · ' + umfFmtTok(p.value[2]) + ' tokens';
        }
      },
      visualMap: {
        min: 0, max: maxV, orient: 'horizontal', left: 'center', bottom: 0, calculable: false,
        inRange: { color: [umfRgba('rgb(47,158,116)', 0.12), brand] },
        textStyle: { color: muted, fontSize: 11 }
      },
      calendar: {
        range: [iso(start), iso(now)], cellSize: ['auto', 13], left: 34, right: 18, top: 30, bottom: 46,
        splitLine: { show: false },
        itemStyle: { color: 'transparent', borderColor: border, borderWidth: 1 },
        dayLabel: { color: muted, fontSize: 10, firstDay: 1, nameMap: ['日', '一', '二', '三', '四', '五', '六'] },
        monthLabel: { color: muted, fontSize: 10 },
        yearLabel: { show: false }
      },
      series: [{ type: 'heatmap', coordinateSystem: 'calendar', data: calData }]
    });

    /* ② 7×24 热力图 */
    var mat = (d.by_hour && d.by_hour.messages) || [];
    var hData = [];
    var hMax = 1;
    for (var r = 0; r < 7; r++) {
      for (var h = 0; h < 24; h++) {
        var v = (mat[r] && mat[r][h]) || 0;
        hData.push([h, r, v]);
        if (v > hMax) hMax = v;
      }
    }
    mk('ums-hour', {
      tooltip: {
        formatter: function (p) {
          return ['周一', '周二', '周三', '周四', '周五', '周六', '周日'][p.value[1]] +
            ' ' + p.value[0] + ' 点<br>' + p.value[2] + ' 条消息';
        }
      },
      grid: { left: 44, right: 16, top: 12, bottom: 48 },
      xAxis: {
        type: 'category',
        data: Array.apply(null, Array(24)).map(function (_, k) { return k; }),
        splitArea: { show: true },
        axisLabel: { color: muted, fontSize: 10 },
        axisLine: { lineStyle: { color: border } }
      },
      yAxis: {
        type: 'category', data: ['周一', '周二', '周三', '周四', '周五', '周六', '周日'],
        splitArea: { show: true },
        axisLabel: { color: muted, fontSize: 11 },
        axisLine: { lineStyle: { color: border } }
      },
      visualMap: {
        min: 0, max: hMax, orient: 'horizontal', left: 'center', bottom: 0, calculable: false,
        inRange: { color: [umfRgba('rgb(47,158,116)', 0.1), brand] },
        textStyle: { color: muted, fontSize: 11 }
      },
      series: [{ type: 'heatmap', data: hData }]
    });

    /* ③ 模型分布饼图 */
    var models = (d.models || []).filter(function (m) { return (m.tokens || 0) > 0; });
    mk('ums-pie', {
      tooltip: {
        formatter: function (p) {
          return p.name + '<br>' + umfFmtTok(p.value) + ' tokens（' + p.percent + '%）';
        }
      },
      legend: { bottom: 0, textStyle: { color: muted, fontSize: 11 }, type: 'scroll' },
      color: palette,
      series: [{
        type: 'pie', radius: ['42%', '66%'], center: ['50%', '44%'],
        itemStyle: { borderColor: card, borderWidth: 2 },
        label: { color: fg, fontSize: 11, formatter: '{b}\n{d}%' },
        data: models.map(function (m) { return { name: m.label || m.model, value: m.tokens }; })
      }]
    });
  }

  function umfThemeSig() {
    try {
      return (document.documentElement.className || '') + '|' + (document.documentElement.getAttribute('data-theme') || '') +
        '|' + (document.body.className || '');
    } catch (e) { return ''; }
  }

  /* ================================================================
   * 13.8 启动
   * ================================================================ */
  function umfMainInit() {
    umfMainStyle();
    try { memStyle(); } catch (e) { /* ignore */ }
    if (isLoginPage()) return;

    umfRoCheck();

    /* 侧栏统计按钮 + 厂商头像：1.2 秒对一次账（React 重绘会把插入的按钮冲掉） */
    umfStatNavEnsure();
    umfVendorTag();
    setInterval(function () {
      try { umfStatNavEnsure(); } catch (e) { /* ignore */ }
      try { umfVendorRefresh(); } catch (e) { /* ignore */ }
    }, 40000);
    setInterval(function () {
      try { umfStatNavEnsure(); } catch (e) { /* ignore */ }
      try { umfVendorTag(); } catch (e) { /* ignore */ }
      if (ums.statsOpen) {
        try { umsSyncRect(); } catch (e) { /* ignore */ }
        var sig = umfThemeSig();
        if (sig && sig !== ums.chartThemeSig) {
          ums.chartThemeSig = sig;
          if (ums.statsData) { try { umsDrawCharts(ums.statsData); } catch (e) { /* ignore */ } }
        }
      }
    }, 1200);
    umfVendorRefresh();
    ums.chartThemeSig = umfThemeSig();

    /* 点统计按钮（捕获阶段，阻止冒泡到 React） */
    document.addEventListener('pointerdown', function (e) {
      if (!e.target.closest) return;
      var b = e.target.closest('[data-umf-statsbtn]');
      if (!b) return;
      if (e.button > 0) return;
      e.preventDefault();
      e.stopPropagation();
      if (e.stopImmediatePropagation) e.stopImmediatePropagation();
      umfToggleStats();
    }, true);

    /* 点统计面板以外的任何地方（尤其是侧栏导航图标/其它板块）→ 关掉统计面板 */
    document.addEventListener('pointerdown', function (e) {
      if (!ums.statsOpen) return;
      var t = e.target;
      if (t && t.closest && (t.closest('#umf-stats') || t.closest('[data-umf-statsbtn]'))) return;
      hideStats();
    }, true);
    document.addEventListener('click', function (e) {
      if (!e.target.closest) return;
      var b = e.target.closest('[data-umf-statsbtn]');
      if (!b) return;
      e.preventDefault();
      e.stopPropagation();
      if (e.stopImmediatePropagation) e.stopImmediatePropagation();
    }, true);

    /* 账户设置小卡里的两个按钮 */
    document.addEventListener('click', function (e) {
      if (!e.target.closest) return;
      var b = e.target.closest('#umf-acct-more [data-umf-acct]');
      if (!b) return;
      e.preventDefault();
      e.stopPropagation();
      var act = b.getAttribute('data-umf-acct');
      if (act === 'nick') umfEditNick();
      else if (act === 'code') umfEditCode();
    }, true);

    /* 账户页小卡对账（设置弹窗打开/切换 tab 时显示）。
     * 300ms 轮询兜底 + MutationObserver 即时补：React 重绘把节点冲掉时
     * 不用等下一次轮询（手机上切 tab 的重绘比 PC 频繁）。 */
    setInterval(function () { try { umfAcctSync(); } catch (e) { /* ignore */ } }, 300);
    try {
      var acctPending = false;
      var acctMo = new MutationObserver(function () {
        if (acctPending) return;
        /* 聊天页/别的页面天天在变，别白跑：只有「设置弹窗开着」或「我们的卡还挂着」才处理 */
        if (!document.getElementById('umf-acct-more') &&
            !document.querySelector('[aria-label="关闭设置"], [aria-label="Close settings"]')) return;
        acctPending = true;
        setTimeout(function () {
          acctPending = false;
          try { umfAcctSync(); } catch (e) { /* ignore */ }
        }, 60);
      });
      acctMo.observe(document.body, { childList: true, subtree: true });
    } catch (e) { /* 老浏览器没有 MutationObserver：轮询照旧 */ }

    /* Esc 关统计面板 / 非强制的弹窗 */
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape' && e.keyCode !== 27) return;
      var m = document.querySelector('.umf-mask');
      if (m) {
        if (m.id === 'umf-ttl-modal' || m.id === 'umf-pwd-modal' || m.id === 'umf-msg-modal') return;
        umfCloseModal(m.id);
        return;
      }
      if (ums.statsOpen) {
        e.stopPropagation();
        hideStats();
      }
    }, true);

    /* 登录后：先选登录态时长，再处理改码提醒 / 留言 */
    var askTtl = false;
    try {
      if (sessionStorage.getItem('umf_ttl_ask') === '1') {
        sessionStorage.removeItem('umf_ttl_ask');
        askTtl = true;
      }
    } catch (e) { /* 隐私模式 */ }

    if (umfIsRo()) {
      /* 只读代登：不弹目标用户的提醒/留言（也不能替他标记已读） */
      return;
    }
    if (askTtl) setTimeout(umfAskTtl, 600);
    else setTimeout(umfAfterTtl, 900);
  }

  setTimeout(function () {
    try { umfMainInit(); } catch (e) { report('umfMainInit', e); }
  }, 0);
