const {ElMessage, ElMessageBox} = ElementPlus;
const blocked = p => p.risk_level === 'forbidden';
const abnormal = s => ['needs_review', 'blocked_redline', 'failed'].includes(s);
const confirmAction = text => ElMessageBox.confirm(text, '操作确认', {
  type: 'warning', confirmButtonText: '确认', cancelButtonText: '取消'
}).then(() => true, () => false);

const STATUS_MAP = {
  success: '已完成', waiting: '等待中', skipped: '已跳过',
  recoverable: '重试中', needs_review: '待核对', blocked_redline: '红线拦停', failed: '执行失败'
};
const RISK_MAP = {
  read_only: '零消耗', free_energy: '常规体力/票', ask_before_spend: '需确认', forbidden: '禁止消耗'
};
const RECOVERY_MAP = {
  session_reenter: '重启续跑', transaction_verify: '重入核账', no_retry: '不自动重试'
};
const TIER_INFO = {
  core_safe: {title: '基础安全基线', desc: '零消耗幂等任务，系统进入降级模式后仍保持运行'},
  standard: {title: '挂机玩法编排', desc: '按资源与排期串行调度，崩溃后自动重启并接管实态'}
};
const ICONS = {
  ledger: ['M6 3h13v18H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Z', 'M4 19q0-2 2-2h13M8 3v14M11 8h5m-5 4h3'],
  overview: ['M4 5h7v6H4z', 'M13 5h7v4h-7z', 'M13 11h7v8h-7z', 'M4 13h7v6H4z'],
  tasks: ['M9 6h11M9 12h11M9 18h11', 'M4 6h1.5M4 12h1.5M4 18h1.5'],
  history: ['M12 7v5l3 2', 'M21 12a9 9 0 1 1-2.6-6.4'],
  settings: ['M12 8.5a3.5 3.5 0 1 0 0 7 3.5 3.5 0 0 0 0-7z', 'M19.4 15a1.6 1.6 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.6 1.6 0 0 0-1.8-.3 1.6 1.6 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.2a1.6 1.6 0 0 0-1-1.5 1.6 1.6 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.6 1.6 0 0 0 .3-1.8 1.6 1.6 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.2a1.6 1.6 0 0 0 1.5-1 1.6 1.6 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.6 1.6 0 0 0 1.8.3h.1a1.6 1.6 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.2a1.6 1.6 0 0 0 1 1.5 1.6 1.6 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.6 1.6 0 0 0-.3 1.8v.1a1.6 1.6 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.2a1.6 1.6 0 0 0-1.4 1z']
};

function valid(f, value) {
  switch (f.type) {
    case 'bool': return typeof value === 'boolean';
    case 'int': return Number.isSafeInteger(value) && !(value < f.min || value > f.max);
    case 'select': return f.options.some(o => o.value === value);
    case 'str': return typeof value === 'string';
    default: return false;
  }
}

function parsePerf(line) {
  if (!line) return {total: null, tpl: 0, roi: 0, full: 0};
  const pick = key => {
    const m = line.match(new RegExp(`\\b${key}=([0-9.]+)`));
    return m ? Number(m[1]) : 0;
  };
  const totalMatch = line.match(/\btotal=([0-9.]+)s/);
  return {
    total: totalMatch ? Number(totalMatch[1]) : null,
    tpl: pick('tpl_hits'), roi: pick('roi_ocr'), full: pick('full_ocr')
  };
}

function formatDuration(ms) {
  const mins = Math.round(Math.abs(ms) / 60000);
  if (mins < 1) return ms >= 0 ? '即将执行' : '刚刚';
  const h = Math.floor(mins / 60), m = mins % 60;
  const body = h ? (m ? `${h}h ${m}m` : `${h}h`) : `${m}m`;
  return ms >= 0 ? `${body}后` : `${body}前`;
}

