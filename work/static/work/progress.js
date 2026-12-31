(() => {
  const panel = document.querySelector('[data-progress]');
  if (!panel) return;
  const summary = panel.querySelector('[data-summary]');
  const list = panel.querySelector('[data-attempts]');
  const metrics = panel.querySelector('[data-metrics]');
  const connection = panel.querySelector('[data-connection]');
  function line(parent, text) { const p = document.createElement('p'); p.textContent = text; parent.append(p); }
  async function refresh() {
    if (document.hidden) return;
    try {
      const response = await fetch(panel.dataset.progress, {headers: {'Accept': 'application/json'}});
      if (!response.ok || response.redirected) throw new Error('状态获取失败，请确认登录');
      const data = await response.json();
      summary.textContent = `${data.label} · ${data.node} · 第 ${data.cycles} 轮 · ${data.steps} 个节点`;
      panel.querySelector('[data-guidance]').textContent = [data.guidance, ...data.queue].filter(Boolean).join(' ');
      const expanded = new Set([...list.querySelectorAll('details[open]')].map(row => row.dataset.job));
      list.replaceChildren();
      for (const job of data.attempts) {
        const row = document.createElement('details');
        row.dataset.job = String(job.id);
        row.open = expanded.has(row.dataset.job);
        const title = document.createElement('summary');
        title.textContent = `第 ${job.cycle} 轮 · ${job.node} · ${job.status} · ${job.machine} · ${job.seconds == null ? '未记录耗时' : job.seconds + ' 秒'}${job.exit_code == null ? '' : ' · 退出码 ' + job.exit_code}`;
        const output = document.createElement('pre'); output.textContent = job.output || '尚无完成输出；运行日志见执行记录。';
        row.append(title, output); list.append(row);
      }
      metrics.replaceChildren();
      const previous = new Map();
      for (const item of data.metrics) {
        const key = `${item.node}:${item.name}`, old = previous.get(key);
        line(metrics, `第 ${item.cycle} 轮 · ${item.node} · ${item.name}: ${item.value}${old === undefined ? '' : '（较上次 ' + (item.value - old).toPrecision(4) + '）'}`);
        previous.set(key, item.value);
      }
      if (!data.metrics.length) line(metrics, '节点返回 JSON metrics 后显示逐轮比较。');
      const versions = panel.querySelector('[data-releases]');
      if (versions) {
        versions.replaceChildren();
        for (const [cycle, record] of Object.entries(data.releases || {})) {
          const short = value => value ? value.slice(0, 12) : '—';
          line(versions, `第 ${cycle} 轮 · 基线 ${short(record.baseline)} · 候选 ${short(record.candidate)} · 部署 ${short(record.deployed)} · 受测 ${short(record.tested)} · 合入 ${short(record.merged)}`);
          if (record.report) line(versions, JSON.stringify(record.report));
        }
      }
      connection.textContent = '已更新 · ' + new Date().toLocaleTimeString();
    } catch (error) { connection.textContent = error.message + '，稍后自动重连。'; }
  }
  refresh(); setInterval(refresh, 4000);
})();
