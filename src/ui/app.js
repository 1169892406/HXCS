/**
 * HXCS 社区商店 —— 插件自带配置界面的前端逻辑。
 *
 * # 这个文件跑在哪里
 *
 * 它跑在平台的 `<iframe sandbox="allow-scripts">` 里（**不带** allow-same-origin）：
 *   · 源是不透明的 `null` ⇒ 与平台不同源，读不到平台的 localStorage/sessionStorage；
 *   · 平台静态路由下发 `connect-src 'none'` ⇒ **本文件一次网络请求都不能发**；
 *   · 平台的全部鉴权是 `Authorization: Bearer`，令牌在宿主页面里 ⇒ 本文件也拿不到。
 *
 * 所以所有数据交互只能经 postMessage 求宿主代办。契约（与平台侧
 * `pluginUiProtocol.ts` 逐字对齐，改一侧就必须改另一侧）：
 *
 *   ① 握手（扁平 postMessage，宿主 → 本页）
 *        { hx: 1, type: 'connect', plugin_id }
 *      并**随帧转移**一个 MessagePort（event.ports[0]）。
 *
 *   ② 此后所有业务帧走**那个端口**，不再用 window.postMessage。
 *      为什么必须换通道（而不是一直用 window.postMessage）：window 引用在 iframe
 *      **自导航之后依然成立**（同一个 browsing context 换了文档），于是被导航过去的
 *      第三方页面既收得到宿主投来的数据、也发得进命令。MessagePort 属于**文档**，
 *      文档一换端口就死了 —— 这是平台侧 SEC-B1 的修法，本页只是它的另一端。
 *
 *   ③ 存活探测（宿主 → 本页，**走端口**）
 *        { hx: 1, type: 'ping' }  ⇒  必须回 { hx: 1, type: 'pong', plugin_id }
 *      宿主用它判"这个 browsing context 还是不是我们那份文档"。**不回 pong 的后果**：
 *      iframe 发生第二次 load（哪怕只是导航被 CSP 拦下）时，宿主收不到 pong 就按
 *      "文档已换"处理 ⇒ `detach('navigated')` **永久切断**通道，界面从此收不到任何
 *      数据（表现为"加载完就一直是空的"）。这是本文件**必须**实现 ping/pong 的原因。
 *
 *   ④ 业务帧（本页 → 宿主，走端口）
 *        请求  { hx: 1, id, op, payload }
 *        应答  { hx: 1, id, ok: true,  result }
 *              { hx: 1, id, ok: false, error: { code, message } }
 *      `id` 由本页生成且**每次唯一**（宿主按 id 对账；重复 id 会被拒）。
 *      可用 op（平台白名单，只有这三条）：
 *        · plugin.config.get   → 读配置
 *        · plugin.config.save  → 存配置（**整体替换**语义）
 *        · plugin.tool.call    → 调插件在 manifest 里声明的工具
 *
 *   ⑤ 宿主就绪（宿主 → 本页，走端口）
 *        { hx: 1, type: 'host-ready', plugin_id }
 *      端口是文档打开后才交出来的，页面脚本可能比它早跑 ⇒ 收到这条再发首个请求。
 *      （本页还额外做了一次主动 config.get，两条路都能到，见 boot()。）
 *
 * # 为什么是经典脚本、不是 ES module
 * 不透明源下 `<script type="module">` 要走 CORS，会被浏览器拦（实测）。经典脚本没有
 * 这条限制，且本页不需要 import 任何东西。文件末尾还挂了 window.__hxcsUi 方便排障。
 */
