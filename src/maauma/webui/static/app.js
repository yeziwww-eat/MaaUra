const {ElMessage, ElMessageBox} = ElementPlus;
const blocked = p => p.risk_level.toUpperCase() === 'FORBIDDEN';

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
  data: () => ({data: null, draft: Object.create(null), busy: false, online: false, revision: 0}),
  mounted() {
    this.refresh();
    this._events = MaaApi.connectEvents(this.refresh, value => this.online = value);
  },
  beforeUnmount() { this._events?.close(); },
  methods: {
    blocked,
    changed(p) { return p.settings_schema.some(f => this.draft[p.id][f.key] !== p.settings[f.key]); },
    async refresh() {
      const revision = ++this.revision;
      try {
        const next = await MaaApi.fetchState();
        if (revision !== this.revision) return;
        // 事件刷新不能覆盖尚未保存的编辑。
        const dirty = new Set(this.data?.plugins.filter(this.changed).map(p => p.id));
        for (const p of next.plugins) {
          if (!dirty.has(p.id)) this.draft[p.id] = {...p.settings};
        }
        this.data = next;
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
    schedule(patch) {
      if ('poll_interval_s' in patch && (!Number.isSafeInteger(patch.poll_interval_s) || patch.poll_interval_s < 1)) {
        return ElMessage.error('轮询间隔必须为正整数');
      }
      this.submit(() => MaaApi.updateScheduler(patch));
    },
    save(p) {
      if (blocked(p)) return;
      const settings = this.draft[p.id];
      const bad = p.settings_schema.find(f => !valid(f, settings[f.key]));
      if (bad) return ElMessage.error(`${bad.label}：${settings[bad.key]} 不符合 ${bad.type} 约束`);
      this.submit(() => MaaApi.saveTaskSettings(p.id, settings));
    },
    async run(p) {
      if (blocked(p) || this.changed(p)) return;
      if (!p.verified) {
        const ok = await ElMessageBox.confirm(`${p.label} 尚未验证，确认手动运行？`, '风险提示', {
          type: 'warning', confirmButtonText: '确认运行', cancelButtonText: '取消'
        }).then(() => true, () => false);
        if (!ok) return;
      }
      if (!this.data.lease) this.submit(() => MaaApi.runTask(p.id, !p.verified));
    }
  }
}).use(ElementPlus).mount('#app');
