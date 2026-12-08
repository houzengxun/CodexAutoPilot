/* ============================================================
   CodexAutoPilot — Web 控制台前端
   原生 ES module，无构建、无依赖。
   安全：接口文本一律 textContent / createElement，绝不拼 innerHTML。
   ============================================================ */

const $ = (id) => document.getElementById(id);

/* ── 常量 ─────────────────────────────────────────────────── */

const RING_R = 40;                       // 与 index.html 里 circle r 一致
const RING_CIRC = 2 * Math.PI * RING_R;  // 环周长

const QUOTA_POLL_MS = 30_000;
const TASK_POLL_MS = 5_000;
const HEALTH_POLL_MS = 10_000;
const DETECT_POLL_MS = 30_000;
const SSE_FALLBACK_MS = 15_000;   // SSE 断开时的兜底补拉
const EVENT_CAP = 600;
const LOG_PREVIEW = 12;           // 折叠时只显示最近 12 条

const STATE_LABEL = {
  pending: '待运行',
  waiting_quota: '等待额度',
  resuming: '恢复中',
  queued: '已排入 Codex',
  running: '运行中',
  done: '已完成',
  paused: '已暂停',
  failed: '失败',
  blocked_account: '账号受限',
  blocked_cap: '触达上限',
};

const LEVELS = ['debug', 'info', 'warn', 'error'];
const LEVEL_TAG = { debug: 'DBG', info: 'INF', warn: 'WRN', error: 'ERR' };

const TASK_OPS = {
  pause: { label: '暂停', path: 'pause', cls: 'op' },
  resume: { label: '继续', path: 'resume', cls: 'op op-primary' },
  done: { label: '完成', path: 'done', cls: 'op' },
  retry: { label: '重试', path: 'retry', cls: 'op op-primary' },
  cancel: { label: '取消', path: 'cancel', cls: 'op op-danger' },
  delete: { label: '删除', path: 'delete', cls: 'op op-danger' },
  view: { label: '查看', path: null, cls: 'op op-quiet' },
};

const OPS_BY_STATE = {
  pending: ['pause', 'done', 'cancel', 'delete'],
  waiting_quota: ['pause', 'done', 'cancel', 'delete'],
  resuming: ['pause', 'delete'],
  queued: ['view'],
  running: ['pause', 'delete'],
  done: ['view', 'delete'],
  paused: ['resume', 'done', 'cancel', 'delete'],
  failed: ['retry', 'view', 'cancel', 'delete'],
  blocked_account: ['retry', 'cancel', 'delete'],
  blocked_cap: ['retry', 'cancel', 'delete'],
};

/* 点击后立刻生效的本地状态 */
const OP_NEXT_STATE = { pause: 'paused', resume: 'pending', done: 'done', retry: 'pending' };

/* ── 状态 ─────────────────────────────────────────────────── */

const S = {
  health: null,
  quota: null,
  quotaAt: 0,
  tasks: [],
  taskSig: null,
  query: '',
  busy: new Set(),
  details: new Set(),

  candidates: [],
  candSig: null,

  events: [],
  eventIds: new Set(),
  levels: new Set(LEVELS),
  logsOpen: false,
  follow: true,

  sse: 'off',
  drawerOpen: false,
  quotaBusy: false,
};

/* ── 基础工具 ─────────────────────────────────────────────── */

const pad2 = (n) => String(n).padStart(2, '0');

function maskEmail(s) {
  // 截图/投屏时别把邮箱直接摆出来：h***n@gmail.com
  const t = String(s || '');
  const at = t.indexOf('@');
  if (at <= 1) return t;
  const name = t.slice(0, at);
  return name[0] + '***' + name[name.length - 1] + t.slice(at);
}

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined && text !== null) n.textContent = String(text);
  return n;
}

function num(v) {
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/** 只接受标量文本，避免把对象塞进界面 */
function str(v) {
  if (v === null || v === undefined) return '';
  if (typeof v === 'string') return v;
  if (typeof v === 'number' || typeof v === 'boolean') return String(v);
  return '';
}

const timeFmt = new Intl.DateTimeFormat('zh-CN', {
  hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
});
const dateTimeFmt = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
});

function fmtClock(tsSec) {
  const t = num(tsSec);
  if (!t) return '--:--:--';
  const d = new Date(t * 1000);
  return Number.isNaN(d.getTime()) ? '--:--:--' : timeFmt.format(d);
}

function fmtDateTime(tsSec) {
  const t = num(tsSec);
  if (!t) return '—';
  const d = new Date(t * 1000);
  return Number.isNaN(d.getTime()) ? '—' : dateTimeFmt.format(d);
}