(function () {
  'use strict';

  /** 协议版本。与平台常量 PLUGIN_UI_PROTOCOL 必须相等（不匹配的帧一律被丢弃）。 */
  var HX = 1;

  /**
   * 调用超时（毫秒）。
   *
   * 平台侧对每次 RPC 有自己的 15s 超时并会回一个 `PLUGIN_UI_TIMEOUT` 错误帧；
   * 这里再设一个**略长**的兜底，是为了覆盖"端口还在、但宿主那条 promise 已被丢弃"
   * 的极端情形 —— 没有它，界面会永远停在"测试中…"。
   * 取 18s（> 平台 15s）让平台的错误帧优先到达，本兜底只在平台也失声时才触发。
   */
  var RPC_TIMEOUT_MS = 18000;

  /** 配置键名（与 manifest.config_schema 逐字对齐）。 */
  var KEYS = {
    community: 'community_enabled',
    registry: 'registry_url',
    ha: 'ha_compat_enabled',
    proxy: 'proxy_url',
    /* 注册表自动维护（2026-11-21） */
    regRepo: 'registry_repo',
    token: 'github_token',
    autoSync: 'auto_registry_sync',
    intervalHours: 'registry_sync_interval_hours',
    dryRun: 'registry_sync_dry_run',
  };

  /** 兜底默认值（仅当 manifest 的 default 与当前值都拿不到时用）。 */
  var FALLBACK = {
    community_enabled: false,
    registry_url: 'https://raw.githubusercontent.com/1169892406/HXCS-Registry/main',
    ha_compat_enabled: false,
    proxy_url: '',
    registry_repo: '1169892406/HXCS-Registry',
    github_token: '',
    auto_registry_sync: false,
    registry_sync_interval_hours: 6,
    registry_sync_dry_run: true,
  };

  // ---------------------------------------------------------------- 传输层

  /** 握手交出的端口（收到 connect 之前为 null）。 */
  var port = null;
  /** 本页的 plugin_id —— pong 帧要原样带回。 */
  var pluginId = '';
  /** 在途请求：id → {resolve, reject, timer}。 */
  var pending = {};
  var seq = 0;
  /** 端口是否已建立（决定 UI 上那句连接状态）。 */
  var connected = false;
  /**
   * 通道是否已被宿主判死（收到 frame-navigated 之类）。
   * 只用于把界面状态说清楚，不再做任何"自动重连" —— 重连必须由用户点「重新加载」，
   * 那是平台组件的 reloadSeq，会重建桥。
   */
  var channelDead = false;
  /** 已回的 pong 帧数与最后一帧（仅形状，供排障/闸门断言）。 */
  var pongCount = 0;
  var lastPongSent = null;

  function nextId() {
    seq += 1;
    return 'ui-' + Date.now().toString(36) + '-' + seq.toString(36);
  }

  /** 把一帧投给宿主。没有端口时返回 false（调用方据此给友好提示）。 */
  function send(frame) {
    if (!port) return false;
    try {
      port.postMessage(frame);
      return true;
    } catch (e) {
      return false;
    }
  }

  /**
   * 发一次 RPC。返回 Promise<result>；失败 reject 一个带 code 的 Error。
   *
   * 三个清理点（缺一个就会漏）：settle 时清 timer、删 pending，超时也走同一条路。
   */
  function rpc(op, payload) {
    return new Promise(function (resolve, reject) {
      if (!port) {
        reject(makeErr('PLUGIN_UI_FRAME_NOT_ATTACHED', '还没有连上平台（稍等片刻或点「测试连通」重试）'));
        return;
      }
      var id = nextId();
      var timer = setTimeout(function () {
        if (pending[id]) {
          delete pending[id];
          reject(makeErr('PLUGIN_UI_TIMEOUT', '平台没有在超时内应答（可以重试）'));
        }
      }, RPC_TIMEOUT_MS);
      pending[id] = { resolve: resolve, reject: reject, timer: timer };
      var frame = { hx: HX, id: id, op: op };
      if (payload !== undefined) frame.payload = payload;
      if (!send(frame)) {
        delete pending[id];
        clearTimeout(timer);
        reject(makeErr('PLUGIN_UI_FRAME_NOT_ATTACHED', '通信通道尚未建立'));
      }
    });
  }

  function makeErr(code, message) {
    var e = new Error(message || code);
    e.code = code;
    return e;
  }

  /** 端口来帧的统一入口：pong / 业务应答 / 其它（含 host-ready）。 */
  /** 主题切换（宿主下发）。平台写 <html data-theme>，此处同步到本页根节点。 */
  function applyTheme(theme) {
    try {
      document.documentElement.setAttribute('data-theme', theme);
    } catch (e) {}
  }

  function onPortMessage(event) {
    var m = event && event.data;
    if (!m || typeof m !== 'object') return;

    // ③ 存活探测：必须回 pong，否则宿主会把本页判成"换了文档"并永久切断。
    if (m.type === 'ping') {
      var pongFrame = { hx: HX, type: 'pong', plugin_id: pluginId };
      send(pongFrame);
      // 只记**形状**（不含任何配置值），供浏览器闸门断言字段名/版本号真的对。
      lastPongSent = pongFrame;
      pongCount += 1;
      return;
    }

    /*
     * ★ 主题 / 界面声明帧（2026-11-23）：本页原来**完全没处理**这一帧，
     * 于是宿主下发的 scrollbar:'host'（滚动归平台）、host_back（隐藏自带返回）、
     * height_range（高度区间）全部收不到 —— 表现就是"插件自己有滚动条、
     * 右侧不自适应"，与 HX-MI 行为不一致。
     *
     * 收到后交给 SDK：它负责关掉文档自身滚动、撑满可用宽度、隐藏重复的返回按钮。
     */
    if (m.type === 'theme') {
      startHeightReporting();
      if (uiKit) uiKit.acceptHostFrame(m);
      if (typeof m.theme === 'string') applyTheme(m.theme);
      return;
    }

    // ⑤ 宿主就绪：这是"可以开始发请求了"的信号。
    if (m.type === 'host-ready') {
      connected = true;
      renderConn();
      // 内容高度上报（2026-11-08）：通道已就绪，把"本页需要多高"交给宿主，
      // 之后滚动由平台页接管（插件页不该有自己的滚动条）。
      startHeightReporting();
      if (firstLoadPending) {
        firstLoadPending = false;
        doLoadConfig();
      }
      return;
    }

    // ④ 业务应答：按 id 结算。
    if (typeof m.id === 'string' && typeof m.ok === 'boolean') {
      var p = pending[m.id];
      if (!p) return; // 迟到的应答（我方已超时）——丢弃，不二次结算
      delete pending[m.id];
      clearTimeout(p.timer);
      if (m.ok) {
        p.resolve(m.result);
      } else {
        var err = m.error || {};
        p.reject(makeErr(err.code || 'PLUGIN_UI_HANDLER_FAILED', err.message || '平台拒绝了这次操作'));
      }
      return;
    }
  }

  /** 收下宿主交来的端口。**一帧一次**：已有端口就不再接受（宿主侧同样一帧只交一次）。 */
  function onWindowMessage(event) {
    var m = event && event.data;
    if (!m || typeof m !== 'object' || m.type !== 'connect' || m.hx !== HX) return;
    if (port) return; // 已经接上，忽略重复握手
    var p = event.ports && event.ports[0];
    if (!p) return;
    port = p;
    pluginId = typeof m.plugin_id === 'string' ? m.plugin_id : '';
    connected = true;
    // DOM 规范：addEventListener('message') **不会**隐式启动端口（只有设置 onmessage 会）。
    // 不显式 start 的端口会把消息静默丢弃 —— 表现为"宿主发来的帧永远到不了本页"。
    // 这里用 onmessage = fn 的形式（它本身就会启动端口），并在有 start 时再显式调一次。
    port.onmessage = onPortMessage;
    if (typeof port.start === 'function') {
      try { port.start(); } catch (e) { /* 已启动 */ }
    }
    renderConn();
    // 端口就绪同样上报（与 host-ready 是两条独立路径，缺哪条都会表现为
    // "有时候滚动条正常、有时候还是双层"）。
    startHeightReporting();
    if (firstLoadPending) {
      firstLoadPending = false;
      doLoadConfig();
    }
  }

  window.addEventListener('message', onWindowMessage);

  // ---------------------------------------------------------------- 状态与渲染

  /** 当前表单（与 baseline 比较判 dirty）。 */
  var form = clone(FALLBACK);
  /** 载入时的基线：保存按钮是否可点由它决定。 */
  var baseline = clone(FALLBACK);
  /** manifest schema 的 properties（取 default 用）。 */
  var schemaProps = {};
  /**
   * 已经保存过值的密钥字段名（平台 `config_secrets_set`）。
   *
   * 平台**从不**把密钥值回给前端（那是 secret 的语义）。所以密码框只能显示
   * "已保存（留空 = 不修改）"，不能假装有值 —— 假装会让人以为输入框里的占位符
   * 就是当前值，改别的字段一保存就把 token 冲掉。
   */
  var res_secretsSet = [];
  var loading = true;
  var saving = false;
  var probing = false;
  /** 首次 config.get 是否还没发出（收到 connect / host-ready 之前挂起）。 */
  var firstLoadPending = true;
  /** 已保存过一次？用于"保存后 reload"的时序。 */
  var meta = { name: '', version: '' };

  function clone(o) {
    return JSON.parse(JSON.stringify(o));
  }

  function $(id) {
    return document.getElementById(id);
  }

  /* 2026-11-08 用户裁定：「已连接平台」chip 删除 —— 插件随平台服务自动加载，
     连接状态没有信息量。通道死亡（channelDead）时由 banner 报错，不靠常驻 chip。 */
  function renderConn() {}

  /*
   * ── 内容高度上报（2026-11-08）────────────────────────────────────────
   *
   * # 为什么要插件自己上报
   *
   * 本页面跑在 sandbox iframe 里（opaque origin）。平台**读不到**它的
   * scrollHeight —— 这是跨源隔离的必然结果，不是平台偷懒。所以"内容有多高"
   * 只有本页自己知道，只能由本页通过协议 op `plugin.ui.resize` 上报。
   *
   * # 上报之后发生什么
   *
   * 宿主把 iframe 高度设成上报值 ⇒ 内容不再在 iframe 内部滚，改用**平台页**
   * 那条滚动条 —— 用户口径：插件配置页要与语音识别页一致（只有一条滚动条）。
   *
   * # 去抖与幂等
   *
   * 用 ResizeObserver 观察 body，变化后 150ms 去抖再报；只在高度**整数像素**
   * 变化时才发（子像素抖动会让宿主每帧 setState）。重复上报同值是幂等的。
   */
  var lastReportedHeight = 0;
  var lastReportedBox = '';
  var resizeTimer = null;

  /**
   * 上报内容高度 + **内容盒**（2026-11-09）。
   *
   * # 为什么还要报水平信息
   *
   * 平台在 iframe 外面，看不到本页布局。它想在页头放一个按钮并对齐到本页
   * 内容区（`.wrap{max-width:1080px;margin:0 auto}`），只能靠猜宽度 ——
   * 猜 1080 时视口更宽就落到整宽右端、猜 880 时另一插件是 1200，
   * 用户三次反馈「按钮还在右上角」。
   *
   * 本页自己量一下 `.wrap` 的 getBoundingClientRect() 就有准确答案：
   *   contentLeft  = 内容盒左边缘相对视口的偏移
   *   contentWidth = 内容盒宽度
   *
   * 平台据此把按钮放在内容盒右边缘 —— 精确对齐，不再猜。
   */
  function reportContentHeight() {
    var rect = document.body.getBoundingClientRect();
    var h = Math.ceil(rect.height);
    if (h <= 0) return;
    var payload = { height: h };
    // 内容盒：找本页的主容器（.wrap）；找不到就报 body 的（等价于整宽）。
    var wrap = document.querySelector('.wrap') || document.body;
    var box = wrap.getBoundingClientRect();
    if (box.width > 0) {
      payload.contentLeft = Math.round(box.left);
      payload.contentWidth = Math.round(box.width);
    }
    // 高度与内容盒都按整数去重：子像素抖动不该让宿主每帧 setState。
    var boxKey = payload.contentLeft + 'x' + payload.contentWidth;
    var heightChanged = Math.abs(h - lastReportedHeight) >= 1;
    var boxChanged = boxKey !== lastReportedBox;
    if (!heightChanged && !boxChanged) return;
    lastReportedHeight = h;
    lastReportedBox = boxKey;
    // 失败静默：上报是**体验优化**，不该在通道未就绪时刷错误提示。
    rpc('plugin.ui.resize', payload).catch(function () {});
  }

  function scheduleHeightReport() {
    if (resizeTimer) clearTimeout(resizeTimer);
    resizeTimer = setTimeout(reportContentHeight, 150);
  }

  /**
   * 起高度上报（2026-11-23 改用平台 SDK hx-plugin-ui.js）。
   *
   * # 为什么不再自己写 ResizeObserver
   *
   * 本页原来自己量 body 高度 + 去抖 + 上报，另一处（HX-MI）也各写一份，两份
   * 细节不同（量 body 盒高 vs 加 margin、clamp 区间各一个数字），用户看到的是
   * "每个插件页面滚动行为都不一样"。平台据此发了统一小工具：
   *
   *   · 高度口径一致（documentElement.scrollHeight 与 body 盒高+margin 取大）；
   *   · clamp 区间由宿主 theme 帧下发（height_range），不是各写一个数字；
   *   · 宿主声明 scrollbar:'host' 时，把文档自身滚动关掉并把根容器撑满可用宽度
   *     —— 滚动统一归平台页（用户 2026-11-23：上下页面与右侧滑动都要自适应）。
   *
   * 保留 contentLeft/contentWidth 上报：平台用它把工具条按钮对齐到内容盒右缘
   * （用户 2026-11-09 三次反馈「按钮还在右上角」的修法）。
   */
  var uiKit = null;

  function reportContentHeight() {
    // 内容盒仍然要报：平台在 iframe 外面，看不到本页布局
    var wrap = document.querySelector('.wrap') || document.body;
    var box = wrap.getBoundingClientRect();
    if (box.width > 0) {
      var payload = {
        height: Math.ceil(document.body.getBoundingClientRect().height),
        contentLeft: Math.round(box.left),
        contentWidth: Math.round(box.width),
      };
      // 高度交给 SDK（它负责 clamp 与去重）；这里只补内容盒
      rpc('plugin.ui.resize', payload).catch(function () {});
    }
    if (uiKit) uiKit.report();
  }

  function scheduleHeightReport() {
    if (uiKit) uiKit.report();
  }

  function startHeightReporting() {
    if (!uiKit && typeof HxPluginUi !== 'undefined') {
      uiKit = HxPluginUi.start({
        rpc: function (op, payload) { return rpc(op, payload); }
      });
    }
    scheduleHeightReport();
  }

  /** 开关的状态文字（纯展示，与控件 aria-checked 同源）。 */
  function renderToggles() {
    var c = $('community-state');
    if (c) c.textContent = form[KEYS.community] ? '已启用' : '已关闭';
    var h = $('ha-state');
    if (h) h.textContent = form[KEYS.ha] ? '已开启' : '已关闭';
    var swC = $('sw-community');
    if (swC) swC.setAttribute('aria-checked', form[KEYS.community] ? 'true' : 'false');
    var swH = $('sw-ha');
    if (swH) swH.setAttribute('aria-checked', form[KEYS.ha] ? 'true' : 'false');

    /* 注册表自动维护（2026-11-21） */
    var a = $('autosync-state');
    if (a) a.textContent = form[KEYS.autoSync] ? '已开启' : '已关闭';
    var swA = $('sw-autosync');
    if (swA) swA.setAttribute('aria-checked', form[KEYS.autoSync] ? 'true' : 'false');
    var dr = $('dryrun-state');
    if (dr) dr.textContent = form[KEYS.dryRun] ? '仅检测不推送（安全）' : '会真的写注册表';
    var swD = $('sw-dryrun');
    if (swD) swD.setAttribute('aria-checked', form[KEYS.dryRun] ? 'true' : 'false');
  }

  /** 输入框回显（只在载入时写，避免用户打字时被覆盖）。 */
  function renderInputs() {
    var r = $('in-registry');
    if (r && document.activeElement !== r) r.value = form[KEYS.registry] || '';
    var p = $('in-proxy');
    if (p && document.activeElement !== p) p.value = form[KEYS.proxy] || '';
    /* 注册表自动维护：仓库 / Token / 间隔（Token 是密码框，只回显"已设置"占位） */
    var rp = $('in-regrepo');
    if (rp && document.activeElement !== rp) rp.value = form[KEYS.regRepo] || '';
    var tk = $('in-token');
    if (tk && document.activeElement !== tk) {
      // 平台不会把密钥值回给前端（secret 字段只回"已设置集合"），这里不假装有值
      tk.value = '';
      tk.placeholder = (res_secretsSet && res_secretsSet.indexOf('github_token') >= 0)
        ? 'GitHub Token 已保存（留空 = 不修改）'
        : 'GitHub Token（写权限，可留空）';
    }
    var iv = $('in-interval');
    if (iv && document.activeElement !== iv) iv.value = String(form[KEYS.intervalHours] || 6);
  }

  function isDirty() {
    return JSON.stringify(form) !== JSON.stringify(baseline);
  }

  function renderSave() {
    var btn = $('btn-save');
    if (!btn) return;
    btn.disabled = loading || saving || !isDirty() || channelDead;
    btn.textContent = saving ? '保存中…' : '保存配置';
  }

  function setBanner(kind, text) {
    var el = $('state-banner');
    if (!el) return;
    if (!text) {
      el.innerHTML = '';
      return;
    }
    var cls = kind === 'err' ? 'banner banner--err' : kind === 'info' ? 'banner banner--info' : 'banner banner--warn';
    el.innerHTML = '';
    var div = document.createElement('div');
    div.className = cls;
    div.setAttribute('data-testid', 'hxcs-ui-banner');
    div.textContent = text;
    el.appendChild(div);
  }

  /** 把不可信错误信息里最常见的网络故障翻译成人话（与平台页面同一口径）。 */
  function friendlyNetErr(raw) {
    var s = String(raw || '');
    if (/timeout|timed out|broken pipe|EOF|network|unreachable|Connection refused/i.test(s)) {
      return '地址访问超时：' + (form[KEYS.registry] || '注册表') +
        ' 不可达（直连慢或被阻断）。可在「下载代理」配置代理后保存并重试';
    }
    return s;
  }

  // ---------------------------------------------------------------- 六项功能

  /** 读配置：plugin.config.get。 */
  function doLoadConfig() {
    loading = true;
    renderSave();
    setBanner('info', '');

    rpc('plugin.config.get')
      .then(function (res) {
        var cfg = (res && res.config) || {};
        var schema = (res && res.config_schema) || {};
        schemaProps = (schema && schema.properties) || {};
        res_secretsSet = (res && res.config_secrets_set) || [];
        meta.name = (res && res.plugin_id) || '';
        meta.version = (res && res.version) || '';
        var next = formFrom(cfg, schemaProps);
        form = next;
        baseline = clone(next);
        loading = false;
        var title = $('plugin-title');
        if (title && meta.name) title.textContent = meta.name;
        renderToggles();
        renderInputs();
        renderSave();
        // 功能 6：社区状态展示（开关打开时才拉，避免关闭状态下的无意义错误）
        renderCatalogPlaceholder();
        if (form[KEYS.community]) void loadCatalog();
        void loadRegistryPolicy();
      })
      .catch(function (e) {
        loading = false;
        renderSave();
        var code = (e && e.code) || '';
        if (code === 'PERM_FORBIDDEN' || code === 'PLUGIN_PERMISSION_DENIED') {
          setBanner('warn', '读不到配置是权限问题（需要 plugin.manage），不是这个插件没有配置项。');
        } else if (code === 'PLUGIN_NOT_FOUND') {
          setBanner('warn', '这个家庭还没有 HXCS 插件的实例。');
        } else if (code === 'PLUGIN_UI_FRAME_NOT_ATTACHED') {
          // 通道还没建立：不是错误，等 connect / host-ready 会重试一次
          firstLoadPending = true;
          setBanner('info', '正在等待与平台建立通道…');
        } else {
          setBanner('err', '配置读取失败：' + ((e && e.message) || code));
        }
      });
  }

  /**
   * manifest default 优先、当前值次之、最后 FALLBACK —— 与平台页面 formFrom 同一口径。
   * 差异：本页**不**把空串当成"有效值"以外的特殊情形（HXCS 的 proxy_url 空串就是直连）。
   */
  /**
   * 表单状态 = 兜底默认 → schema 默认 → 已保存值（顺序即优先级）。
   *
   * ## 为什么不再用"逐字段列举"（2026-11-21 修）
   *
   * 旧实现把四个字段一个个写死返回。后果有两层：
   *  ① 新加的配置项（registry_repo / github_token / auto_registry_sync /
   *     registry_sync_interval_hours / registry_sync_dry_run）**读不到**：
   *     界面永远显示兜底值，用户以为"开关没生效"；
   *  ② 更糟的是保存：`plugin.config.save` 是**整体替换**，而 form 里没有那些键
   *     ⇒ 用户改任一开关一保存，就把没在表单里的配置（含 GitHub Token）一起抹掉。
   *
   * 现在改成"兜底 → schema 默认 → 已保存值"合并，任何 manifest 里声明的字段
   * 都自动进表单，新增配置不需要再改这里。
   *
   * ⚠ 空串是**合法且有含义**的值（proxy_url 空 = 直连、token 空 = 不修改），
   * 所以直接覆盖，不用"非空才覆盖"那种会吃掉空值的写法。
   */
  function formFrom(cfg, props) {
    var out = clone(FALLBACK);
    if (props) {
      Object.keys(props).forEach(function (k) {
        var d = props[k] ? props[k]['default'] : undefined;
        if (d !== undefined) out[k] = d;
      });
    }
    Object.keys(cfg || {}).forEach(function (k) {
      out[k] = cfg[k];
    });
    // 类型归一（平台可能把整数读成字符串，别让开关/数字框显示错）
    out[KEYS.community] = !!out[KEYS.community];
    out[KEYS.ha] = !!out[KEYS.ha];
    out[KEYS.autoSync] = !!out[KEYS.autoSync];
    out[KEYS.dryRun] = out[KEYS.dryRun] !== false; // 缺省即安全侧：只检测不推送
    var iv = parseInt(out[KEYS.intervalHours], 10);
    out[KEYS.intervalHours] = isNaN(iv) ? 6 : Math.min(168, Math.max(1, iv));
    if (typeof out[KEYS.registry] !== 'string' || !out[KEYS.registry]) {
      out[KEYS.registry] = FALLBACK.registry_url;
    }
    if (typeof out[KEYS.proxy] !== 'string') out[KEYS.proxy] = '';
    if (typeof out[KEYS.regRepo] !== 'string' || !out[KEYS.regRepo]) {
      out[KEYS.regRepo] = FALLBACK.registry_repo;
    }
    if (typeof out[KEYS.token] !== 'string') out[KEYS.token] = '';
    return out;
  }

  /**
   * 保存前的载荷整理：**空值的密钥字段要整键删掉**。
   *
   * 平台对密钥字段是三态（见 pluginsvc.splitConfigSecrets）：
   *   · 字段缺席   = 不动（保留已保存的值）
   *   · 空字符串   = **清除**
   *   · 非空字符串 = 覆盖
   *
   * 而本页的 token 输入框在"已保存"状态下显示的是占位符、值为空 —— 如果直接把
   * form 提交上去，用户只是改了个开关，就会把 GitHub Token 一起清掉（这类
   * "改 A 把 B 弄没了"是最难排查的一类事故）。所以这里显式删键。
   */
  function payloadForSave() {
    var out = clone(form);
    Object.keys(out).forEach(function (k) {
      if ((k === KEYS.token) && !out[k]) delete out[k];
    });
    return out;
  }

  /** 保存：plugin.config.save（整体替换）。 */
  function doSave() {
    if (saving || loading) return;
    saving = true;
    renderSave();
    rpc('plugin.config.save', { config: payloadForSave() })
      .then(function () {
        saving = false;
        setBanner('info', '已保存社区商店配置（配置热生效，不需要重启服务）');
        // 保存后重读一次：以**服务端**为准重建基线（而不是把本地值当成已保存的事实）
        doLoadConfig();
        if (form[KEYS.community]) void loadCatalog();
      })
      .catch(function (e) {
        saving = false;
        renderSave();
        var code = (e && e.code) || '';
        var msg = (e && e.message) || '';
        setBanner('err', '保存失败' + (code ? '［' + code + '］' : '') + '：' + msg);
      });
  }

  /** 功能 3：测试连通。**经 plugin.tool.call 调 catalog_list**，不 direct fetch。 */
  function doProbe() {
    if (probing) return;
    var out = $('probe-result');
    probing = true;
    var btn = $('btn-probe');
    if (btn) btn.textContent = '测试中…';
    if (out) {
      out.className = 'note';
      out.textContent = '正在经插件探测注册表…';
    }

    function done(kind, text) {
      probing = false;
      if (btn) btn.textContent = '测试连通';
      if (out) {
        out.className = 'note ' + (kind === 'ok' ? 'note--ok' : 'note--bad');
        out.textContent = (kind === 'ok' ? '✅ ' : '❌ ') + text;
      }
    }

    // 先落盘再探测：catalog_list 读的是**已保存**的 registry_url / proxy_url。
    // 直接探测会让用户以为"改了地址立刻就测了"，而插件侧用的还是旧值 —— 那种
    // "测试结果与界面显示不一致"最难解释。所以这里明确先保存再测。
    var needSave = isDirty();
    var chain = needSave
      ? rpc('plugin.config.save', { config: payloadForSave() }).then(function () {
          baseline = clone(form);
          renderSave();
          return null;
        })
      : Promise.resolve(null);

    chain
      .then(function () {
        return rpc('plugin.tool.call', { tool: 'catalog_list', args: {} });
      })
      .then(function (res) {
        // 宿主把 /invoke/ 的两种结果都翻译成统一形状：
        //   成功 → data（即插件 catalog_list 的返回：{registry_version, trust_root, plugins:[…]}）
        //   业务失败（200 + ok:false）→ {ok:false, kind, message}
        if (res && res.ok === false) {
          done('bad', friendlyNetErr(res.message || '注册表不可达'));
          return;
        }
        var plugins = (res && res.plugins) || [];
        var root = (res && res.trust_root) || {};
        var prebuilt = plugins.filter(function (p) {
          return p && p.type !== 'ha_integration';
        });
        done(
          'ok',
          '可访问 · ' + prebuilt.length + ' 个插件 · 信任根 ' + (root.key_id || '—')
        );
        // 探测成功顺手把社区状态刷新一次（同一次数据，不额外发请求）
        renderCatalog({ data: res });
      })
      .catch(function (e) {
        var code = (e && e.code) || '';
        if (code === 'PLUGIN_UI_TOOL_NOT_ALLOWED') {
          done('bad', '平台没有放行 catalog_list 工具调用（manifest.tools 未声明或宿主白名单为空）');
          return;
        }
        if (code === 'PLUGIN_UI_FRAME_NOT_ATTACHED') {
          done('bad', '还没有连上平台，请稍后重试');
          return;
        }
        done('bad', friendlyNetErr((e && e.message) || code || '注册表不可达'));
      });
  }

  /** 功能 6：社区状态展示 —— 调 catalog_list 拿插件数。 */
  var catalogSeq = 0;
  function loadCatalog() {
    var my = ++catalogSeq;
    var body = $('catalog-body');
    if (body) {
      body.innerHTML = '';
      var d = document.createElement('div');
      d.className = 'desc';
      d.textContent = '读取注册表…';
      body.appendChild(d);
    }
    rpc('plugin.tool.call', { tool: 'catalog_list', args: {} })
      .then(function (res) {
        if (my !== catalogSeq) return; // 有更新的请求在跑，丢弃旧结果
        renderCatalog({ data: res });
      })
      .catch(function (e) {
        if (my !== catalogSeq) return;
        renderCatalog({ error: e });
      });
  }

  function renderCatalogPlaceholder() {
    var body = $('catalog-body');
    if (!body) return;
    body.innerHTML = '';
    var d = document.createElement('div');
    d.className = 'desc';
    d.textContent = form[KEYS.community]
      ? '读取注册表…'
      : '社区插件未启用：打开上方开关并保存后，此处显示注册表内容。';
    body.appendChild(d);
  }

  /** 渲染社区内容。`{data}` 成功；`{error}` 失败。 */
  function renderCatalog(outcome) {
    var body = $('catalog-body');
    if (!body) return;
    body.innerHTML = '';

    if (outcome.error) {
      var e = outcome.error;
      var code = (e && e.code) || '';
      var div = document.createElement('div');
      if (code === 'PLUGIN_UI_TOOL_NOT_ALLOWED') {
        div.className = 'note';
        div.textContent = '平台没有放行 catalog_list 调用：请确认插件 manifest 声明了该工具。';
      } else {
        div.className = 'note';
        div.textContent = '注册表读取失败：' + friendlyNetErr((e && e.message) || code) + '（可点「测试连通」排查）';
      }
      div.setAttribute('data-testid', 'hxcs-ui-catalog-error');
      body.appendChild(div);
      // ★ HACS 目录是**内置离线**的，绝不能被远程注册表失败连坐
      // （2026-11-30：代理失效时 index.json 超时，但 HACS 浏览应照常可用）。
      renderHacsSection(body, { alone: true });
      return;
    }

    var res = outcome.data || {};
    // 业务失败（插件回 200 + ok:false）
    if (res.ok === false) {
      var d0 = document.createElement('div');
      d0.className = 'note';
      d0.textContent = '注册表读取失败：' + friendlyNetErr(res.message || '插件返回失败') + '（可点「测试连通」排查）';
      d0.setAttribute('data-testid', 'hxcs-ui-catalog-error');
      body.appendChild(d0);
      // 同上：HACS 是内置离线目录，远程注册表失败也要照常显示。
      renderHacsSection(body, { alone: true });
      return;
    }

    var plugins = res.plugins || [];
    var root = res.trust_root || {};
    // ## 「注册插件」左右两列表格（用户 2026-11-08 确认的效果稿）
    //
    // · 左列「HACS 插件」= type:ha_integration（HA 集成包，经 worker 的
    //   integration_install 通道安装进 HA 兼容运行时）
    // · 右列「HXCS 插件」= 其余（平台 .hpkg 包，经平台 installFromPackage 安装）
    // 两组都展示 —— 之前把 ha_integration 过滤掉不显示，用户看不到注册表里的
    // HA 集成有哪些。短列用 — 补位；表尾一行汇总数量与信任根。
    var hacs = plugins.filter(function (p) { return p && p.type === 'ha_integration'; });
    var hxcs = plugins.filter(function (p) { return p && p.type !== 'ha_integration'; });
    var rows = Math.max(hacs.length, hxcs.length, 1);

    var tbl = document.createElement('table');
    tbl.className = 'reg-table';
    tbl.setAttribute('data-testid', 'hxcs-ui-catalog-table');

    var thead = document.createElement('thead');
    var htr = document.createElement('tr');
    ['HACS 插件', 'HXCS 插件'].forEach(function (t) {
      var th = document.createElement('th');
      th.textContent = t;
      htr.appendChild(th);
    });
    thead.appendChild(htr);
    tbl.appendChild(thead);

    var tbody = document.createElement('tbody');
    for (var i = 0; i < rows; i++) {
      var tr = document.createElement('tr');
      [hacs[i], hxcs[i]].forEach(function (p) {
        var td = document.createElement('td');
        if (!p) {
          td.textContent = '—';
          td.className = 'reg-table__empty';
        } else {
          td.setAttribute('data-testid', 'hxcs-ui-catalog-item-' + (p.plugin_id || ''));
          var b = document.createElement('b');
          b.textContent = p.name || p.plugin_id || '未命名';
          var v = document.createElement('span');
          v.className = 'mono';
          v.textContent = ' v' + (p.version || '—');
          var lic = document.createElement('span');
          lic.className = 'reg-table__lic';
          lic.textContent = (p.license ? ' ' + p.license : '');
          td.appendChild(b);
          td.appendChild(v);
          td.appendChild(lic);
        }
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    body.appendChild(tbl);

    var foot = document.createElement('div');
    foot.className = 'reg-table__foot';
    var fp = String(root.fingerprint || '').slice(0, 16);
    foot.textContent =
      'HACS ' + hacs.length + ' 个 · HXCS ' + hxcs.length + ' 个 · 信任根：' +
      (root.key_id || '—') + '（指纹 ' + (fp || '—') + '）';
    body.appendChild(foot);

    // 注册表之后追加「HACS 商店」浏览区（2026-11-30）。
    renderHacsSection(body);
  }

  /* ------------------------------------------------------------------
   * HACS 商店浏览（2026-11-30 用户：把 HACS 开源商店插件注册进来）
   *
   * 数据来自插件内置目录（hacs_catalog.json，6113 集成 + 1365 前端卡片），
   * 服务端搜索 + 分页，前端只渲染一页 —— 几千条不会一次塞进 DOM。
   * 安装走 hacs_install：插件按仓库解析最新 release 的 <domain>.zip，
   * 下载后进 HA 兼容运行时并自动加载（与 midea 那条通道一致）。
   * ------------------------------------------------------------------ */
  var hacsKind = 'integration';
  var hacsQuery = '';
  var hacsPage = 1;
  var hacsSeq = 0;
  var hacsBusy = false;

  function renderHacsSection(parent, opts) {
    var alone = !!(opts && opts.alone);
    var wrap = document.createElement('div');
    wrap.className = 'hacs' + (alone ? ' hacs--alone' : '');
    wrap.setAttribute('data-testid', 'hxcs-ui-hacs');

    var head = document.createElement('div');
    head.className = 'hacs__head';
    var t = document.createElement('b');
    t.textContent = 'HACS 商店';
    head.appendChild(t);
    var hint = document.createElement('span');
    hint.className = 'hacs__hint';
    hint.textContent = '（内置官方目录，安装时自动取最新 release）';
    head.appendChild(hint);
    wrap.appendChild(head);

    var bar = document.createElement('div');
    bar.className = 'hacs__bar';
    var tabs = document.createElement('div');
    tabs.className = 'hacs__tabs';
    [['integration', '集成'], ['plugin', '前端卡片']].forEach(function (pair) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'hacs__tab' + (hacsKind === pair[0] ? ' is-on' : '');
      b.textContent = pair[1];
      b.setAttribute('data-testid', 'hxcs-ui-hacs-tab-' + pair[0]);
      b.addEventListener('click', function () {
        if (hacsKind === pair[0]) return;
        hacsKind = pair[0];
        hacsPage = 1;
        renderHacsSection_replace(wrap);
        void loadHacs(wrap);
      });
      tabs.appendChild(b);
    });
    bar.appendChild(tabs);

    var inp = document.createElement('input');
    inp.className = 'input';
    inp.type = 'search';
    inp.placeholder = '搜索仓库名或 domain…';
    inp.value = hacsQuery;
    inp.setAttribute('data-testid', 'hxcs-ui-hacs-search');
    inp.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter') {
        hacsQuery = inp.value.trim();
        hacsPage = 1;
        void loadHacs(wrap);
      }
    });
    var sb = document.createElement('button');
    sb.type = 'button';
    sb.className = 'btn';
    sb.textContent = '搜索';
    sb.addEventListener('click', function () {
      hacsQuery = inp.value.trim();
      hacsPage = 1;
      void loadHacs(wrap);
    });
    bar.appendChild(inp);
    bar.appendChild(sb);
    wrap.appendChild(bar);

    var list = document.createElement('div');
    list.className = 'hacs__list';
    list.setAttribute('data-testid', 'hxcs-ui-hacs-list');
    wrap.appendChild(list);

    var pager = document.createElement('div');
    pager.className = 'hacs__pager';
    pager.setAttribute('data-testid', 'hxcs-ui-hacs-pager');
    wrap.appendChild(pager);

    parent.appendChild(wrap);
    void loadHacs(wrap);
    return wrap;
  }

  /** 切换类别时只重建表格区，不动外层结构（避免搜索框失焦）。 */
  function renderHacsSection_replace(wrap) {
    var tabs = wrap.querySelector('.hacs__tabs');
    if (!tabs) return;
    Array.prototype.forEach.call(tabs.children, function (b) {
      var on = b.getAttribute('data-testid') === 'hxcs-ui-hacs-tab-' + hacsKind;
      b.className = 'hacs__tab' + (on ? ' is-on' : '');
    });
  }

  function loadHacs(wrap) {
    var list = wrap.querySelector('.hacs__list');
    var pager = wrap.querySelector('.hacs__pager');
    if (!list) return;
    var my = ++hacsSeq;
    list.innerHTML = '';
    var d = document.createElement('div');
    d.className = 'desc';
    d.textContent = '读取 HACS 目录…';
    list.appendChild(d);
    if (pager) pager.innerHTML = '';
    rpc('plugin.tool.call', {
      tool: 'hacs_catalog',
      args: { kind: hacsKind, query: hacsQuery, page: hacsPage, page_size: 50 },
    })
      .then(function (res) {
        if (my !== hacsSeq) return;
        renderHacsList(wrap, { data: res });
      })
      .catch(function (e) {
        if (my !== hacsSeq) return;
        renderHacsList(wrap, { error: e });
      });
  }

  function renderHacsList(wrap, outcome) {
    var list = wrap.querySelector('.hacs__list');
    var pager = wrap.querySelector('.hacs__pager');
    if (!list) return;
    list.innerHTML = '';
    if (pager) pager.innerHTML = '';

    if (outcome.error) {
      var e = outcome.error;
      var code = (e && e.code) || '';
      var div = document.createElement('div');
      div.className = 'note';
      div.textContent = code === 'PLUGIN_UI_TOOL_NOT_ALLOWED'
        ? '平台没有放行 hacs_catalog 调用：请确认插件 manifest 声明了该工具。'
        : 'HACS 目录读取失败：' + friendlyNetErr((e && e.message) || code);
      div.setAttribute('data-testid', 'hxcs-ui-hacs-error');
      list.appendChild(div);
      return;
    }
    var res = outcome.data || {};
    if (res.ok === false) {
      var d0 = document.createElement('div');
      d0.className = 'note';
      d0.textContent = 'HACS 目录读取失败：' + friendlyNetErr(res.message || '插件返回失败');
      d0.setAttribute('data-testid', 'hxcs-ui-hacs-error');
      list.appendChild(d0);
      return;
    }
    var items = res.items || [];
    if (!items.length) {
      var empty = document.createElement('div');
      empty.className = 'note';
      empty.textContent = hacsQuery ? '没有匹配的条目。' : '目录为空。';
      list.appendChild(empty);
    }

    var tbl = document.createElement('table');
    tbl.className = 'reg-table';
    tbl.setAttribute('data-testid', 'hxcs-ui-hacs-table');
    var thead = document.createElement('thead');
    var htr = document.createElement('tr');
    ['名称 / 仓库', '操作'].forEach(function (t) {
      var th = document.createElement('th');
      th.textContent = t;
      htr.appendChild(th);
    });
    thead.appendChild(htr);
    tbl.appendChild(thead);
    var tbody = document.createElement('tbody');
    items.forEach(function (it) {
      var tr = document.createElement('tr');
      var td = document.createElement('td');
      td.setAttribute('data-testid', 'hxcs-ui-hacs-item-' + (it.domain || ''));
      var b = document.createElement('b');
      b.textContent = it.domain || it.repo;
      var repo = document.createElement('span');
      repo.className = 'mono';
      repo.textContent = ' ' + (it.repo || '');
      td.appendChild(b);
      td.appendChild(repo);
      tr.appendChild(td);

      var tda = document.createElement('td');
      tda.className = 'hacs__op';
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn';
      btn.textContent = '安装';
      btn.addEventListener('click', function () {
        if (hacsBusy) return;
        hacsBusy = true;
        var old = btn.textContent;
        btn.disabled = true;
        btn.textContent = '安装中…';
        var note = wrap.querySelector('.hacs__op-note');
        if (!note) {
          note = document.createElement('div');
          note.className = 'note hacs__op-note';
          wrap.appendChild(note);
        }
        note.className = 'note hacs__op-note';
        note.textContent = '正在安装 ' + (it.domain || it.repo) + '…';
        rpc('plugin.tool.call', {
          tool: 'hacs_install',
          args: { repo: it.repo, domain: it.domain },
        })
          .then(function (r) {
            if (r && r.ok === false) throw makeErr('HACS_INSTALL_FAILED', r.message || '安装失败');
            var dom = (r && r.domain) || it.domain || it.repo;
            note.className = 'note note--ok hacs__op-note';
            note.textContent = '已安装 ' + dom + (r && r.version ? '（v' + r.version + '）' : '') +
              (r && r.loaded === false && r.load_error ? '（已解压，加载失败：' + r.load_error + '）' : '');
          })
          .catch(function (err) {
            note.className = 'note note--bad hacs__op-note';
            note.textContent = '安装失败：' + friendlyNetErr((err && err.message) || String(err));
          })
          .then(function () {
            hacsBusy = false;
            btn.disabled = false;
            btn.textContent = old;
          });
      });
      tda.appendChild(btn);
      tr.appendChild(tda);
      tbody.appendChild(tr);
    });
    tbl.appendChild(tbody);
    list.appendChild(tbl);

    if (pager) {
      var total = res.total || 0;
      var pageSize = res.page_size || 50;
      var pages = Math.max(1, Math.ceil(total / pageSize));
      var btnPrev = document.createElement('button');
      btnPrev.type = 'button';
      btnPrev.className = 'btn';
      btnPrev.textContent = '上一页';
      btnPrev.disabled = (res.page || 1) <= 1;
      btnPrev.addEventListener('click', function () {
        if (hacsPage <= 1) return;
        hacsPage -= 1;
        void loadHacs(wrap);
      });
      var btnNext = document.createElement('button');
      btnNext.type = 'button';
      btnNext.className = 'btn';
      btnNext.textContent = '下一页';
      btnNext.disabled = !res.has_more;
      btnNext.addEventListener('click', function () {
        if (!res.has_more) return;
        hacsPage += 1;
        void loadHacs(wrap);
      });
      var info = document.createElement('span');
      info.className = 'hacs__pinfo';
      info.textContent = '第 ' + (res.page || 1) + '/' + pages + ' 页 · 共 ' + total + ' 条';
      pager.appendChild(btnPrev);
      pager.appendChild(info);
      pager.appendChild(btnNext);
    }
  }


  // ---------------------------------------------------------------- 事件接线

  function onSwitch(key, stateEl) {
    form[key] = !form[key];
    renderToggles();
    renderSave();
    // 开关变化即影响"社区内容"区块的显示条件（未启用时不该显示注册表内容）
    if (key === KEYS.community) {
      if (form[KEYS.community]) {
        void loadCatalog();
      } else {
        renderCatalogPlaceholder();
      }
    }
    void stateEl;
  }

  /* ------------------------------------------------- 注册表自动维护（2026-11-21） */

  /** 读自动维护的当前策略与「上次同步结果」（只读，不联网）。 */
  function loadRegistryPolicy() {
    rpc('plugin.tool.call', { tool: 'registry_policy', args: {} })
      .then(function (res) {
        if (!res || res.ok === false) return;
        var last = res.last || {};
        if (!last.at) {
          setRegNote('', '还没运行过自动维护。点「检测仓库新版本」先看看有什么可更新。');
          return;
        }
        var applied = last.applied || [];
        var failed = last.failed || [];
        var when = String(last.at).replace('T', ' ').replace('Z', '');
        if (!applied.length && !failed.length) {
          setRegNote('ok', '上次检测（' + when + '）：没有需要同步的插件');
          return;
        }
        var rows = applied.map(function (a) {
          return { plugin_id: a.plugin_id, current: a.from, latest: a.to, outdated: true,
                   note: last.dry_run ? '计划（未写入）' : '已写入' };
        }).concat(failed.map(function (f) {
          return { plugin_id: f.plugin_id, error: f.error };
        }));
        renderRegRows('上次自动维护（' + when + '）', rows, '');
      })
      .catch(function () { /* 只读展示，失败不打扰 */ });
  }


  var regBusy = false;

  function setRegNote(kind, text) {
    var el2 = $('reg-result');
    if (!el2) return;
    el2.className = 'note' + (kind === 'ok' ? ' note--ok' : (kind === 'bad' ? ' note--bad' : ''));
    el2.textContent = text;
  }

  function fmtCount(n) {
    return String(n);
  }

  /** 渲染检测/同步结果：每个插件一行「名字 当前 → 最新 / 状态」。 */
  function renderRegRows(title, rows, footer) {
    var el2 = $('reg-result');
    if (!el2) return;
    el2.className = 'note note--ok';
    el2.innerHTML = '';
    var head = document.createElement('div');
    head.style.fontWeight = '600';
    head.style.marginBottom = '6px';
    head.textContent = title;
    el2.appendChild(head);
    rows.forEach(function (r) {
      var line = document.createElement('div');
      line.className = 'mono';
      line.style.fontSize = '12px';
      line.style.lineHeight = '1.7';
      var state = r.outdated ? '⬆ 有新版本' : (r.error ? '✗ ' + r.error : '✓ 已是最新');
      line.textContent = '· ' + (r.name || r.plugin_id) + '  ' +
        (r.current || '—') + (r.latest && r.latest !== r.current ? ' → ' + r.latest : '') +
        '  ' + state + (r.note ? '（' + r.note + '）' : '');
      el2.appendChild(line);
    });
    if (footer) {
      var f = document.createElement('div');
      f.style.marginTop = '8px';
      f.style.fontSize = '12px';
      f.textContent = footer;
      el2.appendChild(f);
    }
    scheduleHeightReport();
  }

  /** 检测仓库新版本（只读；不需要 token）。 */
  function doRegistryCheck() {
    if (regBusy) return;
    regBusy = true;
    var btn = $('btn-regcheck');
    if (btn) btn.textContent = '检测中…';
    setRegNote('', '正在查询各插件仓库的最新 release…');
    rpc('plugin.tool.call', { tool: 'registry_check', args: {} })
      .then(function (res) {
        if (res && res.ok === false) {
          setRegNote('bad', '检测失败：' + friendlyNetErr(res.message || '未知原因'));
          return;
        }
        var rows = (res && res.plugins) || [];
        var out = rows.filter(function (r) { return r.outdated; });
        var title = out.length
          ? '有 ' + out.length + ' 个插件可更新（共检测 ' + (res.checked || 0) + ' 个）'
          : '全部已是最新（共检测 ' + (res.checked || 0) + ' 个）';
        var footer = out.length
          ? (res.dry_run ? '当前为「仅检测不推送」：点「立即同步注册表」只会报告计划，不会写入。'
            : '当前为「会真的写注册表」：点「立即同步注册表」将下载并提交。') +
            (res.has_token ? '' : ' 未配置 Token：写入前请先在下方填 GitHub Token。')
          : '';
        renderRegRows(title, rows, footer);
      })
      .catch(function (e) {
        setRegNote('bad', '检测失败：' + ((e && e.message) || '未知原因'));
      })
      .then(function () {
        regBusy = false;
        if (btn) btn.textContent = '检测仓库新版本';
      });
  }

  /** 立即同步注册表（受「仅检测不推送」与 token 约束）。 */
  function doRegistrySync() {
    if (regBusy) return;
    var dry = !!form[KEYS.dryRun];
    if (!dry) {
      // 写公开仓库：这一下必须让人明确同意（不用 window.confirm，沙箱里不弹窗）
      setRegNote('', '正在写入注册表（下载插件包并提交）…');
    } else {
      setRegNote('', '正在生成同步计划（当前为「仅检测不推送」，不会写入）…');
    }
    regBusy = true;
    var btn = $('btn-regsync');
    if (btn) btn.textContent = '同步中…';

    // 先落盘配置：同步用的是**已保存**的 token / 仓库 / dry-run
    var chain = isDirty()
      ? rpc('plugin.config.save', { config: payloadForSave() }).then(function () {
          baseline = clone(form);
          renderSave();
          return null;
        })
      : Promise.resolve(null);

    chain
      .then(function () {
        return rpc('plugin.tool.call', { tool: 'registry_sync', args: {} });
      })
      .then(function (res) {
        if (res && res.ok === false) {
          setRegNote('bad', '同步失败：' + friendlyNetErr(res.message || '未知原因'));
          return;
        }
        var applied = (res && res.applied) || [];
        var failed = (res && res.failed) || [];
        var rows = applied.map(function (a) {
          return { plugin_id: a.plugin_id, current: a.from, latest: a.to, outdated: true,
                   note: res.dry_run ? '计划（未写入）' : '已写入注册表' };
        }).concat(failed.map(function (f) {
          return { plugin_id: f.plugin_id, current: '', latest: '', outdated: false,
                   error: f.error };
        }));
        if (!rows.length) {
          setRegNote('ok', '没有需要同步的插件（注册表已是最新）');
          return;
        }
        var title = res.dry_run
          ? '同步计划（' + applied.length + ' 项，未写入）'
          : '已更新注册表：' + applied.length + ' 项';
        renderRegRows(title, rows, failed.length ? '失败 ' + failed.length + ' 项，见上。' : '');
      })
      .catch(function (e) {
        var code = (e && e.code) || '';
        if (code === 'PLUGIN_UI_TOOL_NOT_ALLOWED') {
          setRegNote('bad', '平台没有放行 registry_sync 工具（manifest.tools 未声明）');
          return;
        }
        setRegNote('bad', '同步失败：' + ((e && e.message) || code || '未知原因'));
      })
      .then(function () {
        regBusy = false;
        if (btn) btn.textContent = '立即同步注册表';
      });
  }

  document.addEventListener('DOMContentLoaded', function () {
    var swC = $('sw-community');
    if (swC) swC.addEventListener('click', function () { onSwitch(KEYS.community, $('community-state')); });
    var swH = $('sw-ha');
    if (swH) swH.addEventListener('click', function () { onSwitch(KEYS.ha, $('ha-state')); });

    var inR = $('in-registry');
    if (inR) {
      inR.addEventListener('input', function () {
        form[KEYS.registry] = inR.value;
        renderSave();
      });
    }
    var inP = $('in-proxy');
    if (inP) {
      inP.addEventListener('input', function () {
        form[KEYS.proxy] = inP.value;
        renderSave();
      });
    }

    /* —— 注册表自动维护（2026-11-21） —— */
    var swA = $('sw-autosync');
    if (swA) swA.addEventListener('click', function () { onSwitch(KEYS.autoSync, $('autosync-state')); });
    var swD = $('sw-dryrun');
    if (swD) swD.addEventListener('click', function () { onSwitch(KEYS.dryRun, $('dryrun-state')); });
    var inRepo = $('in-regrepo');
    if (inRepo) {
      inRepo.addEventListener('input', function () {
        form[KEYS.regRepo] = inRepo.value.trim();
        renderSave();
      });
    }
    var inTok = $('in-token');
    if (inTok) {
      inTok.addEventListener('input', function () {
        // 留空 = 不修改（平台不会回传密钥；空字符串提交会被当成"清除"，这里明确只在
        // 用户真的输入了内容时才写进 form）
        if (inTok.value) form[KEYS.token] = inTok.value;
        renderSave();
      });
    }
    var inIv = $('in-interval');
    if (inIv) {
      inIv.addEventListener('input', function () {
        var n = parseInt(inIv.value, 10);
        form[KEYS.intervalHours] = isNaN(n) ? 6 : Math.min(168, Math.max(1, n));
        renderSave();
      });
    }
    var btnCheck = $('btn-regcheck');
    if (btnCheck) btnCheck.addEventListener('click', doRegistryCheck);
    var btnSync = $('btn-regsync');
    if (btnSync) btnSync.addEventListener('click', doRegistrySync);

    var save = $('btn-save');
    if (save) save.addEventListener('click', doSave);
    var probe = $('btn-probe');
    if (probe) probe.addEventListener('click', doProbe);

  // 返回插件列表：iframe（opaque origin）不能操作顶层导航 —— 走协议 op
  // plugin.ui.close（容器执行 onClose；去哪由宿主决定，插件不指定地址）。
  var back = $('btn-back');
  if (back) back.addEventListener('click', function () {
    rpc('plugin.ui.close')
      .catch(function () { /* 容器不支持该 op 时静默：按钮仍在，不藏功能 */ });
  });

    renderConn();
    renderToggles();
    renderInputs();
    renderSave();
    renderCatalogPlaceholder();

    // 主动发一次 config.get：connect 帧可能在脚本执行前就到了（那时 firstLoadPending
    // 已被消费），而更常见的是 connect 还没到 —— 这条请求会因无端口而失败，
    // 失败处把 firstLoadPending 置回 true，等 connect/host-ready 再发一次。
    // 两条路都收敛到"最多各发一次"，不会打双份请求。
    doLoadConfig();
  });

  // 出站端口若被宿主关掉，把状态说清楚（不做自动重连 — 那是平台组件的 reloadSeq）。
  window.addEventListener('pagehide', function () {
    channelDead = true;
    renderConn();
  });

  /* 排障用：真实浏览器闸门可以读它判断"握手成了没有"。**不含任何配置值**。 */
  window.__hxcsUi = {
    probe: function () {
      return {
        connected: connected,
        hasPort: !!port,
        pluginId: pluginId,
        pending: Object.keys(pending).length,
        pongCount: pongCount,
        lastPong: lastPongSent,
        channelDead: channelDead,
      };
    },
    version: 1,
  };
})();