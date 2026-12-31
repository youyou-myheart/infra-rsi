const taskNav = document.querySelector('.anchors');
if (taskNav) {
  const panes = [...document.querySelectorAll('[data-task-pane]')];
  function showPane() {
    const id = panes.some(pane => '#' + pane.id === window.location.hash) ? window.location.hash : '#context';
    panes.forEach(pane => { pane.hidden = '#' + pane.id !== id; });
    taskNav.querySelectorAll('a').forEach(link => {
      const selected = link.getAttribute('href') === id;
      link.classList.toggle('active', selected);
      if (selected) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    });
    const composer = document.querySelector('#comment-composer');
    if (composer && id !== '#context') composer.hidden = true;
  }
  window.addEventListener('hashchange', showPane);
  showPane();
}
const dialog = document.querySelector('#create-dialog');
if (dialog) {
  document.querySelectorAll('[data-create]').forEach(button => button.addEventListener('click', () => dialog.showModal()));
  dialog.querySelectorAll('[data-dismiss]').forEach(button => button.addEventListener('click', () => dialog.close()));
  const select = dialog.querySelector('#workflow');
  const schemas = JSON.parse(document.querySelector('#schemas').textContent);
  const defaults = JSON.parse(document.querySelector('#flow-texts').textContent);
  const restored = document.querySelector('#create-values');
  const previous = restored ? JSON.parse(restored.textContent) : {};
  for (const [key, value] of Object.entries(previous)) {
    const field = dialog.querySelector('[name="' + CSS.escape(key) + '"]');
    if (field && field.tagName !== 'BUTTON' && key !== 'csrfmiddlewaretoken') field.value = value;
  }
  let previousDefault = '';
  function fields() {
    const description = dialog.querySelector('[name=text]');
    if (!description.value || description.value === previousDefault) description.value = defaults[select.value] || '';
    previousDefault = defaults[select.value] || '';
    const host = dialog.querySelector('#params');
    host.replaceChildren();
    for (const [key, field] of Object.entries(schemas[select.value] || {})) {
      const label = document.createElement('label');
      label.textContent = field.label || key;
      const input = document.createElement('input');
      input.name = 'field:' + key;
      input.type = field.type === 'integer' ? 'number' : 'text';
      input.value = previous['workflow'] === select.value && Object.hasOwn(previous, 'field:' + key) ? previous['field:' + key] : field.default ?? '';
      input.required = !!field.required;
      label.append(input); host.append(label);
    }
  }
  select.addEventListener('change', fields);
  fields();
  if (Object.keys(previous).length) dialog.showModal();
  const preview = dialog.querySelector('.launch-preview');
  if (preview) {
    preview.focus();
    dialog.addEventListener('input', () => { preview.hidden = true; }, {once: true});
  }
  const requestedFlow = new URLSearchParams(window.location.search).get('workflow');
  if (!Object.keys(previous).length && requestedFlow && [...select.options].some(option => option.value === requestedFlow)) {
    select.value = requestedFlow;
    fields();
    if (!dialog.open) dialog.showModal();
  }
}
const ask = document.querySelector('#ask');
if (ask) {
  let doc = document.querySelector('#context-document');
  const popup = document.querySelector('#comment-composer');
  const threads = document.querySelector('#comment-threads');
  const refresh = document.querySelector('#refresh-comments');
  const sync = document.querySelector('#comment-sync');
  const edits = new Map();
  const textOf = target => target.innerText.replace(/\r\n/g, '\n');
  let lastHTML = null, pending = null, busy = false, anchor = null, selectionKey = '', dirty = false, epoch = 0;
  let pointerSelecting = false;
  let resolving = false;
  const endpoint = () => '/tasks/' + doc.dataset.taskId + '/';
  async function activate(target) {
    if (busy || resolving) return false;
    if (target !== doc && (dirty || (!popup.hidden && ask.elements.question.value.trim()))) {
      sync.textContent = '请先提交或关闭当前段落的评论，再切换段落。';
      return false;
    }
    resolving = true; epoch++;
    try {
      let url = '/tasks/' + (target.dataset.taskId || target.dataset.parentId) + '/';
      const options = {headers:{'X-Requested-With':'XMLHttpRequest'}};
      if (!target.dataset.taskId) {
        const data = new FormData();
        data.set('csrfmiddlewaretoken', ask.elements.csrfmiddlewaretoken.value);
        data.set('op', 'evidence'); data.set('attempt', target.dataset.attemptId);
        if (target.dataset.eventId) data.set('event', target.dataset.eventId);
        options.method = 'POST'; options.body = data;
      }
      const res = await fetch(url, options);
      const payload = await res.json();
      if (!res.ok) throw new Error(payload.error || '无法读取该段落');
      target.dataset.taskId = payload.task_id;
      if (payload.text !== (edits.get(target)?.original ?? target.textContent)) throw new Error('这段文字已有新版本，请刷新后重新选择');
      target.dataset.revision = payload.revision;
      doc.classList.remove('active-document');
      doc = target; doc.classList.add('active-document');
      document.querySelector('#active-document-title').textContent = (doc.dataset.title || '消息') + ' · 评论';
      lastHTML = null; pending = null;
      applyComments(payload, true);
      return true;
    } catch (err) {
      sync.textContent = err.message; return false;
    } finally { resolving = false; }
  }
  const changedEditor = () => [...edits].some(([target, state]) => state.saving || textOf(target) !== state.original);
  function editState(target) {
    if (!edits.has(target)) edits.set(target, {original: target.textContent, base: target.dataset.revision, saving: null});
    return edits.get(target);
  }
  function saveStatus(target, text, failed = false) {
    const label = target.closest('[data-document-container]').querySelector('.inline-save-status');
    label.textContent = text; label.classList.toggle('comment-error', failed);
  }
  async function saveInline(target) {
    const state = editState(target);
    if (state.saving) { await state.saving; return; }
    const text = textOf(target);
    if (text === state.original) return;
    const write = async () => {
      saveStatus(target, '正在保存…');
      try {
        if (!target.dataset.taskId) {
          const form = new FormData();
          form.set('csrfmiddlewaretoken', ask.elements.csrfmiddlewaretoken.value);
          form.set('op', 'evidence'); form.set('attempt', target.dataset.attemptId);
          if (target.dataset.eventId) form.set('event', target.dataset.eventId);
          const res = await fetch('/tasks/' + target.dataset.parentId + '/', {
            method:'POST', body:form, headers:{'X-Requested-With':'XMLHttpRequest'}});
          const payload = await res.json();
          if (!res.ok) throw new Error(payload.error || '无法保存该段落');
          target.dataset.taskId = payload.task_id;
          if (payload.text !== state.original || Number(payload.revision) !== Number(state.base)) {
            throw new Error('原文已有新版本；已保留你的输入，请核对后再修改');
          }
        }
        const form = new FormData();
        form.set('csrfmiddlewaretoken', ask.elements.csrfmiddlewaretoken.value);
        form.set('op','edit'); form.set('base',state.base); form.set('text',text);
        const res = await fetch('/tasks/' + target.dataset.taskId + '/', {
          method:'POST', body:form, headers:{'X-Requested-With':'XMLHttpRequest'}});
        const payload = await res.json();
        if (!res.ok) throw new Error(payload.error || '保存失败');
        state.original = payload.text; state.base = payload.revision;
        target.dataset.revision = payload.revision;
        if (textOf(target) === text) {
          if (document.activeElement !== target) target.textContent = payload.text;
          saveStatus(target, '已保存 · v' + payload.revision);
        } else saveStatus(target, '还有新修改，离开段落后继续保存');
        if (doc === target) applyComments(payload);
      } catch(err) { saveStatus(target, err.message, true); }
    };
    epoch++;
    state.saving = write();
    await state.saving;
    state.saving = null;
  }
  document.addEventListener('focusin', event => {
    const target = event.target.closest('[data-review-document]');
    if (target) editState(target);
  });
  document.addEventListener('input', event => {
    const target = event.target.closest('[data-review-document]');
    if (target) { editState(target); saveStatus(target, '未保存 · 离开段落自动保存'); }
  });
  document.addEventListener('focusout', event => {
    const target = event.target.closest('[data-review-document]');
    if (target) saveInline(target);
  });
  document.addEventListener('keydown', event => {
    const target = event.target.closest('[data-review-document]');
    if (target && event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
      event.preventDefault(); target.blur();
    }
  });
  window.addEventListener('beforeunload', event => {
    if (changedEditor()) { event.preventDefault(); event.returnValue = ''; }
  });
  const hasDraft = () => dirty || threads.contains(document.activeElement);
  function showPreviews() {
    threads.querySelectorAll('.replacement-preview').forEach(preview => {
      const text = preview.closest('form').elements.replacement.value;
      const mark = document.createElement('mark');
      mark.textContent = text || '〔删除选中文字〕';
      preview.replaceChildren(document.createTextNode(preview.dataset.prefix), mark,
                              document.createTextNode(preview.dataset.suffix));
    });
  }
  showPreviews();
  function close() { popup.hidden = true; selectionKey = ''; }
  function position() {
    if (!anchor || popup.hidden) return;
    const bounds = anchor.getBoundingClientRect();
    const width = popup.offsetWidth, height = popup.offsetHeight;
    popup.style.left = Math.max(12, Math.min(bounds.left, window.innerWidth - width - 12)) + 'px';
    const below = bounds.bottom + 10;
    popup.style.top = Math.max(12, Math.min(below + height <= window.innerHeight ? below : bounds.top - height - 10,
                                          window.innerHeight - height - 12)) + 'px';
  }
  async function selectText() {
    if (!popup.hidden && popup.contains(document.activeElement)) return;
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || !sel.rangeCount) return;
    const range = sel.getRangeAt(0).cloneRange();
    const node = range.startContainer.nodeType === Node.ELEMENT_NODE ? range.startContainer : range.startContainer.parentElement;
    const target = node.closest('[data-review-document]');
    if (!target || !target.contains(range.endContainer)) return;
    const prefix = document.createRange();
    prefix.selectNodeContents(target);
    prefix.setEnd(range.startContainer, range.startOffset);
    const start = Array.from(prefix.toString()).length;
    const text = range.toString();
    if (!text.trim()) return;
    if (changedEditor()) { sync.textContent = '请先离开编辑段落完成保存，再选中文字评论。'; return; }
    const key = (target.dataset.taskId || target.dataset.attemptId + ':' + target.dataset.eventId) + ':' + start + ':' + text;
    if (key === selectionKey) return;
    if (!popup.hidden && ask.elements.question.value.trim()) {
      sync.textContent = '请先发送或关闭当前评论，再选择其他文字。';
      return;
    }
    if (!await activate(target)) return;
    selectionKey = key; anchor = range;
    ask.elements.start.value = start;
    ask.elements.end.value = start + Array.from(text).length;
    ask.elements.base.value = doc.dataset.revision;
    document.querySelector('#selected-quote').textContent = text;
    ask.querySelector('.comment-error').textContent = '';
    popup.hidden = false;
    position();
  }
  document.addEventListener('pointerdown', event => {
    if (event.target.closest('[data-review-document]')) pointerSelecting = true;
  });
  document.addEventListener('keyup', event => {
    if (event.target.closest('[data-review-document]')) selectText();
  });
  document.addEventListener('pointerup', () => { pointerSelecting = false; setTimeout(selectText, 0); });
  let timer;
  document.addEventListener('selectionchange', () => {
    clearTimeout(timer);
    if (!pointerSelecting) timer = setTimeout(selectText, 160);
  });
  popup.querySelector('[data-close-comment]').addEventListener('click', () => { close(); doc.focus(); });
  popup.addEventListener('keydown', event => { if (event.key === 'Escape') { close(); doc.focus(); } });
  window.addEventListener('resize', position);
  window.addEventListener('scroll', position, {passive: true});
  function applyComments(data, force = false) {
    if (Number(data.revision) !== Number(doc.dataset.revision)) {
      sync.textContent = '消息已有新版本，请刷新页面后核对。';
    }
    if (data.html === lastHTML) return;
    if (!force && (hasDraft() || !popup.hidden)) {
      pending = data; refresh.hidden = false; return;
    }
    threads.innerHTML = data.html; lastHTML = data.html;
    showPreviews();
    pending = null; refresh.hidden = true; dirty = false;
  }
  threads.addEventListener('input', () => { dirty = true; showPreviews(); });
  refresh.addEventListener('click', () => {
    if (dirty && !window.confirm('更新评论会替换尚未提交的评论修改，是否继续？')) return;
    if (pending) applyComments(pending, true);
  });
  async function submit(form, event) {
    event.preventDefault();
    if (busy) return;
    const error = form.querySelector('.comment-error');
    if (changedEditor()) {
      error.textContent = '请先保存消息修改，再提交评论或应用结果。'; return;
    }
    const data = new FormData(form);
    if (event.submitter?.name) data.set(event.submitter.name, event.submitter.value);
    if (form === ask) data.set('quote', document.querySelector('#selected-quote').textContent);
    if (data.get('op') === 'accept' && data.get('replacement') === '' &&
        !window.confirm('替换文字为空，将删除选中文字。是否确认？')) return;
    busy = true; epoch++; error.textContent = '';
    const buttons = [...form.querySelectorAll('button')];
    buttons.forEach(button => { button.disabled = true; });
    try {
      const res = await fetch(endpoint(), {method:'POST', body:data,
        headers:{'X-Requested-With':'XMLHttpRequest'}});
      const payload = await res.json();
      if (!res.ok) throw new Error(payload.error || '提交失败，请核对后重试');
      if (data.get('op') === 'accept') { window.location.reload(); return; }
      if (form === ask) { ask.elements.question.value = ''; close(); }
      dirty = false;
      applyComments(payload, true);
      sync.textContent = data.get('op') === 'ask' ? '评论已发送，复核子任务已创建。' : '评论已更新。';
    } catch (err) {
      error.textContent = '未能确认提交结果：' + err.message + '。可刷新查看，避免重复提交。';
    } finally {
      busy = false; buttons.forEach(button => { button.disabled = false; });
    }
  }
  ask.addEventListener('submit', event => submit(ask, event));
  threads.addEventListener('submit', event => {
    if (event.target.matches('[data-comment-action]')) submit(event.target, event);
  });
  async function pollComments() {
    if (!busy && !resolving && !changedEditor() && !document.hidden) {
      const started = epoch;
      try {
        const res = await fetch(endpoint(), {headers:{'X-Requested-With':'XMLHttpRequest'}});
        if (res.ok) {
          const data = await res.json();
          if (!busy && started === epoch) applyComments(data);
        }
      } catch { /* Preserve current thread and retry on the next interval. */ }
    }
    setTimeout(pollComments, 2500);
  }
  setTimeout(pollComments, 2500);
  const history = document.querySelector('#document-history');
  document.addEventListener('click', async event => {
    const button = event.target.closest('.view-history');
    if (!button) return;
    const target = button.closest('[data-document-container]').querySelector('[data-review-document]');
    await saveInline(target);
    if (changedEditor() || !await activate(target)) return;
    button.closest('details').open = false;
    const content = history.querySelector('.history-content');
    content.textContent = '正在加载修订记录…';
    history.showModal();
    try {
      const res = await fetch(endpoint() + '?history=1', {headers:{'X-Requested-With':'XMLHttpRequest'}});
      if (!res.ok) throw new Error('无法读取修订记录');
      const data = await res.json();
      content.replaceChildren();
      for (const revision of data.revisions) {
        const section = document.createElement('section');
        const title = document.createElement('h3');
        title.textContent = 'v' + revision.number + ' · ' + revision.author;
        const date = document.createElement('small');
        date.textContent = new Date(revision.created).toLocaleString();
        const text = document.createElement('pre'); text.textContent = revision.text;
        section.append(title, date, text); content.append(section);
      }
    } catch(err) { content.textContent = err.message; }
  });
  history.querySelector('[data-close-history]').addEventListener('click', () => history.close());
  const feed = document.querySelector('#document-feed');
  let previousFeed = null;
  async function pollFeed() {
    const mayUpdate = () => !busy && !resolving && !dirty && popup.hidden && !history.open && !changedEditor() &&
      !feed.contains(document.activeElement) && (!window.getSelection() || window.getSelection().isCollapsed);
    if (!document.hidden && mayUpdate()) {
      try {
        const res = await fetch(window.location.pathname + '?feed=1', {headers:{'X-Requested-With':'XMLHttpRequest'}});
        if (res.ok) {
          const data = await res.json();
          if (mayUpdate() && data.html !== previousFeed) {
            const activeId = doc.dataset.taskId;
            const inFeed = feed.contains(doc);
            for (const target of edits.keys()) { if (feed.contains(target)) edits.delete(target); }
            feed.innerHTML = data.html;
            if (inFeed) {
              const replacement = [...feed.querySelectorAll('[data-review-document]')].find(el => el.dataset.taskId === activeId);
              if (replacement) doc = replacement;
            }
            previousFeed = data.html;
          }
        }
      } catch { /* Keep the document readable during a temporary disconnect. */ }
    }
    setTimeout(pollFeed, 3000);
  }
  if (feed) setTimeout(pollFeed, 3000);
}
document.querySelectorAll('[data-live]').forEach(el => {
  let cursor = 0;
  async function poll() {
    try {
      const res = await fetch('/attempts/' + el.dataset.live + '/events/?after=' + cursor);
      if (!res.ok) return;
      const data = await res.json();
      for (const e of data.events) { el.append(document.createTextNode(e.text)); cursor = e.id; }
      if (data.status === 'running' || data.events.length === 100) setTimeout(poll, 1200);
      else el.append(document.createTextNode('\n执行已结束，刷新可查看结果。'));
    } catch { setTimeout(poll, 3000); }
  }
  poll();
});