/** 剩余毫秒 → 6d20h / 1h34m / 3m05s */
function fmtCountdown(ms) {
  if (!Number.isFinite(ms)) return '—';
  if (ms <= 0) return '现在';
  const total = Math.floor(ms / 1000);
  const d = Math.floor(total / 86400);
  const h = Math.floor((total % 86400) / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (d > 0) return `${d}d${pad2(h)}h`;
  if (h > 0) return `${h}h${pad2(m)}m`;
  if (m > 0) return `${m}m${pad2(s)}s`;
  return `${s}s`;
}

function fmtAgo(tsSec) {
  const t = num(tsSec);
  if (t === null) return '—';
  const diff = Date.now() / 1000 - t;
  if (diff < 5) return '刚刚';
  if (diff < 60) return `${Math.floor(diff)} 秒前`;
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  return `${Math.floor(diff / 86400)} 天前`;
}

function fmtDuration(sec) {
  const s = num(sec);
  if (s === null) return '—';
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${pad2(m)}m`;
  if (m > 0) return `${m}m ${pad2(Math.floor(s % 60))}s`;
  return `${Math.floor(s % 60)}s`;
}

/** 秒数 → 5h / 7d / 30m */
function fmtWindow(sec) {
  const s = num(sec);
  if (!s) return '—';
  if (s % 86400 === 0) return `${s / 86400}d`;
  if (s % 3600 === 0) return `${s / 3600}h`;
  if (s % 60 === 0) return `${s / 60}m`;
  return `${s}s`;
}

function fmtPct(v) {
  const n = num(v);
  if (n === null) return '—';
  return `${n >= 10 ? Math.round(n) : Math.round(n * 10) / 10}%`;
}

function tailId(id) {
  const s = str(id);
  if (!s) return '—';
  return s.length <= 10 ? s : `…${s.slice(-6)}`;
}

function planLabel(p) {
  const map = { plus: 'Plus', pro: 'Pro', team: 'Team', enterprise: 'Enterprise', free: 'Free' };
  const k = str(p).toLowerCase();
  return map[k] || str(p) || '—';
}

/* 倒计时统一挂在 data-deadline 上，每秒本地推算 */
function setDeadline(node, deadlineMs) {
  if (!node) return;
  if (!Number.isFinite(deadlineMs)) {
    delete node.dataset.deadline;
    node.textContent = '—';
    node.classList.remove('is-due');
    return;
  }
  node.dataset.deadline = String(Math.round(deadlineMs));
  tickNode(node);
}

function clearDeadline(node) {
  if (!node) return;
  delete node.dataset.deadline;
  node.textContent = '—';
  node.classList.remove('is-due');
}

function tickNode(node) {
  const d = Number(node.dataset.deadline);
  if (!Number.isFinite(d)) return;
  const left = d - Date.now();
  const suffix = left > 0 ? str(node.dataset.suffix) : '';
  node.textContent = fmtCountdown(left) + suffix;
  node.classList.toggle('is-due', left <= 0);
}

function tickAll() {
  document.querySelectorAll('[data-deadline]').forEach(tickNode);
}

/* ── Toast ────────────────────────────────────────────────── */

function toast(text, kind = 'ok', ms = 2600) {
  const box = $('toasts');
  if (!box) return;
  const t = el('div', `toast${kind === 'err' ? ' is-err' : kind === 'warn' ? ' is-warn' : ''}`);
  t.append(el('span', 'tdot'), el('span', 'ttext', text));
  box.append(t);
  while (box.children.length > 4) box.firstElementChild.remove();
  setTimeout(() => {
    t.classList.add('is-out');
    setTimeout(() => t.remove(), 220);
  }, ms);
}

async function copyText(text) {
  const value = str(text);
  if (!value) return;
  try {
    await navigator.clipboard.writeText(value);
    toast('会话 ID 已复制');
  } catch {
    // 降级：非安全上下文 / 权限受限
    const ta = document.createElement('textarea');
    ta.value = value;
    ta.setAttribute('readonly', '');
    ta.style.cssText = 'position:fixed;top:-1000px;opacity:0';
    document.body.append(ta);
    ta.select();
    try {
      document.execCommand('copy');
      toast('会话 ID 已复制');
    } catch {
      toast('复制失败，请手动复制', 'err');
    }
    ta.remove();
  }
}

/* ── API ──────────────────────────────────────────────────── */

async function apiGet(path, retried = false) {
  // 守护进程刚重启/正在写库时偶尔会失败一次，静默重试一次再报错
  try {
    const res = await fetch(path, { headers: { Accept: 'application/json' }, cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch (err) {
    if (!retried) {
      await new Promise((r) => setTimeout(r, 700));
      return apiGet(path, true);
    }
    throw err;
  }
}

async function apiPost(path, body) {
  // 本地控制台的写操作需要这个头：跨站页面无法伪造，挡 CSRF
  const init = {
    method: 'POST',
    headers: { Accept: 'application/json', 'X-CodexAutoPilot': '1' },
  };
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const res = await fetch(path, init);
  let data = null;
  try {
    data = await res.json();
  } catch {
    throw new Error(`HTTP ${res.status}`);
  }
  if (!res.ok || data?.ok === false) throw new Error(str(data?.error) || `HTTP ${res.status}`);
  return data;
}

/* ── 顶部 / 守护进程 ──────────────────────────────────────── */

function renderHeader() {
  const h = S.health;
  const q = S.quota;
  const pill = $('run-pill');
  const stateEl = $('run-state');
  const toggle = $('btn-toggle');

  if (!h) {
    pill.className = 'run-pill is-off';
    stateEl.textContent = '未连接';
    toggle.textContent = '启动';
    toggle.className = 'btn btn-primary';
  } else {
    const enabled = h.enabled === true;
    const dry = h.dry_run === true;
    pill.className = `run-pill ${enabled ? (dry ? 'is-dry' : 'is-on') : 'is-off'}`;
    stateEl.textContent = enabled ? (dry ? '试运行中' : '守护中') : '已停止';
    toggle.textContent = enabled ? '停止' : '启动';
    toggle.className = enabled ? 'btn btn-danger' : 'btn btn-primary';
    toggle.title = enabled ? '停止守护进程（POST /api/control → stop）' : '启动守护进程（POST /api/control → start）';
  }

  const qt = $('quota-time');
  if (!q) {
    qt.className = 'quota-time';
    qt.textContent = '额度未刷新';
    qt.title = '尚未拉到额度数据';
  } else {
    qt.className = `quota-time${q.stale ? ' is-stale' : ''}`;
    qt.textContent = `额度 ${fmtClock(q.fetched_at)} 更新`;
    qt.title = `${fmtDateTime(q.fetched_at)} 刷新${q.stale ? ' · 数据已过期' : ''}`;
  }
}

function renderDaemon() {
  const h = S.health;
  const q = S.quota;
  const autoImport = $('auto-import');
  if (!S.busy.has('auto-import')) {
    autoImport.disabled = !h;
    autoImport.checked = h?.config?.auto_import === true;
  }

  if (!h) {
    $('daemon-pid').textContent = 'PID —';
    $('daemon-mode').textContent = '未连接';
    $('daemon-uptime').textContent = '—';
    $('daemon-account').textContent = '—';
    $('daemon-plan').textContent = '—';
    $('info-version').textContent = '—';
    $('info-account').textContent = '—';
    $('info-cli').textContent = '—';
    return;
  }

  const enabled = h.enabled === true;
  const dry = h.dry_run === true;
  $('daemon-pid').textContent = h.pid ? `PID ${h.pid}` : 'PID —';
  $('daemon-mode').textContent = enabled ? (dry ? '试运行' : '正式执行') : '已停止';
  $('daemon-uptime').textContent = fmtDuration(h.uptime_s);
  const acct = maskEmail(str(h.email)) || str(h.account_id);
  $('daemon-account').textContent = acct || '—';
  $('daemon-account').title = acct ? `账号 ${acct}` : '账号';
  $('daemon-plan').textContent = q?.plan_type ? planLabel(q.plan_type) : '—';

  $('info-version').textContent = h.version ? `v${h.version}` : '—';
  $('info-account').textContent = acct || '—';
  $('info-account').title = str(h.account_id) || acct;
  const cli = str(h.codex_bin) || str(h.codex_cli);
  $('info-cli').textContent = cli || '—';
  $('info-cli').title = cli;
}

/* ── 额度 ─────────────────────────────────────────────────── */

const RING_REF = {
  primary: {
    card: $('ring-primary-card'),
    wrap: $('ring-primary-wrap'),
    arc: $('ring-primary-arc'),
    value: $('ring-primary-value'),
    caption: $('ring-primary-caption'),
    win: $('ring-primary-window'),
    cd: $('ring-primary-countdown'),
    used: $('ring-primary-used'),
  },
  secondary: {
    card: $('ring-secondary-card'),
    wrap: $('ring-secondary-wrap'),
    arc: $('ring-secondary-arc'),
    value: $('ring-secondary-value'),
    caption: $('ring-secondary-caption'),
    win: $('ring-secondary-window'),
    cd: $('ring-secondary-countdown'),
    used: $('ring-secondary-used'),
  },
};

function quotaDeadline(win) {
  if (!win) return null;
  const now = Date.now();
  const abs = num(win.reset_at);
  // reset_at 明显在未来才采信，否则退回 reset_in_s + 本次拉取时刻
  if (abs !== null && abs * 1000 > now - 3_600_000) return abs * 1000;
  const rel = num(win.reset_in_s);
  if (rel !== null) return (S.quotaAt || now) + rel * 1000;
  return null;
}

function paintRing(key, win, blocking) {
  const r = RING_REF[key];
  if (!r) return;
  const title = key === 'primary' ? '5 小时窗口' : '每周窗口';
  r.card.classList.remove('is-warn', 'is-empty', 'is-unknown');

  if (!win) {
    r.card.classList.add('is-unknown');
    r.value.textContent = '—';
    r.caption.textContent = '无此窗口';
    r.used.textContent = '—';
    r.win.textContent = '—';
    r.arc.style.strokeDashoffset = String(RING_CIRC);
    clearDeadline(r.cd);
    r.wrap.setAttribute('aria-label', `${title}：该套餐没有此窗口`);
    return;
  }

  const used = num(win.used_percent);
  const remRaw = num(win.remaining_percent ?? win.remaining);
  const rem = remRaw !== null ? remRaw : used !== null ? Math.max(0, 100 - used) : null;
  const isEmpty = blocking && S.quota?.exhausted === true;

  if (isEmpty) r.card.classList.add('is-empty');
  else if (rem !== null && rem < 20) r.card.classList.add('is-warn');

  r.value.textContent = rem === null ? '—' : fmtPct(rem);
  r.caption.textContent = isEmpty ? '已耗尽' : '剩余';
  r.used.textContent = used === null ? '—' : fmtPct(used);
  r.win.textContent = fmtWindow(win.window_seconds);

  const pct = rem === null ? 0 : Math.min(100, Math.max(0, rem));
  r.arc.style.strokeDashoffset = String(RING_CIRC * (1 - pct / 100));

  setDeadline(r.cd, quotaDeadline(win));
  r.wrap.setAttribute(
    'aria-label',
    rem === null ? `${title}：剩余额度未知` : `${title}：剩余 ${fmtPct(rem)}${isEmpty ? '，已耗尽' : ''}`,
  );
}

function renderQuota() {
  const q = S.quota;
  const alert = $('quota-alert');
  const source = $('quota-source');

  if (!q) {
    paintRing('primary', null, false);
    paintRing('secondary', null, false);
    source.textContent = '—';
    alert.hidden = true;
    renderHeader();
    return;
  }

  const blocking = str(q.blocking_window);
  paintRing('primary', q.primary || null, blocking === 'primary');
  paintRing('secondary', q.secondary || null, blocking === 'secondary');

  const SOURCE_LABEL = { official: '官方数据', estimate: '估算', local_rollout: '本地记录', local: '本地记录' };
  const src = str(q.source);
  source.textContent = SOURCE_LABEL[src] || src || '未知来源';
  const who = maskEmail(str(q.email) || str(q.account?.email));
  source.title = `来源：${src || 'unknown'}${who ? ` · ${who}` : ''}`;

  if (q.exhausted) {
    const win = blocking === 'secondary' ? q.secondary : q.primary;
    alert.hidden = false;
    $('quota-alert-text').textContent = `${blocking === 'secondary' ? '每周' : '5 小时'}额度耗尽`;
    setDeadline($('quota-alert-count'), quotaDeadline(win));
  } else {
    alert.hidden = true;
    clearDeadline($('quota-alert-count'));
  }

  renderHeader();
  renderDaemon();
}

async function fetchQuota(silent = true) {
  try {
    S.quota = await apiGet('/api/quota');
    S.quotaAt = Date.now();
    renderQuota();
  } catch (e) {
    if (!silent) toast(`额度拉取失败：${e.message}`, 'err');
  }
}

/* ── 任务 ─────────────────────────────────────────────────── */

function cleanTitle(v) {
  let s = str(v).replace(/\s+/g, ' ').trim();
  s = s.replace(/^(Files mentioned by the user|Referenced files)[:：]\s*/i, '');
  s = s.replace(/^#+\s*/, '');
  return s;
}

/** 标题兜底：空 → 会话 + thread_id 前 8 位 */
function taskTitle(t) {
  const raw = cleanTitle(t.title);
  const tid = str(t.thread_id);
  const short = tid.slice(0, 8);
  if (raw && raw !== short) return raw;
  return short ? `会话 ${short}` : `任务 #${str(t.id) || '—'}`;
}

function nextAction(t) {
  const state = str(t.state) || 'pending';
  if (state === 'done') return { text: '无后续动作' };
  if (state === 'paused') return { text: '等待继续' };
  if (state === 'queued') return { text: '等待原会话处理' };
  if (state === 'running') return { text: '执行中…' };
  if (state === 'resuming') return { text: '恢复中…' };
  if (state === 'failed') return { text: '可重试' };
  if (state === 'blocked_account' || state === 'blocked_cap') return { text: '受阻，待手动' };

  const abs = num(t.next_action_at);
  const rel = num(t.wait_s);
  const deadline = abs && abs > 0 ? abs * 1000 : rel && rel > 0 ? Date.now() + rel * 1000 : null;
  if (deadline) return { deadline, prefix: state === 'waiting_quota' ? '恢复' : '下次' };
  const label = str(t.wait_label);
  if (label) return { text: label };
  return { text: '待调度' };
}

function buildDetails(t) {
  const box = el('dl', 'task-details');
  const rows = [
    ['目录', str(t.cwd) || '—'],
    ['尝试', `${num(t.attempts) ?? 0}/${num(t.max_rounds) ?? '∞'}`],
    ['上次', [str(t.last_executor), str(t.last_outcome)].filter(Boolean).join(' · ') || '—'],
    ['错误', str(t.last_error) || '—'],
    ['说明', str(t.note) || '—'],
  ];
  for (const [k, v] of rows) {
    box.append(el('dt', '', k), el('dd', '', v));
  }
  const ops = el('div', 'detail-ops');
  const copy = el('button', 'op op-quiet', '复制会话 ID');
  copy.type = 'button';
  copy.title = '复制完整 thread_id 到剪贴板';
  copy.addEventListener('click', () => copyText(str(t.thread_id)));
  ops.append(copy);
  box.append(ops);
  return box;
}

function taskCard(t) {
  const state = str(t.state) || 'pending';
  const id = num(t.id);
  const card = el('article', 'task');
  card.dataset.state = state;
  card.dataset.id = String(id ?? '');

  /* 1. 会话标题（一行截断，thread_id 只在 title 属性里） */
  const title = el('h3', 'task-title', taskTitle(t));
  const tip = [cleanTitle(t.title), str(t.thread_id), str(t.last_error) ? `错误：${str(t.last_error)}` : '']
    .filter(Boolean)
    .join('\n');
  if (tip) title.title = tip;
  card.append(title);

  /* 2. 下次动作 / 倒计时 */
  const next = el('div', 'task-next');
  const plan = nextAction(t);
  if (plan.deadline) {
    next.append(el('span', 'next-k', plan.prefix));
    const v = el('span', 'next-v', '—');
    v.dataset.suffix = ' 后';
    setDeadline(v, plan.deadline);
    next.append(v);
  } else {
    next.append(el('span', 'next-v is-static', plan.text));
  }
  card.append(next);

  /* 3. 状态徽章 */
  const badge = el('span', `badge state-${state}`, STATE_LABEL[state] || state);
  badge.title = `状态：${STATE_LABEL[state] || state}`;
  card.append(badge);

  /* 操作按钮 */
  const ops = el('div', 'task-ops');
  const list = OPS_BY_STATE[state] || [];
  for (const key of list) {
    const def = TASK_OPS[key];
    if (!def) continue;
    const btn = el('button', def.cls, def.label);
    btn.type = 'button';
    btn.title = def.path ? `${def.label}（POST /api/tasks/${id ?? '?'}/${def.path}）` : '展开详情';
    btn.addEventListener('click', () => doTaskOp(t, key, btn));
    ops.append(btn);
  }
  card.append(ops);

  if (S.details.has(id)) card.append(buildDetails(t));
  return card;
}

function renderTasks(force = false) {
  const all = S.tasks;
  const q = S.query;
  const list = q
    ? all.filter((t) => `${taskTitle(t)} ${str(t.thread_id)}`.toLowerCase().includes(q))
    : all;

  $('queue-count').textContent = String(all.length);
  $('task-search').hidden = all.length === 0;

  const empty = $('queue-empty');
  if (!list.length) {
    empty.hidden = false;
    const t = empty.querySelector('.empty-title');
    const h = empty.querySelector('.empty-hint');
    if (!all.length) {
      if (t) t.textContent = '队列空闲';
      if (h) h.textContent = '打开设置可以导入额度中断的会话，或开启自动导入。';
    } else {
      if (t) t.textContent = '没有匹配的会话';
      if (h) h.textContent = '换个关键词试试，按 Esc 清空搜索。';
    }
  } else {
    empty.hidden = true;
  }

  const sig = JSON.stringify(list.map((t) => [
    t.id, t.state, t.title, t.thread_id, t.attempts, t.max_rounds,
    t.next_action_at, t.wait_s, t.wait_label, t.last_error, t.updated_at,
    S.details.has(num(t.id)),
  ]));
  if (!force && sig === S.taskSig) return;
  S.taskSig = sig;

  const frag = document.createDocumentFragment();
  for (const t of list) frag.append(taskCard(t));
  $('task-list').replaceChildren(frag);
}

async function fetchTasks() {
  try {
    const data = await apiGet('/api/tasks');
    S.tasks = Array.isArray(data?.tasks) ? data.tasks : [];
    renderTasks();
    $('queue-updated').textContent = `同步于 ${timeFmt.format(new Date())}`;
  } catch {
    $('queue-updated').textContent = '同步失败';
    renderTasks();
  }
}

function optimistic(id, op) {
  const idx = S.tasks.findIndex((x) => num(x.id) === id);
  if (idx < 0) return;
  if (op === 'cancel') {
    S.tasks.splice(idx, 1);
    return;
  }
  const next = OP_NEXT_STATE[op];
  if (!next) return;
  S.tasks[idx] = { ...S.tasks[idx], state: next, next_action_at: 0, wait_s: 0, wait_label: null };
}

async function doTaskOp(t, op, btn) {
  if (op === 'view') {
    const id = num(t.id);
    if (S.details.has(id)) S.details.delete(id);
    else S.details.add(id);
    renderTasks(true);
    return;
  }

  const def = TASK_OPS[op];
  if (!def || !def.path) return;
  const id = num(t.id);
  if (id === null || S.busy.has(id)) return;

  if (op === 'cancel' && !window.confirm(`取消「${taskTitle(t)}」？该操作不可撤销。`)) return;
  if (op === 'delete' && !window.confirm(`从队列删除「${taskTitle(t)}」？\n只删这里的排队记录，Codex 里的会话不受影响。`)) return;

  S.busy.add(id);
  const backup = S.tasks.map((x) => ({ ...x }));
  optimistic(id, op);          // 乐观更新：先改本地状态
  S.details.delete(id);
  renderTasks(true);
  if (btn) btn.disabled = true;

  try {
    await apiPost(`/api/tasks/${encodeURIComponent(id)}/${def.path}`);
    if (op === 'delete') {
      S.tasks = S.tasks.filter((x) => num(x.id) !== id);
      renderTasks(true);
      toast('已删除');
      S.busy.delete(id);
      return;
    }
    toast(op === 'cancel' ? '已取消' : `已${def.label}`);
    await fetchTasks();
    if (op === 'retry' || op === 'done') fetchQuota();
  } catch (e) {
    S.tasks = backup;          // 失败回滚
    renderTasks(true);
    toast(`${def.label}失败：${e.message}`, 'err');
  } finally {
    S.busy.delete(id);
  }
}

/* ── 候选（设置抽屉） ─────────────────────────────────────── */

function candidateRow(c) {
  const row = el('div', 'cand');

  const main = el('div', 'cand-main');
  const title = el('div', 'cand-title', cleanTitle(c.title) || `会话 ${str(c.thread_id).slice(0, 8)}`);
  title.title = str(c.thread_id);
  main.append(title);

  const sub = el('div', 'cand-sub');
  sub.append(el('span', '', str(c.reason) || 'unknown'));
  const at = num(c.interrupted_at) ?? num(c.failed_at);
  sub.append(el('span', '', at ? `${fmtAgo(at)}中断` : '中断'));
  if (c.cwd) {
    const cwd = el('span', 'cand-cwd', str(c.cwd));
    cwd.title = str(c.cwd);
    sub.append(cwd);
  }
  main.append(sub);
  row.append(main);

  const btn = el('button', 'btn btn-xs', c.imported ? '已导入' : '导入');
  btn.type = 'button';
  btn.disabled = Boolean(c.imported);
  btn.title = c.imported ? '该会话已在队列中' : '把该会话加入队列';
  btn.addEventListener('click', () => importCandidates([str(c.thread_id)], btn));
  row.append(btn);

  return row;
}

function renderCandidates() {
  const list = S.candidates.filter((c) => !c.imported);
  $('candidates-empty').hidden = list.length > 0;
  $('btn-import-all').disabled = list.length === 0;
  $('candidates-hint').textContent = list.length
    ? `${list.length} 个会话等待导入`
    : '没有发现被额度中断且未纳管的会话';

  const count = $('settings-count');
  count.hidden = list.length === 0;
  count.textContent = String(list.length);

  const sig = JSON.stringify(list.map((c) => [c.thread_id, c.title, c.reason, c.imported, c.failed_at]));
  if (sig === S.candSig) return;
  S.candSig = sig;

  const frag = document.createDocumentFragment();
  for (const c of list) frag.append(candidateRow(c));
  $('candidate-list').replaceChildren(frag);
}

async function fetchDetect() {
  try {
    const data = await apiGet('/api/detect');
    S.candidates = Array.isArray(data?.candidates) ? data.candidates : [];
    renderCandidates();
  } catch {
    renderCandidates();
  }
}

async function importCandidates(ids, btn) {
  const threadIds = (ids || []).filter(Boolean);
  if (!threadIds.length) return;
  if (btn) btn.disabled = true;
  try {
    await apiPost('/api/detect/import', { thread_ids: threadIds });
    toast(`已导入 ${threadIds.length} 个会话`);
    await Promise.all([fetchDetect(), fetchTasks()]);
  } catch (e) {
    if (btn) btn.disabled = false;
    toast(`导入失败：${e.message}`, 'err');
  }
}

/* ── 事件日志（默认折叠，最近 12 条） ─────────────────────── */

function logRow(ev) {
  const level = LEVELS.includes(str(ev.level)) ? str(ev.level) : 'info';
  const li = el('li', `log-row lv-${level}`);
  li.append(el('span', 'log-time', fmtClock(ev.ts)));
  li.append(el('span', 'log-level', LEVEL_TAG[level]));

  const text = el('span', 'log-text');
  const kind = str(ev.kind);
  if (kind) text.append(el('span', 'log-kind', kind));
  text.append(el('span', 'log-msg', str(ev.message)));
  li.append(text);

  const meta = [];
  if (ev.task_id !== null && ev.task_id !== undefined) meta.push(`task #${str(ev.task_id)}`);
  if (ev.thread_id) meta.push(str(ev.thread_id));
  if (meta.length) li.title = meta.join(' · ');
  return li;
}

function levelOf(ev) {
  return LEVELS.includes(str(ev.level)) ? str(ev.level) : 'info';
}

function atBottom() {
  const list = $('log-list');
  return list.scrollTop + list.clientHeight >= list.scrollHeight - 18;
}

function renderLogs() {
  const list = $('log-list');
  const wasBottom = atBottom();
  const prevTop = list.scrollTop;

  const filtered = S.events.filter((ev) => S.levels.has(levelOf(ev)));
  const rows = S.logsOpen ? filtered : filtered.slice(-LOG_PREVIEW);

  const frag = document.createDocumentFragment();
  if (!rows.length) {
    frag.append(el('li', 'log-empty', S.events.length ? '当前筛选下没有事件' : '暂无事件'));
  } else {
    for (const ev of rows) frag.append(logRow(ev));
  }
  list.replaceChildren(frag);

  $('log-count').textContent = S.logsOpen
    ? `共 ${filtered.length} 条`
    : `最近 ${Math.min(filtered.length, LOG_PREVIEW)} 条`;

  if (S.logsOpen) {
    if (wasBottom || S.follow) {
      list.scrollTop = list.scrollHeight;
      S.follow = true;
    } else {
      list.scrollTop = prevTop;
    }
  }
}

function updateLevelCounts() {
  for (const lv of LEVELS) {
    const node = document.querySelector(`[data-count="${lv}"]`);
    if (node) node.textContent = String(S.events.filter((ev) => levelOf(ev) === lv).length);
  }
}

function mergeEvents(incoming) {
  let added = 0;
  for (const ev of incoming) {
    if (!ev || ev.id === null || ev.id === undefined) continue;
    const id = Number(ev.id);
    if (!Number.isFinite(id) || S.eventIds.has(id)) continue;
    S.eventIds.add(id);
    S.events.push(ev);
    added += 1;
  }
  if (!added) return 0;

  S.events.sort((a, b) => Number(a.id) - Number(b.id));
  if (S.events.length > EVENT_CAP) {
    S.events = S.events.slice(-EVENT_CAP);
    S.eventIds = new Set(S.events.map((e) => Number(e.id)));
  }
  return added;
}

function applyEvents(incoming) {
  if (!mergeEvents(incoming)) return;
  updateLevelCounts();
  renderLogs();
}

async function fetchEventsBacklog() {
  try {
    const lastId = S.events.length ? Number(S.events[S.events.length - 1].id) : 0;
    const data = await apiGet(`/api/events?after=${Number.isFinite(lastId) ? lastId : 0}&limit=200`);
    const list = Array.isArray(data?.events) ? data.events : [];
    if (mergeEvents(list)) {
      updateLevelCounts();
      renderLogs();
    }
  } catch {
    /* 静默，交给 15s 兜底轮询 */
  }
}

function toggleLogs(open) {
  const next = open === undefined ? !S.logsOpen : Boolean(open);
  S.logsOpen = next;
  $('logs-zone').classList.toggle('is-expanded', next);
  const btn = $('btn-logs-toggle');
  btn.textContent = next ? '收起' : '查看全部';
  btn.setAttribute('aria-expanded', String(next));
  if (next) S.follow = true;
  renderLogs();
  if (next) {
    const list = $('log-list');
    list.scrollTop = list.scrollHeight;
  }
}

function setSse(state) {
  S.sse = state;
  const box = $('log-live');
  const text = $('log-live-text');
  box.className = `live live-${state === 'on' ? 'on' : state === 'wait' ? 'wait' : 'off'}`;
  text.textContent = state === 'on' ? '实时' : state === 'wait' ? '重连中' : '离线';
}

let es = null;
let quotaFrameTimer = 0;

function connectSSE() {
  if (!('EventSource' in window)) {
    setSse('off');
    return;
  }
  try {
    es = new EventSource('/api/events/stream');
  } catch {
    setSse('off');
    return;
  }

  es.onopen = () => {
    setSse('on');
    fetchEventsBacklog();   // 重连后补齐断线期间的事件
  };

  es.onmessage = (msg) => {
    try {
      applyEvents([JSON.parse(msg.data)]);
    } catch {
      /* 忽略坏帧 */
    }
  };

  // 额度推送帧：只作为刷新信号，真正数据仍走 /api/quota
  es.addEventListener('quota', () => {
    clearTimeout(quotaFrameTimer);
    quotaFrameTimer = setTimeout(() => {
      fetchQuota();
      fetchHealth();
    }, 800);
  });

  es.onerror = () => {
    // EventSource 会自动重连，这里只反映可视状态
    setSse(es && es.readyState === 2 ? 'off' : 'wait');
  };
}

/* ── 抽屉 ─────────────────────────────────────────────────── */

function openDrawer() {
  if (S.drawerOpen) return;
  S.drawerOpen = true;
  $('drawer').classList.add('is-open');
  $('drawer').setAttribute('aria-hidden', 'false');
  $('drawer-backdrop').hidden = false;
  document.body.classList.add('drawer-open');
  fetchDetect();
  $('btn-drawer-close').focus();
}

function closeDrawer() {
  if (!S.drawerOpen) return;
  S.drawerOpen = false;
  $('drawer').classList.remove('is-open');
  $('drawer').setAttribute('aria-hidden', 'true');
  $('drawer-backdrop').hidden = true;
  document.body.classList.remove('drawer-open');
  $('btn-settings').focus();
}

/* ── 顶栏控制 ─────────────────────────────────────────────── */

async function refreshQuota() {
  if (S.quotaBusy) return;
  S.quotaBusy = true;
  const btn = $('btn-refresh');
  btn.disabled = true;
  try {
    await apiPost('/api/control', { action: 'refresh_quota' });
    await fetchQuota(false);
    toast('额度已刷新');
  } catch (e) {
    toast(`刷新失败：${e.message}`, 'err');
  } finally {
    S.quotaBusy = false;
    btn.disabled = false;
  }
}

async function toggleDaemon() {
  const btn = $('btn-toggle');
  const enabled = S.health?.enabled === true;
  btn.disabled = true;
  try {
    await apiPost('/api/control', { action: enabled ? 'stop' : 'start' });
    toast(enabled ? '守护已停止' : '守护已启动');
    await Promise.all([fetchHealth(), fetchTasks()]);
  } catch (e) {
    toast(`操作失败：${e.message}`, 'err');
  } finally {
    btn.disabled = false;
  }
}

async function fetchHealth() {
  try {
    S.health = await apiGet('/api/health');
  } catch {
    S.health = null;
  }
  renderHeader();
  renderDaemon();
}

function refreshAll() {
  return Promise.allSettled([fetchHealth(), fetchQuota(), fetchTasks(), fetchDetect()]);
}

/* ── 事件绑定 ─────────────────────────────────────────────── */

function bindUI() {
  $('auto-import').addEventListener('change', async (event) => {
    const input = event.currentTarget;
    S.busy.add('auto-import');
    input.disabled = true;
    try {
      const data = await apiPost('/api/control', { action: 'auto_import', enabled: input.checked });
      S.health = data.health;
    } catch (e) {
      toast(`自动导入设置失败：${e.message}`, 'err');
    } finally {
      S.busy.delete('auto-import');
      renderDaemon();
    }
  });
  $('btn-refresh').addEventListener('click', refreshQuota);
  $('btn-toggle').addEventListener('click', toggleDaemon);
  $('btn-settings').addEventListener('click', openDrawer);
  $('btn-drawer-close').addEventListener('click', closeDrawer);
  $('drawer-backdrop').addEventListener('click', closeDrawer);

  $('btn-import-all').addEventListener('click', (e) => {
    const ids = S.candidates.filter((c) => !c.imported).map((c) => str(c.thread_id));
    if (!ids.length) {
      toast('没有可导入的候选', 'warn');
      return;
    }
    importCandidates(ids, e.currentTarget);
  });

  $('btn-logs-toggle').addEventListener('click', () => toggleLogs());

  $('log-filters').addEventListener('click', (e) => {
    const btn = e.target.closest('.chip[data-level]');
    if (!btn) return;
    const lv = btn.dataset.level;
    if (S.levels.has(lv)) S.levels.delete(lv);
    else S.levels.add(lv);
    const on = S.levels.has(lv);
    btn.classList.toggle('is-on', on);
    btn.setAttribute('aria-pressed', String(on));
    renderLogs();
  });

  const list = $('log-list');
  list.addEventListener('scroll', () => {
    S.follow = atBottom();
  }, { passive: true });

  $('task-search').addEventListener('input', (e) => {
    S.query = e.target.value.trim().toLowerCase();
    renderTasks(true);
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (S.drawerOpen) {
        e.preventDefault();
        closeDrawer();
        return;
      }
      const search = $('task-search');
      if (document.activeElement === search && search.value) {
        search.value = '';
        S.query = '';
        renderTasks(true);
      }
      return;
    }
    if (e.metaKey || e.ctrlKey || e.altKey) return;

    const target = e.target;
    const typing = target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable);
    if (typing) return;

    if (e.key === '/') {
      const search = $('task-search');
      if (search && !search.hidden) {
        e.preventDefault();
        search.focus();
        search.select();
      }
    } else if (e.key === 'r' || e.key === 'R') {
      e.preventDefault();
      refreshAll();
    } else if (e.key === 's' || e.key === 'S') {
      e.preventDefault();
      openDrawer();
    }
  });

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') refreshAll();
  });
}

