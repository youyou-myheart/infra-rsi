(() => {
  const note = document.getElementById('connect-sync');
  async function refresh() {
    try {
      if (document.hidden) return;
      const response = await fetch('/agents/connect/status/', {headers: {Accept: 'application/json'}, cache: 'no-store'});
      if (!response.ok) throw new Error();
      const data = await response.json();
      for (const conn of data.connections) {
        const card = document.querySelector(`[data-provider="${conn.provider}"]`);
        if (!card) continue;
        const field = name => card.querySelector(`[data-field="${name}"]`);
        field('transport').textContent = conn.transport;
        field('login_status').textContent = conn.login_status;
        field('probe-title').textContent = conn.probe[0];
        field('probe-detail').textContent = conn.probe[1];
        field('probe-link').hidden = !conn.probe_id;
        if (conn.probe_id) field('probe-link').href = `/tasks/${conn.probe_id}/`;
        const login = conn.login;
        field('login-box').hidden = !login.phase;
        field('login-message').textContent = login.phase === 'waiting' ? '正在等待官方授权。完成后点击“检查登录”。' :
          login.phase === 'complete' ? '登录流程已完成，请检查登录并重新验证。' : '登录流程已结束或超时，可重新发起官方登录。';
        const loginUrl = field('login-url');
        loginUrl.hidden = !login.url;
        if (login.url) loginUrl.href = login.url;
        else loginUrl.removeAttribute('href');
        if (field('code-form')) field('code-form').hidden = login.phase !== 'waiting';
      }
      note.textContent = '状态已更新 · 每 4 秒刷新';
    } catch (_) {
      note.textContent = '状态更新失败，请刷新页面重试';
    } finally {
      setTimeout(refresh, 4000);
    }
  }
  setTimeout(refresh, 4000);
  document.querySelectorAll('.connect-form, .connect-actions, .connect-login form').forEach(form => {
    form.addEventListener('submit', event => {
      if (form.dataset.busy) { event.preventDefault(); return; }
      form.dataset.busy = 'true';
      form.setAttribute('aria-busy', 'true');
      if (event.submitter) event.submitter.textContent = '处理中…';
    });
  });
})();
