window.MaaApi = (() => {
  async function request(path, body) {
    const response = await fetch(path, body === undefined ? {cache: 'no-store'} : {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
    });
    const text = await response.text();
    let result;
    try { result = text ? JSON.parse(text) : null; }
    catch { throw new Error(`${response.status}: ${text}`); }
    if (!response.ok) {
      throw new Error(result?.error?.message ?? result?.message ?? result?.detail ?? result?.error ?? response.statusText);
    }
    return result;
  }
  const task = id => `/api/tasks/${encodeURIComponent(id)}`;
  return {
    exportConfig: () => request('/api/config/export'),
    importConfig: payload => request('/api/config/import', payload),
    diagnosticsBundleUrl: () => '/api/diagnostics/bundle',
    async downloadConfig() {
      const data = JSON.stringify(await this.exportConfig(), null, 2);
      const link = document.createElement('a');
      link.href = URL.createObjectURL(new Blob([data], {type: 'application/json'}));
      link.download = 'maaura-config.json';
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    },
    async readConfigFile(input) {
      const file = input.files[0];
      input.value = '';
      if (!file) return;
      const payload = JSON.parse(await file.text());
      if (!payload || typeof payload !== 'object' || Array.isArray(payload)) throw new Error('配置应为对象');
      return payload;
    },
    fetchDevice: () => request('/api/device/config'),
    saveDevice: config => request('/api/device/config', config),
    updaterStatus: () => request('/api/updater/status'),
    checkUpdate: () => request('/api/updater/check', {}),
    fetchNotify: () => request('/api/notify'),
    saveNotify: patch => request('/api/notify', patch),
    testNotify: () => request('/api/notify/test', {}),
    fetchState: () => request('/api/state'),
    fetchLedgerStats: period => request('/api/ledger/stats?period=' + encodeURIComponent(period)),
    revealLedger: () => request('/api/ledger/reveal', {}),
    updateScheduler: patch => request('/api/scheduler', patch),
    saveTaskSettings: (id, settings) => request(`${task(id)}/settings`, settings),
    runTask: (id, allow_unverified) => request(`${task(id)}/run`, {allow_unverified}),
    fetchRuns: () => request('/api/runs'),
    reset: id => request(`${task(id)}/reset`, {}),
    cancel: () => request('/api/scheduler/cancel', {}),
    probeMaintenance: (asyncRun = true) => request('/api/scheduler/maintenance/probe', {async: asyncRun}),
    calibrate: values => request('/api/ledger/calibrate', values),
    dismiss: alert_id => request('/api/alerts/dismiss', {alert_id}),
    logs: () => request('/api/logs'),
    connectEvents(refresh, connected, log) {
      const source = new EventSource('/api/events');
      source.onopen = () => connected(true);
      source.onerror = event => {
        if (!event.data) return connected(false);
        const {task_id, error} = JSON.parse(event.data);
        if (error) log({task_id, ts: new Date().toISOString(), level: 'ERROR', kind: 'user', message: error});
      };
      source.addEventListener('log', event => log(JSON.parse(event.data)));
      for (const name of ['snapshot', 'started', 'finished', 'state_changed',
                          'maintenance', 'maintenance_cleared', 'daily_reset_completed']) {
        source.addEventListener(name, () => refresh());
      }
      return source;
    }
  };
})();
