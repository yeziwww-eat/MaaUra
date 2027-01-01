const {ElMessage, ElMessageBox} = ElementPlus;
const blocked = p => p.risk_level === 'forbidden';
const abnormal = s => ['needs_review', 'blocked_redline', 'failed', 'app_update_required'].includes(s);
const confirmAction = text => ElMessageBox.confirm(text, '操作确认', {
  type: 'warning', confirmButtonText: '确认', cancelButtonText: '取消'
}).then(() => true, () => false);

const STATUS_MAP = {
  success: '已完成', waiting: '等待中', skipped: '已跳过',
  app_update_required: '需要更新', maintenance: '维护中',
  recoverable: '重试中', needs_review: '待核对', blocked_redline: '红线拦停', failed: '执行失败'
};
const CATEGORIES = {base: '基础任务', idle: '挂机任务', daily: '每日任务', monthly: '每月任务'};
const ICONS = {
  ledger: ['M6 3h13v18H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Z', 'M4 19q0-2 2-2h13M8 3v14M11 8h5m-5 4h3'],
  overview: ['M4 5h7v6H4z', 'M13 5h7v4h-7z', 'M13 11h7v8h-7z', 'M4 13h7v6H4z'],
  tasks: ['M9 6h11M9 12h11M9 18h11', 'M4 6h1.5M4 12h1.5M4 18h1.5'],
  history: ['M12 7v5l3 2', 'M21 12a9 9 0 1 1-2.6-6.4'],
  settings: ['M12 8.5a3.5 3.5 0 1 0 0 7 3.5 3.5 0 0 0 0-7z', 'M19.4 15a1.6 1.6 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.6 1.6 0 0 0-1.8-.3 1.6 1.6 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.2a1.6 1.6 0 0 0-1-1.5 1.6 1.6 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.6 1.6 0 0 0 .3-1.8 1.6 1.6 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.2a1.6 1.6 0 0 0 1.5-1 1.6 1.6 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.6 1.6 0 0 0 1.8.3h.1a1.6 1.6 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.2a1.6 1.6 0 0 0 1 1.5 1.6 1.6 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.6 1.6 0 0 0-.3 1.8v.1a1.6 1.6 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.2a1.6 1.6 0 0 0-1.4 1z']
};

function fieldVisible(f, draft) {
  if (f.visible_when && !Object.entries(f.visible_when).every(([k, vals]) => vals.includes(draft[k]))) return false;
  if (!f.visible_nonempty) return true;
  const value = draft[f.visible_nonempty];
  return Array.isArray(value) ? value.length > 0 : Boolean(value);
}
function valid(f, value) {
  switch (f.type) {
    case 'bool': return typeof value === 'boolean';
    case 'int': return Number.isSafeInteger(value) && !(value < f.min || value > f.max);
    case 'select': return f.options.some(o => o.value === value);
    case 'multi_select': return Array.isArray(value) && new Set(value).size === value.length &&
      value.every(v => f.options.some(o => o.value === v));
    case 'str': return typeof value === 'string';
    default: return false;
  }
}