Vue.createApp({
  data: () => ({
    navItems: [
      {key: 'overview', label: '总览'}, {key: 'ledger', label: '账本'}, {key: 'tasks', label: '任务编排'},
      {key: 'history', label: '执行记录'}, {key: 'settings', label: '系统设置'}
    ],
    icons: ICONS, statusMap: STATUS_MAP, page: 'overview',
    railOpen: localStorage.getItem('rail') !== '0',
    dark: localStorage.getItem('theme') === 'dark',
    devMode: localStorage.getItem('dev_mode') === '1',
    reduceMotion: localStorage.getItem('reduce_motion') === '1',
    periods: {day:'今日', week:'近 7 天', month:'本月', all:'总计'}, period: 'day',
    metrics: {spent_tp:'消耗 TP (PT)', spent_rp:'消耗 RP', tp_runs:'育成场次', rp_runs:'竞技场场次', fans:'获得粉丝数'},
    assets: {gems:'宝石', gold:'金币', exp:'经验'}, summary: null, newer: false, ledgerRev: 0,
    locked: null, rolling: {}, delta: null, revealing: false, tier: 0, banner: '',
    device: null, direct: false, version: null, checking: false,
    regions: {tw:'TW · 繁中服', cn:'CN · 国服', jp:'JP · 日服'},
    notify: null, hookUrl: '', hookKey: '', clearUrl: false, clearKey: false,
    notifyLabels: {redline:'红线拦停', degraded:'降级熔断', app_update:'客户端强更',
      maintenance:'维护与开服', race_degrade:'赛事与告警', key_finished:'关键任务完成'},
    online: false, busy: false, revision: 0, data: null, nowTick: Date.now(),
    drawer: false, selected: null, draft: {}, dialog: false, values: {}, limits: {tp: 200, rp: 20},
    logs: [], level: '', task: '', follow: true, historyTask: '', historyStatus: ''
  }),
  computed: {
    scheduler() { return this.data?.scheduler; },
    current() { return this.scheduler?.current_task_id; },
    occupied() { return !!(this.data?.lease || this.current); },
    currentNavLabel() { return this.navItems.find(x => x.key === this.page)?.label ?? ''; },
    enabledCount() { return this.data ? this.data.plugins.filter(p => p.settings.enabled !== false).length : 0; },
    verifiedCount() { return this.data ? this.data.plugins.filter(p => p.verified).length : 0; },
    abnormalCount() { return this.data ? this.data.plugins.filter(p => abnormal(p.state.last_status)).length : 0; },
    statusDot() {
      if (!this.data) return 'muted';
      if (this.scheduler.degraded) return 'danger';
      if (this.current) return 'run';
      return this.scheduler.running ? 'ok' : 'muted';
    },
    runSummary() {
      if (!this.data) return '等待连接';
      if (this.scheduler.degraded) return '安全降级中';
      if (this.current) return '任务执行中';
      if (this.scheduler.running) return '自动挂机中';
      return this.scheduler.enabled ? '已开启 · 待唤醒' : '调度已暂停';
    },
    topMeta() {
      if (!this.data) return 'CONNECTING';
      const tp = this.data.ledger.tp ?? '--', rp = this.data.ledger.rp ?? '--';
      return `TP ${tp}/${this.data.ledger.tp_max} · RP ${rp}/${this.data.ledger.rp_max}`;
    },
    meters() {
      if (!this.data) return [];
      const l = this.data.ledger;
      const fullEta = (val, max, perMin) => {
        if (val == null) return '未校准';
        if (val >= max) return '已满';
        return formatDuration((max - val) * perMin * 60000) + '满';
      };
      return [
        {key: 'tp', label: 'TP 育成体力', val: l.tp, max: l.tp_max, cls: 'mint',
          pct: l.tp == null ? 0 : Math.min(100, Math.round(l.tp / l.tp_max * 100)),
          eta: fullEta(l.tp, l.tp_max, 10)},
        {key: 'rp', label: 'RP 竞技点', val: l.rp, max: l.rp_max, cls: 'iris',
          pct: l.rp == null ? 0 : Math.min(100, Math.round(l.rp / l.rp_max * 100)),
          eta: fullEta(l.rp, l.rp_max, 120)}
      ];
    },
    queue() {
      if (!this.data) return [];
      return this.data.plugins.filter(p => p.settings.enabled !== false && p.verified && !blocked(p) &&
        (!this.scheduler.degraded || p.tier === 'core_safe') && p.state.next_run)
        .sort((a, b) => Date.parse(a.state.next_run) - Date.parse(b.state.next_run));
    },
    taskGroups() {
      if (!this.data) return [];
      return ['core_safe', 'standard'].map(tier => ({
        tier, ...TIER_INFO[tier], items: this.data.plugins.filter(p => p.tier === tier)
      })).filter(g => g.items.length);
    },
    parsedRuns() {
      return (this.data?.recent_runs || []).map(r => ({...r, perf: parsePerf(r.perf_line)}));
    },
    recentFive() { return this.parsedRuns.slice(0, 5); },
    filteredRuns() {
      return this.parsedRuns.filter(r =>
        (!this.historyTask || r.task_id === this.historyTask) &&
        (!this.historyStatus || r.status === this.historyStatus)
      );
    },
    runStats() {
      const today = new Date(this.nowTick);
      if (today.getHours() < 5) today.setDate(today.getDate() - 1);
      today.setHours(5, 0, 0, 0);
      const withPerf = this.parsedRuns.filter(r => r.perf.total != null &&
        (this.devMode || Date.parse(r.started_at) >= today.getTime())).slice(0, 12);
      if (!withPerf.length) return {count: 0, avgLabel: '—', zeroFullRate: '—', bars: []};
      const avg = withPerf.reduce((s, r) => s + r.perf.total, 0) / withPerf.length;
      const zeroFull = withPerf.filter(r => r.perf.full === 0).length;
      const maxT = Math.max(...withPerf.map(r => r.perf.total), 1);
      const bars = [...withPerf].reverse().map(r => ({
        h: Math.max(14, Math.round(r.perf.total / maxT * 100)),
        tone: this.devMode && r.perf.full > 0 ? 'warn' : (abnormal(r.status) ? 'danger' : 'ok'),
        tip: `${this.label(r.task_id)} · ${r.perf.total}s` + (this.devMode ? ` · 全屏OCR ${r.perf.full}` : '')
      }));
      return {
        count: withPerf.length, avgLabel: `${avg.toFixed(1)}s`,
        zeroFullRate: `${Math.round(zeroFull / withPerf.length * 100)}%`, bars
      };
    },
    logLevels() { return [...new Set(this.logs.map(x => x.level).filter(Boolean))]; },
    filteredLogs() {
      return this.logs.filter(l => (this.devMode || !/\[perf\]|full_ocr=|tpl_hits=|roi_ocr=/.test(l.message)) &&
        (!this.level || l.level === this.level) && (!this.task || l.task_id === this.task));
    }
  },
  watch: {
    devMode(v) { localStorage.setItem('dev_mode', v ? '1' : '0'); },
    reduceMotion(v) { localStorage.setItem('reduce_motion', v ? '1' : '0'); },
    page(v) {
      if (v === 'ledger') this.loadStats(); else this.leaveLedger();
      if (v === 'settings' && !this.device) this.loadSystem();
    },
    dark: {immediate: true, handler(v) {
      document.documentElement.dataset.theme = v ? 'dark' : 'light';
      localStorage.setItem('theme', v ? 'dark' : 'light');
    }},
    railOpen(v) { localStorage.setItem('rail', v ? '1' : '0'); if (v) this.scroll(); },
    filteredLogs: 'scroll', follow: 'scroll'
  },
  mounted() {
    MaaApi.fetchNotify().then(cfg => { this.notify = cfg; }).catch(e => ElMessage.error(e.message));
    this.refresh();
    this._timer = setInterval(() => { this.nowTick = Date.now(); }, 30000);
    let lastWake = 0;
    this._onWake = () => {
      if (document.visibilityState === 'hidden' || Date.now() - lastWake < 2000) return;
      lastWake = this.nowTick = Date.now(); this.refresh();
    };
    document.addEventListener('visibilitychange', this._onWake);
    window.addEventListener('focus', this._onWake);
    this._syncTimer = setInterval(this._onWake, 60000);
    this._events = MaaApi.connectEvents(this.refresh, this.connect, entry => {
      this.logs.push(entry);
      if (this.logs.length > 200) this.logs.shift();
    }, message => ElMessage.error(message));
  },
  beforeUnmount() {
    this.leaveLedger();
    clearInterval(this._timer); clearInterval(this._syncTimer);
    document.removeEventListener('visibilitychange', this._onWake);
    window.removeEventListener('focus', this._onWake);
    this._events?.close();
  },
  methods: {
    loadSystem() {
      MaaApi.fetchDevice().then(cfg => {
        this.direct = !!cfg?.adb_address;
        this.device = cfg ?? {schema_version:1, region:'tw', adb_executable:'', instance_index:0};
      }).catch(e => ElMessage.error(e.message));
      MaaApi.updaterStatus().then(status => { this.version = status; }).catch(e => ElMessage.error(e.message));
    },
    saveDevice() {
      const cfg = {...this.device};
      if (this.direct) { cfg.mumu_manager_executable = null; cfg.instance_index = 0; }
      else cfg.adb_address = null;
      this.submit(async () => { this.device = await MaaApi.saveDevice(cfg); }, '设备配置已保存，请重启程序');
    },
    async checkUpdate() {
      this.checking = true;
      try { this.version = await MaaApi.checkUpdate(); }
      catch (error) { ElMessage.error(error.message); }
      finally { this.checking = false; }
    },
    saveNotify() {
      const {desktop_enabled, webhook_enabled, webhook_type, events} = this.notify;
      this.submit(async () => {
        this.notify = await MaaApi.saveNotify({desktop_enabled, webhook_enabled, webhook_type, events,
          webhook_url: this.clearUrl ? '' : this.hookUrl || null,
          webhook_secret: this.clearKey ? '' : this.hookKey || null});
        this.hookUrl = this.hookKey = '';
        this.clearUrl = this.clearKey = false;
      }, '通知配置已保存');
    },
    testNotify() {
      this.submit(async () => {
        const {ok, desktop, webhook} = await MaaApi.testNotify();
        const status = r => r.sent ? '已发送' : r.error || '未启用';
        if (!ok) throw new Error(`桌面：${status(desktop)}；Webhook：${status(webhook)}`);
      }, '测试通知已发送');
    },
    number(n) { return n == null ? '—' : n.toLocaleString('en-US'); },
    change(n) { return n === 0 ? '无变化' : (n > 0 ? '+' : '') + this.number(n); },
    changeTone(n) { return n > 0 ? 'gain' : n < 0 ? 'loss' : 'dim'; },
    async loadStats(period = this.period) {
      const rev = ++this.ledgerRev;
      if (period !== this.period) this.summary = null;
      this.period = period;
      try {
        const stats = await MaaApi.fetchLedgerStats(period);
        if (rev !== this.ledgerRev) return;
        this.summary = stats.summary;
        this.newer = stats.has_newer_observation;
        // SSE 和周期切换只更新统计，停驻资产仅在进页时初始化。
        if (!this.locked) this.locked = stats.locked;
      } catch (error) { if (rev === this.ledgerRev) ElMessage.error(error.message); }
    },
    leaveLedger() {
      ++this.ledgerRev;
      this._slots?.forEach(slot => slot.cancel());
      this._celebration?.cancel();
      this.rolling = {}; this.newer = false;
      this.locked = this.summary = this.delta = null;
      if (this._slots) this.revealing = false;
      this._slots = null;
    },
    async reveal() {
      if (this.revealing || !this.locked) return;
      const initial = this.locked;
      this._celebration?.cancel();
      this._slots = null;
      this.revealing = true;
      this.delta = null;
      try {
        const result = await MaaApi.revealLedger();
        if (initial !== this.locked) {
          this.revealing = false;
          if (this.page === 'ledger') { this.locked = null; this.loadStats(); }
          return;
        }
        this.newer = false;
        this.loadStats();
        this.spin(result);
      } catch (error) { this.revealing = false; ElMessage.error(error.message); }
    },
    spin({before, after, delta, gem_tier, revealed_at}) {
      const keys = Object.keys(this.assets), reduced = this.reduceMotion;
      let remaining = keys.length;
      this._slots = keys.map((key, i) => MaaLedgerFx.animateSlots(before[key], after[key], (text, done) => {
        this.rolling[key] = text;
        if (!done || --remaining) return;
        this.locked = {...after, revealed_at};
        this.rolling = {}; this.revealing = false; this.delta = delta;
        if (gem_tier < 1) return;
        this.tier = gem_tier;
        this._celebration = MaaLedgerFx.playGemCelebration(this.$refs.fx, gem_tier, delta.gems, {
          reduced, origin: this.$refs.assets.querySelector('.gems'), onEnd: () => { this.tier = 0; this.banner = ''; }
        });
        this.banner = this._celebration.banner;
      }, {duration: 1250 + 180 * i, reduced}));
    },
    blocked, abnormal,
    label(id) { return this.data?.plugins.find(p => p.id === id)?.label ?? id; },
    tierName(t) { return TIER_INFO[t]?.title ?? t; },
    statusLabel(s) { return STATUS_MAP[s] ?? (s || '待运行'); },
    riskLabel(r) { return RISK_MAP[r] ?? r; },
    recoveryLabel(m) { return RECOVERY_MAP[m] ?? m; },
    alertLabel(lv) { return {error: '异常告警', warning: '运行提醒', info: '状态通知'}[String(lv).toLowerCase()] ?? '提醒'; },
    alertTone(lv) { return String(lv).toLowerCase() === 'error' ? 'danger' : 'warn'; },
    statusTone(s) {
      if (abnormal(s)) return 'danger';
      if (s === 'success') return 'ok';
      if (s === 'waiting' || s === 'recoverable') return 'run';
      return 'muted';
    },
    perfTone(line) { return /\bfull_ocr=0*[1-9]\d*/.test(line) ? 'warn' : 'ok'; },
    shortTime(ts) {
      if (!ts) return '—';
      const d = new Date(ts), p = n => String(n).padStart(2, '0');
      const today = new Date(this.nowTick);
      const sameDay = d.getFullYear() === today.getFullYear() && d.getMonth() === today.getMonth() && d.getDate() === today.getDate();
      const hm = `${p(d.getHours())}:${p(d.getMinutes())}`;
      return sameDay ? `今日 ${hm}` : `${p(d.getMonth() + 1)}-${p(d.getDate())} ${hm}`;
    },
    clockOnly(ts) {
      if (!ts) return '--:--:--';
      const d = new Date(ts), p = n => String(n).padStart(2, '0');
      return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
    },
    relTime(ts) { return ts ? formatDuration(Date.parse(ts) - this.nowTick) : '未排期'; },
    connect(online) { this.online = online; if (online) { this.logs = []; this.refresh(); } },
    scroll() {
      this.$nextTick(() => {
        const box = this.$refs.terminal;
        if (box && this.follow) box.scrollTop = box.scrollHeight;
      });
    },
    async refresh() {
      const rev = ++this.revision;
      try {
        const next = await MaaApi.fetchState();
        if (rev !== this.revision) return;
        this.data = next;
        if (this.page === 'ledger') this.loadStats();
      } catch (error) { ElMessage.error(error.message); }
    },
    probeMaintenance() { return this.submit(() => MaaApi.probeMaintenance(true), '已发起官服状态重探'); },
    async submit(action, message = '已更新') {
      if (this.busy) return;
      this.busy = true;
      try { if ((await action())?.stopping) ElMessage.warning('正在停止，请稍后重试关闭'); else ElMessage.success(message); }
      catch (error) { ElMessage.error(error.message); }
      finally { await this.refresh(); this.busy = false; }
    },
    async cancel() {
      try { ElMessage.info((await MaaApi.cancel()).cancelled ? '已请求停止当前任务' : '当前无运行任务'); }
      catch (error) { ElMessage.error(error.message); }
      await this.refresh();
    },
    async reset(p) {
      if (await confirmAction(`确认已核查「${p.label}」异常并恢复自动排期？`)) this.submit(() => MaaApi.reset(p.id));
    },
    clearDegraded() { this.submit(MaaApi.clearDegraded); },
    dismiss(id) { this.submit(() => MaaApi.dismiss(id)); },
    schedule(patch) {
      if ('poll_interval_s' in patch && !Number.isInteger(patch.poll_interval_s)) return ElMessage.error('请输入整数秒');
      this.submit(() => MaaApi.updateScheduler(patch), patch.enabled === false ? '已停止调度' : '已更新');
    },
    openCalibrate() { this.values = {}; this.dialog = true; },
    calibrate() {
      const patch = Object.fromEntries(Object.entries(this.values).filter(([, v]) => v != null));
      if (!Object.keys(patch).length) return ElMessage.error('至少填写一项数值');
      this.submit(async () => { await MaaApi.calibrate(patch); this.dialog = false; });
    },
    edit(p) { this.selected = p; this.draft = {...p.settings}; this.drawer = true; },
    toggle(p, enabled) {
      if (!blocked(p)) this.submit(() => MaaApi.saveTaskSettings(p.id, {...p.settings, enabled}));
    },
    async applyTask(p, save, run) {
      if (blocked(p) || (run && this.occupied)) return;
      const settings = {...this.draft};
      const bad = save && p.settings_schema.find(f => !valid(f, settings[f.key]));
      if (bad) return ElMessage.error(`${bad.label}：${settings[bad.key]} 不符合要求`);
      if (run && !p.verified && !await confirmAction(`「${p.label}」尚未完成实机验证，确认授权本次手动运行？`)) return;
      this.submit(async () => {
        if (save) { await MaaApi.saveTaskSettings(p.id, settings); this.drawer = false; }
        if (run) await MaaApi.runTask(p.id, !p.verified);
      });
    }
  }
}).use(ElementPlus).mount('#app');
