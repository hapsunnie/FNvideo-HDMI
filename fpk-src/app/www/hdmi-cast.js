/* 飞牛影视 · HDMI 投屏补丁 v9（随 FNvideo-HDMI 2.0.0 发布）
 *
 * 运行在「原生影视」页面里，页面本体保持原生、不复制任何前端资产。
 * 取流优先级：
 *   1) <video>.currentSrc —— 原生播放器自己算好签名/token 的地址，最可靠；
 *   2) hook 到 /v/api/v1/stream 响应里扫出来的流地址（MSE 走 blob: 时用）；
 *   3) 回退 guid + item 路径（老路径，仅作兜底）。
 * 投屏期间网页播放会被拦回暂停，避免双路同时出声。
 * 官方文件零改动，删掉注入的那一行即完全恢复原状。 */
(function () {
  'use strict';
  window.__FNTV_HDMI_V = '11';

  var API = window.FNTV_HDMI_BASE ||
            (location.protocol + '//' + location.hostname + ':8787');
  var BTN_ID = 'fntv-cast-btn';
  var VOL_ID = 'fntv-vol';
  var STYLE_ID = 'fntv-cast-style';
  var LABEL_IDLE = '投屏到\u2712\uFE0EHDMI';
  var LABEL_BUSY = '正在连接…';
  var LABEL_CASTING = '停止投屏';
  var casting = false;
  var castGuid = '';
  var warnAt = 0;
  var syncTimer = null;      // 每 1s 把网页进度同步给 HDMI（C 方案）
  var lastT = -1;            // 上次对齐时网页的 currentTime
  var lastWall = 0;          // 上次对齐时的墙上时间，用于外推
  var seekAt = 0;            // 这个时间点之前不再发 /seek（管线重建窗口）
  var pauseTimer = 0;        // 防抖：暂停满 3s 才同步给 HDMI
  var hdPaused = false;      // HDMI 端当前是否因网页暂停而暂停
  var readyAt = 0;           // 起播后 5s 内不响应 pause/play 抖动
  var latEst = 3.0;          // 管线从请求到出画面的耗时（服务端给的实测值）
  var selfAlign = false;     // 本端正在把网页拉到电视位置，别把这个 seek 当用户拖动
  var alignN = 0;            // 对齐次数（抖动看门狗用）
  var alignWin = 0;          // 当前统计窗口起点
  var alignHold = 0;         // 到这个时间点之前不再自动对齐
  var prepping = false;      // 正在起播：网页故意暂停，别把这个 pause 发给电视
  var webMuted = null;       // 记住网页播放器原来的静音状态
  var captured = '';          /* hook 到的流地址 */
  var capturedFile = '';      /* hook 到的本地文件路径 */

  /* ---------------- 流地址嗅探 ---------------- */
  function collectStrings(o, out, depth) {
    if (!o || depth > 6 || out.length > 400) return out;
    if (typeof o === 'string') { out.push(o); return out; }
    if (typeof o === 'number' || typeof o === 'boolean') return out;
    if (Array.isArray(o)) {
      for (var i = 0; i < o.length; i++) collectStrings(o[i], out, depth + 1);
      return out;
    }
    if (typeof o === 'object') {
      for (var k in o) {
        if (Object.prototype.hasOwnProperty.call(o, k)) {
          collectStrings(o[k], out, depth + 1);
        }
      }
    }
    return out;
  }

  /* 本地媒体文件路径（ffmpeg 可直接读，比走 HTTP 更好） */
  var MEDIA_EXT = /\.(mp4|mkv|ts|m2ts|avi|mov|flv|m4v|wmv|rmvb|webm|mpg|mpeg|iso)$/i;
  function isLocalMediaPath(u) {
    if (typeof u !== 'string' || u.length > 900) return false;
    if (!/^\/(vol|mnt|media|home|srv)\//.test(u)) return false;
    return MEDIA_EXT.test(u.replace(/["']+$/, '').split('?')[0]);
  }

  function scoreUrl(u) {
    if (typeof u !== 'string' || u.length < 6 || u.length > 1200) return -1;
    if (/^blob:/i.test(u)) return -1;
    if (isLocalMediaPath(u)) return -1;          /* 本地路径不是 URL，v7 就栽在这里 */
    var s = 0;
    if (/^https?:\/\//i.test(u)) s += 20;
    else if (/^\/v\//.test(u)) s += 10;          /* 只认 /v/ 开头的接口相对地址 */
    else return -1;
    if (/\.(m3u8|mp4|mkv|ts|m4s|flv)(\?|$)/i.test(u)) s += 30;
    if (/\/api\/v1\/stream/i.test(u)) s += 25;
    if (/token=/i.test(u)) s += 8;
    if (/\.(js|css|json|png|jpg|jpeg|webp)(\?|$)/i.test(u)) s -= 40;
    return s;
  }

  function bestUrl(json) {
    var all = collectStrings(json, [], 0), best = '', bs = 9;
    for (var i = 0; i < all.length; i++) {
      var s = scoreUrl(all[i]);
      if (s > bs) { bs = s; best = all[i]; }
    }
    return best;
  }

  /* 同一份响应里往往还带着本地绝对路径，那是比 URL 更好的输入：
     daemon 直接让 ffmpeg 读文件，零拷贝、不占 HTTP */
  function bestFile(json) {
    var all = collectStrings(json, [], 0), best = '';
    for (var i = 0; i < all.length; i++) {
      if (isLocalMediaPath(all[i])) { best = all[i]; break; }
    }
    return best;
  }

  /* hook 原生 fetch：只旁观，不改参数、不改返回值 */
  (function hookFetch() {
    var orig = window.fetch;
    if (!orig) return;
    window.fetch = function (input) {
      var url = '';
      try {
        url = (typeof input === 'string') ? input : ((input && input.url) || '');
      } catch (e) {}
      var p = orig.apply(this, arguments);
      if (url && /\/api\/v1\/(stream|item)/i.test(url)) {
        try {
          p.then(function (r) {
            try {
              r.clone().json().then(function (j) {
                var u = bestUrl(j);
                if (u) captured = u;
                var f = bestFile(j);
                if (f) capturedFile = f;
              }).catch(function () {});
            } catch (e) {}
          }).catch(function () {});
        } catch (e) {}
      }
      return p;
    };
  })();

  function srcFromVideo(v) {
    if (!v) return '';
    var s = v.currentSrc || v.src || '';
    if (!s || /^blob:/i.test(s)) return '';
    if (/^https?:\/\//i.test(s)) return s;
    try { return new URL(s, location.href).href; } catch (e) { return ''; }
  }

  /* ---------------- 样式（与 v6 一致，已验收） ---------------- */
  function ensureStyle() {
    if (document.getElementById(STYLE_ID)) return;
    var s = document.createElement('style');
    s.id = STYLE_ID;
    s.textContent = '' +
      '#' + BTN_ID + '{' +
        'position:fixed;right:24px;bottom:120px;z-index:2147483647;' +
        'display:inline-flex;align-items:center;justify-content:center;' +
        'padding:11px 22px;border:0;border-radius:24px;' +
        'background:#378ADD;color:#fff;' +
        'font-family:"PingFang SC","Hiragino Sans GB","Heiti SC","Source Han Sans SC",' +
          '"Noto Sans CJK SC","Microsoft YaHei",system-ui,-apple-system,sans-serif;' +
        'font-size:15px;font-weight:700;line-height:1.2;letter-spacing:.4px;' +
        'cursor:pointer;white-space:nowrap;' +
        'text-shadow:0 1px 2px rgba(0,0,0,.38);' +
        'box-shadow:0 0 0 2px #fff,0 2px 6px rgba(0,0,0,.32),0 8px 22px rgba(0,0,0,.30);' +
        'transition:background .18s ease,box-shadow .18s ease,transform .12s ease;' +
      '}' +
      '#' + BTN_ID + ':hover{' +
        'box-shadow:0 0 0 2px #fff,0 4px 12px rgba(0,0,0,.40),0 12px 28px rgba(0,0,0,.34);' +
      '}' +
      '#' + BTN_ID + ':active{transform:scale(.97);}' +
      '#' + BTN_ID + '.is-casting{background:#E04A4D;}' +
      '#' + BTN_ID + '.is-busy{background:#8A8F98;}' +
      '@keyframes fntv-lock-shake{' +
        '0%,100%{transform:translateX(0)}' +
        '18%{transform:translateX(-5px)}36%{transform:translateX(5px)}' +
        '54%{transform:translateX(-4px)}72%{transform:translateX(4px)}' +
      '}' +
      '#' + BTN_ID + '.is-locked{' +
        'animation:fntv-lock-shake .42s ease;' +
        'box-shadow:0 0 0 2px #fff,0 0 0 6px rgba(224,74,77,.55),0 8px 22px rgba(0,0,0,.30);' +
      '}' +
      '#' + VOL_ID + '{' +
        'position:fixed;right:24px;bottom:176px;z-index:2147483647;' +
        'display:none;align-items:center;gap:9px;' +
        'padding:9px 14px;border-radius:24px;background:rgba(255,255,255,.97);' +
        'box-shadow:0 0 0 2px #fff,0 2px 6px rgba(0,0,0,.28),0 8px 22px rgba(0,0,0,.22);' +
        'font-family:' +
          '"PingFang SC","Hiragino Sans GB","Heiti SC","Source Han Sans SC",' +
          '"Noto Sans CJK SC","Microsoft YaHei",system-ui,-apple-system,sans-serif;' +
        'font-size:13px;font-weight:700;color:#2C3E50;white-space:nowrap;' +
      '}' +
      '#' + VOL_ID + '.on{display:inline-flex;}' +
      '#' + VOL_ID + ' em{font-style:normal;letter-spacing:.5px;}' +
      '#' + VOL_ID + ' input[type=range]{' +
        'width:112px;height:20px;margin:0;background:transparent;' +
        '-webkit-appearance:none;appearance:none;cursor:pointer;' +
      '}' +
      '#' + VOL_ID + ' input[type=range]::-webkit-slider-runnable-track{' +
        'height:6px;border-radius:3px;background:#D5DEE8;' +
      '}' +
      '#' + VOL_ID + ' input[type=range]::-webkit-slider-thumb{' +
        '-webkit-appearance:none;appearance:none;' +
        'width:16px;height:16px;margin-top:-5px;border-radius:50%;' +
        'background:#378ADD;box-shadow:0 1px 3px rgba(0,0,0,.3);' +
      '}' +
      '#' + VOL_ID + ' input[type=range]::-moz-range-track{' +
        'height:6px;border-radius:3px;background:#D5DEE8;' +
      '}' +
      '#' + VOL_ID + ' input[type=range]::-moz-range-thumb{' +
        'width:16px;height:16px;border:0;border-radius:50%;background:#378ADD;' +
      '}' +
      '#' + VOL_ID + ' span{min-width:38px;text-align:right;color:#378ADD;' +
        'font-variant-numeric:tabular-nums;}' +
      '@media (max-width:640px){' +
        '#' + BTN_ID + '{' +
          'right:14px;bottom:calc(112px + env(safe-area-inset-bottom));' +
          'padding:10px 18px;font-size:14px;border-radius:22px;' +
          '-webkit-tap-highlight-color:transparent;touch-action:manipulation;' +
        '}' +
        '#' + VOL_ID + '{' +
          'right:14px;bottom:calc(168px + env(safe-area-inset-bottom));' +
          'padding:7px 11px;gap:8px;font-size:12.5px;' +
          '-webkit-tap-highlight-color:transparent;touch-action:manipulation;' +
        '}' +
        '#' + VOL_ID + ' input[type=range]{width:min(96px,26vw);height:26px;}' +
        '#' + VOL_ID + ' input[type=range]::-webkit-slider-thumb{' +
          'width:20px;height:20px;margin-top:-7px;}' +
        '#' + VOL_ID + ' input[type=range]::-moz-range-thumb{width:20px;height:20px;}' +
        '#' + VOL_ID + ' span{min-width:34px;font-size:12.5px;}' +
      '}' +
      '@media (max-height:480px) and (orientation:landscape){' +
        '#' + BTN_ID + '{' +
          'top:calc(54px + env(safe-area-inset-top));bottom:auto;right:14px;' +
          'padding:8px 15px;font-size:13px;' +
        '}' +
        '#' + VOL_ID + '{' +
          'top:calc(10px + env(safe-area-inset-top));bottom:auto;right:14px;' +
          'padding:5px 10px;gap:7px;font-size:12px;' +
        '}' +
        '#' + VOL_ID + ' input[type=range]{width:min(88px,18vw);height:22px;}' +
      '}' +
      '@media (max-width:360px){' +
        '#' + VOL_ID + ' em{display:none;}' +
        '#' + VOL_ID + ' input[type=range]{width:104px;}' +
      '}';
    (document.head || document.documentElement).appendChild(s);
  }

  /* ---------------- 与本机服务通讯（跨端口，服务端已开 CORS） ---------------- */
  function post(path, data) {
    return fetch(API + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data || {})
    }).then(function (r) { return r.json(); });
  }

  function getStatus() {
    return fetch(API + '/status', { cache: 'no-store' })
      .then(function (r) { return r.json(); }).catch(function () { return {}; });
  }

  function video() { return document.querySelector('video'); }

  function guidFromUrl() {
    var m = location.pathname.match(/\/v\/video\/([0-9a-zA-Z]+)/);
    return m ? m[1] : '';
  }

  /* 同源请求，带浏览器自己的登录态；失败不致命，只是少一条兜底 */
  function resolvePath(guid) {
    if (!guid) return Promise.resolve('');
    return fetch('/v/api/v1/item/' + guid, { credentials: 'include' })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        var d = j && (j.data || j);
        var p = (d && d.path) || '';
        if (!p && d && d.list && d.list[0]) p = d.list[0].path || '';
        if (!p && d && d.item) p = d.item.path || '';
        return p;
      })
      .catch(function () { return ''; });
  }

  var HEI = '"PingFang SC","Hiragino Sans GB","Heiti SC","Source Han Sans SC",' +
            '"Noto Sans CJK SC","Microsoft YaHei",system-ui,-apple-system,sans-serif';
  var OUTLINE = '-1.5px -1.5px 0 #fff,0 -1.5px 0 #fff,1.5px -1.5px 0 #fff,' +
                '-1.5px 0 0 #fff,1.5px 0 0 #fff,' +
                '-1.5px 1.5px 0 #fff,0 1.5px 0 #fff,1.5px 1.5px 0 #fff,' +
                '0 3px 14px rgba(0,0,0,.22)';

  function toast(msg, ms) {
    var t = document.createElement('div');
    t.textContent = msg;
    t.style.cssText =
      'position:fixed;left:50%;top:50%;' +
      'transform:translate(-50%,-50%) scale(.94);' +
      'z-index:2147483647;pointer-events:none;' +
      'max-width:86vw;text-align:center;' +
      'color:#1F6FE5;' +
      'font-family:' + HEI + ';' +
      'font-size:17px;' +
      'font-size:clamp(15px,3.2vmin,20px);' +
      'font-weight:700;line-height:1.5;letter-spacing:.5px;' +
      'text-shadow:' + OUTLINE + ';' +
      'opacity:0;transition:opacity .18s ease,transform .18s cubic-bezier(.2,.8,.3,1);';
    document.body.appendChild(t);
    setTimeout(function () {
      t.style.opacity = '1';
      t.style.transform = 'translate(-50%,-50%) scale(1)';
    }, 16);
    setTimeout(function () {
      t.style.opacity = '0';
      t.style.transform = 'translate(-50%,-50%) scale(.98)';
      setTimeout(function () { t.remove(); }, 220);
    }, ms || 2600);
  }

  function setState(b, state) {
    showVol(state === 'casting');
    if (!b) return;
    b.classList.remove('is-casting', 'is-busy');
    if (state === 'casting') {
      b.textContent = LABEL_CASTING;
      b.classList.add('is-casting');
    } else if (state === 'busy') {
      b.textContent = LABEL_BUSY;
      b.classList.add('is-busy');
    } else {
      b.textContent = LABEL_IDLE;
    }
  }

  function pauseEl(el) {
    if (!el) return;
    try { el.pause(); } catch (e) {}
  }

  function muteEl(el) {
    if (!el) return;
    try {
      if (webMuted === null) webMuted = !!el.muted;
      el.muted = true;
    } catch (e) {}
  }

  function unmuteEl(el) {
    if (!el || webMuted === null) return;
    try { el.muted = webMuted; } catch (e) {}
    webMuted = null;
  }

  /* C 方案：投屏后网页播放器不暂停，只静音，当作「遥控器」用。

     注意两个坑（2.0.12 修的）：
     1) 影视播放器在缓冲、切 HLS 段时会瞬时 pause/play，不能当成用户操作，
        否则管线反复 stop/start，屏幕一直闪黑；所以暂停要「连续停住 3s」才算。
     2) 起播后 5s 内一律不响应，等管线真正稳住。 */
  function onPauseCapture(ev) {
    var el = ev.target;
    if (!casting || prepping || !el || el.tagName !== 'VIDEO') return;
    if (el.ended || Date.now() < readyAt) return;
    clearTimeout(pauseTimer);
    pauseTimer = setTimeout(function () {
      if (!casting || !video() || !video().paused) return;
      hdPaused = true;
      post('/pause', { currentTime: el.currentTime }).catch(function () {});
    }, 3000);
  }

  function onResumeCapture(ev) {
    var el = ev.target;
    if (!casting || !el || el.tagName !== 'VIDEO') return;
    muteEl(el);
    clearTimeout(pauseTimer);
    if (!hdPaused) return;
    hdPaused = false;
    lastT = -1;                       /* 重新取基准 */
    seekAt = Date.now() + 1500;       /* 给管线一点重启时间 */
    post('/resume', {}).catch(function () {});
  }

  /* 等电视真正落到目标位置：管线重建时 playing 可能还是旧值，
     所以还要看 pos 是否已经贴近目标（差 12s 内算到位）。 */
  function waitAt(target, n, thenPlay) {
    n = n || 0;
    if (!casting) return;
    getStatus().then(function (s) {
      if (!casting) return;
      var pos = (s && typeof s.pos === 'number') ? s.pos : 0;
      var ok = s && s.playing && pos > 0 && Math.abs(pos - target) < 12;
      if (ok || n >= 70) {
        readyAt = Date.now() + 4000;
        seekAt = Date.now() + 2500;
        var v = video();
        if (v) {
          selfAlign = true;
          try { v.currentTime = pos > 0 ? pos : target; } catch (e) { selfAlign = false; }
        }
        prepping = false;
        startSync();
        if (thenPlay && v && v.paused) { try { v.play(); } catch (e) {} }
        if (n >= 70 && !ok) toast('电视迟迟没接上，先接着播', 3000);
        return;
      }
      setTimeout(function () { waitAt(target, n + 1, thenPlay); }, 500);
    }).catch(function () {
      if (n < 70 && casting) setTimeout(function () { waitAt(target, n + 1, thenPlay); }, 800);
    });
  }

  /* 用户拖进度：影视播放器会发 seeked。自己对齐触发的那个用 selfAlign 排掉。
     跟起播一样处理：先把网页按住，等电视到位，再贴回来续播。 */
  function onSeekedCapture(ev) {
    var el = ev.target;
    if (!casting || prepping || !el || el.tagName !== 'VIDEO') return;
    if (selfAlign) { selfAlign = false; return; }
    if (Date.now() < readyAt) return;

    var t = el.currentTime;
    var wasPlaying = !el.paused;
    prepping = true;
    pauseEl(el);
    clearTimeout(pauseTimer);
    hdPaused = false;
    seekAt = Date.now() + 2500;          /* 重建窗口内不叠请求 */
    lastT = -1;
    toast('电视正在跳转，到位后自动接上…', 2600);
    post('/seek', { currentTime: t }).catch(function () {})
      .then(function () { if (casting) waitAt(t, 0, wasPlaying); })
      .catch(function () { prepping = false; if (wasPlaying) { try { el.play(); } catch (e) {} } });
  }

  document.addEventListener('pause', onPauseCapture, true);
  document.addEventListener('play', onResumeCapture, true);
  document.addEventListener('seeked', onSeekedCapture, true);

  /* 起播是异步的（服务端先应答再起管线），确认真的 playing 再开同步，
     否则同步请求会打在还没起来的播放器上。 */
  function waitPlaying(n, thenPlay) {
    n = n || 0;
    if (!casting) return;
    getStatus().then(function (s) {
      if (!casting) return;
      if (s && s.playing) {
        readyAt = Date.now() + 5000;
        var v = video();
        if (v && typeof s.pos === 'number' && s.pos > 0) {
          /* 贴到电视真正播到的位置，再让网页跟着跑 */
          selfAlign = true;
          try { v.currentTime = s.pos; } catch (e) { selfAlign = false; }
        }
        prepping = false;
        startSync();
        if (thenPlay && v && v.paused) { try { v.play(); } catch (e) {} }
        return;
      }
      if (n < 60) setTimeout(function () { waitPlaying(n + 1, thenPlay); }, 600);
    }).catch(function () {
      if (n < 60 && casting) setTimeout(function () { waitPlaying(n + 1, thenPlay); }, 800);
    });
  }

  /* 电视是基准，网页跟着走：每秒问一次 /status 的 pos（电视实际播到哪），
     网页差超过 1.2s 就把它拉过去。网页侧 seek 是秒级、不黑屏，所以这个
     动作可以频繁做；反过来让电视去追网页就要重建管线（慢且黑屏）。 */
  function tickSync() {
    if (!casting || hdPaused || prepping) return;
    var v = video();
    if (!v) return;
    muteEl(v);
    var now = Date.now();
    if (now < seekAt) return;                   /* 刚对齐/刚重建，别抢 */
    if (v.paused || v.seeking || v.ended) return;
    if (now < alignHold) return;
    var reqAt = Date.now();
    getStatus().then(function (s) {
      if (!casting || hdPaused || prepping || !s || !s.playing) return;
      if (Date.now() < alignHold) return;
      if (typeof s.lat === 'number' && s.lat > 0.3) latEst = s.lat;
      var pos = (typeof s.pos === 'number' ? s.pos : 0);
      if (pos <= 0) return;
      pos += (Date.now() - reqAt) / 1000;        /* 按请求耗时补齐 1s 颗粒 */
      var cur = video();
      if (!cur || cur.seeking) return;
      /* 起播时已经贴过一次，两边各自 1x 走，正常漂移很小。
         只有真跑偏 3s 以上才动一次，避免把进度条反复回拉。 */
      if (Math.abs(cur.currentTime - pos) <= 3.0) return;

      var tnow = Date.now();
      if (!alignWin || tnow - alignWin > 60000) { alignWin = tnow; alignN = 0; }
      alignN += 1;
      if (alignN > 2) {
        alignHold = tnow + 120000;
        alignN = 0;
        if (window.console) console.warn('[fnvideo] 漂移反复超 3s，暂停自动对齐 120s');
        return;
      }

      selfAlign = true;
      try { cur.currentTime = pos; } catch (e) { selfAlign = false; }
      lastT = pos;
      lastWall = tnow;
      seekAt = tnow + 6000;
    }).catch(function () {});
  }

  function startSync() {
    stopSync();
    lastT = -1;
    lastWall = Date.now();
    seekAt = 0;
    syncTimer = setInterval(tickSync, 2000);
  }

  function stopSync() {
    if (syncTimer) { clearInterval(syncTimer); syncTimer = null; }
    clearTimeout(pauseTimer);
    pauseTimer = 0;
    hdPaused = false;
    selfAlign = false;
    prepping = false;
    lastT = -1;
  }

  function warnLocked() {
    var now = Date.now();
    var b = document.getElementById(BTN_ID);
    if (b) {
      b.classList.remove('is-locked');
      void b.offsetWidth;
      b.classList.add('is-locked');
    }
    if (now - warnAt < 1800) return;
    warnAt = now;
    toast('HDMI 投屏中 · 网页当遥控器：拖进度、暂停、继续都会同步过去', 3600);
  }

  function onPlayCapture(ev) {
    var el = ev.target;
    if (!casting || !el || el.tagName !== 'VIDEO') return;
    /* 不暂停：网页继续走，只静音，进度由 startSync 同步给 HDMI */
    muteEl(el);
  }
  document.addEventListener('play', onPlayCapture, true);
  document.addEventListener('playing', onPlayCapture, true);

  function makeButton() {
    ensureStyle();
    var b = document.createElement('button');
    b.id = BTN_ID;
    b.type = 'button';
    b.textContent = LABEL_IDLE;
    b.onclick = function () {
      if (casting) {
        stopSync();
        post('/stop', {}).then(function () {
          casting = false;
          castGuid = '';
          hdPaused = false;
          readyAt = 0;
          unmuteEl(video());
          setState(b, 'idle');
          toast('已停止 HDMI 播放，网页可以继续播放');
        }).catch(function (e) {
          toast('停止失败：' + e, 4000);
        });
        return;
      }
      var v = video();
      var guid = guidFromUrl();
      var t = v ? v.currentTime : 0;
      var direct = srcFromVideo(v);
      var wasPlaying = !!(v && !v.paused);
      /* 先把网页按住：起播这几秒它别再往前走，否则两边一开始就错开 */
      prepping = true;
      pauseEl(v);
      setState(b, 'busy');

      resolvePath(guid).then(function (p) {
        var srcUrl = direct || captured || '';
        /* 本地文件路径优先级最高：ffmpeg 直接读，零拷贝不走 HTTP */
        var localPath = p || capturedFile || '';
        /* 上报一次取流决策，后续排查看 /logs 即可 */
        post('/report', {
          trigger: 'cast-attempt',
          guid: guid,
          pathKind: p ? 'item' : (capturedFile ? 'hooked' : 'none'),
          hasLocalPath: !!localPath,
          srcKind: direct ? 'currentSrc' : (captured ? 'hooked-url' : 'none'),
          srcHead: String(localPath || srcUrl).slice(0, 200)
        }).catch(function () {});

        return post('/play', {
          guid: guid,
          path: localPath,
          currentTime: t,
          title: document.title,
          cookie: document.cookie || '',
          srcUrl: srcUrl
        }).then(function (r) {
          if (r && r.ok) {
            casting = true;
            castGuid = guid;
            setState(b, 'casting');
            toast('电视正在起播，起来后网页自动跟上…');
            muteEl(v);
            waitPlaying(0, wasPlaying);
          } else {
            prepping = false;
            if (wasPlaying && v && v.paused) { try { v.play(); } catch (e) {} }
            setState(b, 'idle');
            toast('投屏失败：' + ((r && (r.error || r.message)) || '未知错误'), 5000);
            post('/report', {
              trigger: 'cast-failed',
              srcKind: direct ? 'currentSrc' : (captured ? 'hooked' : 'none'),
              resp: r
            }).catch(function () {});
          }
        });
      }).catch(function (e) {
        prepping = false;
        if (v && v.paused && wasPlaying) { try { v.play(); } catch (e2) {} }
        setState(b, 'idle');
        toast('无法连接本机服务：' + e, 5000);
      });
    };
    return b;
  }

  /* ---------------- 音量面板（仅投屏中出现） ---------------- */
  var volEl = null, volLevel = 100, volTimer = 0, volDrag = false;

  function paintVol() {
    if (!volEl) return;
    var r = volEl.querySelector('input');
    var n = volEl.querySelector('span');
    if (r && !volDrag) r.value = String(volLevel);
    if (n) n.textContent = volLevel + '%';
  }

  function applyVol(v) {
    volLevel = Math.max(0, Math.min(100, v | 0));
    paintVol();
    clearTimeout(volTimer);
    volTimer = setTimeout(function () {
      post('/volume', { level: volLevel }).then(function (r) {
        if (r && typeof r.volume === 'number') { volLevel = r.volume; paintVol(); }
      }).catch(function () {});
    }, 120);
  }

  function makeVol() {
    var d = document.createElement('div');
    d.id = VOL_ID;
    d.innerHTML = '<em>音量</em>' +
                  '<input type="range" min="0" max="100" step="1" value="100">' +
                  '<span>100%</span>';
    var r = d.querySelector('input');
    r.addEventListener('pointerdown', function () { volDrag = true; });
    r.addEventListener('pointerup', function () { volDrag = false; });
    r.addEventListener('input', function () { applyVol(parseInt(r.value, 10)); });
    r.addEventListener('change', function () {
      volDrag = false;
      applyVol(parseInt(r.value, 10));
    });
    return d;
  }

  function showVol(on) {
    if (on && !volEl) {
      if (!document.body) return;
      ensureStyle();
      volEl = makeVol();
      document.body.appendChild(volEl);
      getStatus().then(function (s) {
        if (s && typeof s.volume === 'number') { volLevel = s.volume; paintVol(); }
      });
    }
    if (volEl) volEl.classList.toggle('on', !!on);
  }

  /* 挂按钮：只认 <video> 是否存在，跟原生播放器 DOM 解耦 */
  setInterval(function () {
    var hasVideo = video() !== null;
    var b = document.getElementById(BTN_ID);
    if (hasVideo && !b && document.body) {
      document.body.appendChild(makeButton());
      getStatus().then(function (s) {
        if (s && s.playing) {
          casting = true;
          setState(document.getElementById(BTN_ID), 'casting');
        }
      });
    } else if (!hasVideo && b) {
      b.remove();
    }
  }, 1000);

  /* 投屏会话结束就解锁网页播放；顺带同步音量 */
  setInterval(function () {
    if (!casting) return;
    getStatus().then(function (s) {
      if (s && !s.playing) {
        casting = false;
        castGuid = '';
        setState(document.getElementById(BTN_ID), 'idle');
        toast('HDMI 播放已结束，网页可以继续播放');
        return;
      }
      if (s && typeof s.volume === 'number' && !volDrag && s.volume !== volLevel) {
        volLevel = s.volume;
        paintVol();
      }
    });
  }, 2000);

  /* 页面一加载就先对齐状态：刷新后若 HDMI 还在播，立刻进锁定态 */
  getStatus().then(function (s) {
    if (s && s.playing) {
      casting = true;
      setState(document.getElementById(BTN_ID), 'casting');
      var v = video();
      if (v) muteEl(v);
      waitPlaying(0, false);
    }
  });

  window.addEventListener('error', function (e) {
    if (!e || !e.message) return;
    post('/report', { trigger: 'js-error', message: String(e.message).slice(0, 300) })
      .catch(function () {});
  }, true);
})();