/* ── 轮询 & 启动 ──────────────────────────────────────────── */

function startPolling() {
  setInterval(tickAll, 1000);

  setInterval(() => {
    if (document.visibilityState === 'visible') fetchQuota();
  }, QUOTA_POLL_MS);

  setInterval(() => {
    if (document.visibilityState === 'visible') fetchTasks();
  }, TASK_POLL_MS);

  setInterval(() => {
    if (document.visibilityState === 'visible') fetchHealth();
  }, HEALTH_POLL_MS);

  setInterval(() => {
    if (document.visibilityState === 'visible') fetchDetect();
  }, DETECT_POLL_MS);

  // SSE 未连接时靠短轮询补事件，避免日志静默
  setInterval(() => {
    if (document.visibilityState === 'visible' && S.sse !== 'on') fetchEventsBacklog();
  }, SSE_FALLBACK_MS);
}

function boot() {
  for (const r of Object.values(RING_REF)) {
    r.arc.style.strokeDasharray = String(RING_CIRC);
    r.arc.style.strokeDashoffset = String(RING_CIRC);
  }

  bindUI();
  setSse('wait');
  renderHeader();
  renderDaemon();
  renderTasks(true);
  renderCandidates();
  renderLogs();
  tickAll();

  // 先接实时流，再补历史，顺序不能反
  connectSSE();
  fetchEventsBacklog();
  startPolling();

  refreshAll();
}

boot();