function elapsed(line) {
  const match = line?.match(/\btotal=(\d+(?:\.\d+)?)s/);
  return match ? `${Number(match[1]).toFixed(1)}s` : '—';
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
    dark: localStorage.getItem('theme') === 'dark',
    devMode: localStorage.getItem('dev_mode') === '1',
    reduceMotion: localStorage.getItem('reduce_motion') === '1',
    periods: {day:'今日', week:'近 7 天', month:'本月', all:'总计'}, period: 'day',
    metrics: {spent_tp:'消耗 TP (PT)', spent_rp:'消耗 RP', tp_runs: 'TP 消耗场次', rp_runs: 'RP 消耗场次', fans:'获得粉丝数'},
    assets: {gems:'宝石', gold:'金币', exp:'经验'}, summary: null, newer: false, ledgerRev: 0,
    locked: null, rolling: {}, delta: null, revealing: false, tier: 0, banner: '',
    device: null, direct: false, version: null, checking: false,
    regions: {tw:'TW · 繁中服', cn:'CN · 国服', jp:'JP · 日服'},
    notify: null, hookUrl: '', hookKey: '', clearUrl: false, clearKey: false,
    notifyLabels: {redline:'红线拦停', app_update:'客户端强更',
      maintenance:'维护与开服', race_degrade:'赛事与告警', key_finished:'关键任务完成'},
    online: false, busy: false, stopping: false, revision: 0, data: null, nowTick: Date.now(),
    originalDraft: null, conflict: false,
    drawer: false, selected: null, draft: {}, dialog: false, values: {}, limits: {tp: 200, rp: 20},
    logs: [], level: '', task: '', follow: true, historyTask: '', historyStatus: ''
  }),
  computed: {
    scheduler() { return this.data?.scheduler; },
    latest() { return this.data?.plugins.find(p => p.id === this.selected?.id); },
    stale() { return this.drawer && (this.conflict || JSON.stringify(this.latest?.settings) !== JSON.stringify(this.originalDraft)); },
    current() { return this.scheduler?.current_task_id; },
    occupied() { return !!(this.data?.lease || this.current); },
    currentNavLabel() { return this.navItems.find(x => x.key === this.page)?.label ?? ''; },
    visibleSchema() {
      return this.selected.settings_schema.filter(f =>
        (this.devMode || (!f.advanced && f.key !== 'dry_run')) && fieldVisible(f, this.draft));
    },
    statusDot() {
      if (!this.data) return 'muted';
      if (this.current) return 'run';
      return this.scheduler.running ? 'ok' : 'muted';
    },
    runSummary() {
      if (!this.data) return '等待连接';
      if (this.current) return `正在执行 ${this.label(this.current)}`;
      if (this.scheduler.stopping) return '正在停止，请重试暂停';
      return this.scheduler.running ? '运行中' : '已暂停';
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
        {key: 'tp', label: 'TP 体力', val: l.tp, max: l.tp_max, cls: 'mint',
          pct: l.tp == null ? 0 : Math.min(100, Math.round(l.tp / l.tp_max * 100)),
          eta: fullEta(l.tp, l.tp_max, 10)},
        {key: 'rp', label: 'RP 点数', val: l.rp, max: l.rp_max, cls: 'iris',
          pct: l.rp == null ? 0 : Math.min(100, Math.round(l.rp / l.rp_max * 100)),
          eta: fullEta(l.rp, l.rp_max, 120)}
      ];
    },
    pending() {
      return this.data.plugins.filter(p => p.id !== this.current && p.settings.enabled && !blocked(p) &&
        !abnormal(p.state.last_status));
    },
    queue() {
      return this.pending.filter(p => p.verified && (!p.state.next_run || Date.parse(p.state.next_run) <= this.nowTick));
    },
    waiting() {
      return this.pending.filter(p => Date.parse(p.state.next_run) > this.nowTick)
        .sort((a, b) => Date.parse(a.state.next_run) - Date.parse(b.state.next_run));
    },
    taskGroups() {
      return Object.entries(CATEGORIES).map(([category, title]) => ({
        category, title, items: this.data.plugins.filter(p => p.category === category)
      })).filter(g => g.items.length);
    },
    filteredRuns() {
      return this.data.recent_runs.filter(r =>
        (!this.historyTask || r.task_id === this.historyTask) &&
        (!this.historyStatus || r.status === this.historyStatus)
      );
    },
    visibleLogs() {
      return this.logs.filter(l => this.devMode || (l.kind !== 'dev' && l.level !== 'DEBUG' &&
        !/\[perf\]|full_ocr=|tpl_hits=|roi_ocr=/.test(l.message)));
    },
    logLevels() { return [...new Set(this.visibleLogs.map(x => x.level).filter(Boolean))]; },
    filteredLogs() {
      return this.visibleLogs.filter(l =>
        (!this.level || l.level === this.level) && (!this.task || l.task_id === this.task));
    }
  },
  watch: {
    devMode(v) {
      if (!v && this.level === 'DEBUG') this.level = '';
      localStorage.setItem('dev_mode', v ? '1' : '0');
    },
    reduceMotion(v) { localStorage.setItem('reduce_motion', v ? '1' : '0'); },
    page(v) {
      if (v === 'overview') this.scroll();
      if (v === 'ledger') this.loadStats(); else this.leaveLedger();
      if (v === 'settings' && !this.device) this.loadSystem();
    },
    dark: {immediate: true, handler(v) {
      document.documentElement.dataset.theme = v ? 'dark' : 'light';
      localStorage.setItem('theme', v ? 'dark' : 'light');
    }},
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
    });
  },
  beforeUnmount() {
    this.leaveLedger();
    clearInterval(this._timer); clearInterval(this._syncTimer);
    document.removeEventListener('visibilitychange', this._onWake);
    window.removeEventListener('focus', this._onWake);
    this._events?.close();
  },
  methods: {
    fieldTip(f) {
      if (f.help || f.hint) return f.help || f.hint;
      if (f.key.endsWith('_limit_policy')) return '达到上限后的处理方式，请确认是否涉及不可撤销的操作。';
      if (f.key === 'dry_run') return '关闭试运行后，任务可能实际消耗资源。';
      if (f.key === 'allow_paid') return '此选项不能解除宝石和抽卡禁令。';
    },
    downloadConfig() { MaaApi.downloadConfig().catch(e => ElMessage.error(e.message)); },
    async importFile(event) {
      const payload = await MaaApi.readConfigFile(event.target).catch(e => { ElMessage.error(e.message); });
      if (!payload || !await confirmAction('导入将覆盖对应的调度偏好和任务设置，确认继续？')) return;
      this.submit(() => MaaApi.importConfig(payload), '配置已导入');
    },
    downloadDiagnostics() { window.location.assign(MaaApi.diagnosticsBundleUrl()); },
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
      try { this.checking = true; this.version = await MaaApi.checkUpdate(); }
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
    blocked, elapsed,
    label(id) { return this.data?.plugins.find(p => p.id === id)?.label ?? id; },
    statusLabel(s) { return STATUS_MAP[s] ?? (s || '待运行'); },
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
    dismiss(a) { return this.submit(() => MaaApi.dismiss(a.id), '告警已清除'); },
    async submit(action, message = '已更新', flag = 'busy') {
      if (this[flag]) return;
      this[flag] = true;
      try { if ((await action())?.stopping) ElMessage.warning('正在停止，请稍后重试关闭'); else ElMessage.success(message); }
      catch (error) { ElMessage.error(error.message); }
      finally { await this.refresh(); this[flag] = false; }
    },
    async cancel() {
      try { ElMessage.info((await MaaApi.cancel()).cancelled ? '已请求停止当前任务' : '当前无运行任务'); }
      catch (error) { ElMessage.error(error.message); }
      await this.refresh();
    },
    schedule(patch) {
      if ('poll_interval_s' in patch && !Number.isInteger(patch.poll_interval_s)) return ElMessage.error('请输入整数秒');
      if (patch.enabled === false) return this.submit(() => MaaApi.updateScheduler(patch), '已停止调度', 'stopping');
      return this.submit(() => MaaApi.updateScheduler(patch));
    },
    openCalibrate() { this.values = {}; this.dialog = true; },
    calibrate() {
      const patch = Object.fromEntries(Object.entries(this.values).filter(([, v]) => v != null));
      if (!Object.keys(patch).length) return ElMessage.error('至少填写一项数值');
      this.submit(async () => { await MaaApi.calibrate(patch); this.dialog = false; });
    },
    edit(p) {
      this.selected = p;
      this.originalDraft = JSON.parse(JSON.stringify(p.settings));
      this.draft = JSON.parse(JSON.stringify(p.settings));
      this.conflict = false;
      this.drawer = true;
    },
    toggle(p, enabled) {
      if (!blocked(p)) this.submit(() => MaaApi.saveTaskSettings(p.id, {...p.settings, enabled, expected_settings: p.settings}));
    },
    async applyTask(p, save, run) {
      if (blocked(p) || (run && this.occupied)) return;
      const settings = {...this.draft};
      if (save && this.stale) return ElMessage.error('配置已被后台更新，请同步最新配置');
      if (save) settings.expected_settings = this.originalDraft;
      const bad = save && p.settings_schema.find(f => {
        if (valid(f, settings[f.key])) return false;
        // 切换条件时可能留下未填完的输入，隐藏后只保留已保存的合法值。
        if (fieldVisible(f, this.draft) || !valid(f, p.settings[f.key])) return true;
        settings[f.key] = p.settings[f.key];
        return false;
      });
      if (bad) return ElMessage.error(`${bad.label}：${settings[bad.key]} 不符合要求`);
      if (run && !p.verified && !await confirmAction(`「${p.label}」尚未完成实机验证，确认授权本次手动运行？`)) return;
      this.submit(async () => {
        if (save) {
          try { await MaaApi.saveTaskSettings(p.id, settings); }
          catch (error) {
            if (error.message === '配置已被后台更新，请刷新后重试' && this.selected === p) this.conflict = true;
            throw error;
          }
          if (this.selected === p) this.drawer = false;
        }
        if (run) await MaaApi.runTask(p.id, !p.verified);
      });
    }
  }
}).use(ElementPlus).mount('#app');
