const {ElMessage, ElMessageBox} = ElementPlus;
const blocked = p => p.risk_level === 'forbidden';
const abnormal = status => ['needs_review', 'blocked_redline', 'failed'].includes(status);
const confirmAction = text => ElMessageBox.confirm(text, '操作确认', {
  type: 'warning', confirmButtonText: '确认', cancelButtonText: '取消'
}).then(() => true, () => false);

function valid(f, value) {
  switch (f.type) {
    case 'bool': return typeof value === 'boolean';
    case 'int': return Number.isSafeInteger(value) && !(value < f.min || value > f.max);
    case 'select': return f.options.some(o => o.value === value);
    case 'str': return typeof value === 'string';
    default: return false;
  }
}

Vue.createApp({
  data: () => ({
    pages: {overview: '总览', tasks: '任务编排', logs: '实时日志', history: '执行记录', settings: '系统设置'},
    tiers: {core_safe: '安全基线', standard: '常规玩法'}, page: 'overview',
    dark: localStorage.getItem('theme') === 'dark', online: false, busy: false, revision: 0, data: null,
    drawer: false, selected: null, draft: {}, dialog: false, values: {}, limits: {tp: 200, rp: 20},
    logs: [], level: '', task: '', follow: true
  }),
  computed: {
    scheduler() { return this.data?.scheduler; },
    current() { return this.scheduler?.current_task_id; },
    occupied() { return !!(this.data.lease || this.current); },
    queue() {
      return this.data.plugins.filter(p => p.settings.enabled !== false && p.verified && !blocked(p) &&
        (!this.scheduler.degraded || p.tier === 'core_safe') && p.state.next_run)
        .sort((a, b) => Date.parse(a.state.next_run) - Date.parse(b.state.next_run));
    },
    filtered() {
      return this.logs.filter(l => (!this.level || l.level === this.level) && (!this.task || l.task_id === this.task));
    }
  },
  watch: {
    dark: {immediate: true, handler(value) {
      document.documentElement.dataset.theme = value ? 'dark' : 'light';
      localStorage.setItem('theme', document.documentElement.dataset.theme);
    }},
    filtered: 'scroll', follow: 'scroll', page: 'scroll'
  },
  mounted() {
    this.refresh();
    this._events = MaaApi.connectEvents(this.refresh, this.connect, entry => {
      this.logs.push(entry);
      if (this.logs.length > 200) this.logs.shift();
    }, message => ElMessage.error(message));
  },
  beforeUnmount() { this._events?.close(); },
  methods: {
    blocked, abnormal,
    label(id) { return this.data?.plugins.find(p => p.id === id)?.label ?? id; },
    time(ts) { return ts ? new Date(ts).toLocaleString('zh-CN', {hour12: false}) : '—'; },
    tone(status) { return abnormal(status) ? 'danger' : status === 'success' ? 'success' : 'info'; },
    perf(line) { return /\bfull_ocr=0*[1-9]\d*/.test(line) ? 'warning' : 'success'; },
    connect(online) {
      this.online = online;
      if (online) this.logs = [];
    },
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
        if (rev === this.revision) this.data = next;
      } catch (error) { ElMessage.error(error.message); }
    },
    async submit(action) {
      if (this.busy) return;
      this.busy = true;
      try {
        await action();
        ElMessage.success('提交成功');
      } catch (error) { ElMessage.error(error.message); }
      finally { await this.refresh(); this.busy = false; }
    },
    async cancel() {
      // 停止请求不能排在等待任务释放锁的写操作之后。
      try { ElMessage.info((await MaaApi.cancel()).cancelled ? '已请求停止当前任务' : '当前无运行任务'); }
      catch (error) { ElMessage.error(error.message); }
      await this.refresh();
    },
    async reset(p) {
      if (await confirmAction(`已核对 ${p.label} 的异常并允许恢复调度？`)) this.submit(() => MaaApi.reset(p.id));
    },
    clearDegraded() { this.submit(MaaApi.clearDegraded); },
    dismiss(id) { this.submit(() => MaaApi.dismiss(id)); },
    schedule(patch) {
      if ('poll_interval_s' in patch && !Number.isInteger(patch.poll_interval_s)) return ElMessage.error('请输入整数秒');
      this.submit(() => MaaApi.updateScheduler(patch));
    },
    calibrate() {
      const patch = Object.fromEntries(Object.entries(this.values).filter(([, v]) => v != null));
      if (!Object.keys(patch).length) return ElMessage.error('至少填写一项');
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
      if (bad) return ElMessage.error(`${bad.label}：${settings[bad.key]} 不符合 ${bad.type} 约束`);
      if (run && !p.verified && !await confirmAction(`${p.label} 尚未验证，确认授权本次手动运行？`)) return;
      this.submit(async () => {
        if (save) {
          await MaaApi.saveTaskSettings(p.id, settings);
          this.drawer = false;
        }
        if (run) await MaaApi.runTask(p.id, !p.verified);
      });
    }
  }
}).use(ElementPlus).mount('#app');
