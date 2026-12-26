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
    fetchState: () => request('/api/state'),
    updateScheduler: patch => request('/api/scheduler', patch),
    saveTaskSettings: (id, settings) => request(`${task(id)}/settings`, settings),
    runTask: (id, allow_unverified) => request(`${task(id)}/run`, {allow_unverified}),
    fetchRuns: () => request('/api/runs'),
    connectEvents(refresh, connected) {
      const source = new EventSource('/api/events');
      source.onopen = () => connected(true);
      source.onerror = () => connected(false);
      for (const name of ['snapshot', 'started', 'finished', 'state_changed']) {
        source.addEventListener(name, () => refresh());
      }
      return source;
    }
  };
})();
