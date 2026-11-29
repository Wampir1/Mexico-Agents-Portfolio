(() => {
  'use strict';
  const base = '/blog/other', $ = id => document.getElementById(id);
  const isLogin = Boolean($('login-form'));
  let csrf = '', job = null, timer, pending = false, refreshing = false, loaded = false, version = 0;
  const active = () => Boolean(job && ['queued', 'running'].includes(job.status));
  const error = message => { $('error').textContent = message; $('error').hidden = false; };
  const notice = message => { $('notice').textContent = message; $('notice').hidden = false; };
  const clearMessages = () => { $('error').hidden = true; $('notice').hidden = true; };

  function busy() {
    document.querySelectorAll('form button,form input,form textarea').forEach(el => {
      el.disabled = pending || (!isLogin && (!loaded || refreshing || active()));
    });
    if (!isLogin) {
      $('refresh').disabled = pending || refreshing;
      $('reset').disabled = pending || refreshing || !loaded;
      $('logout').disabled = pending;
      $('copy-text').disabled = pending || job?.status !== 'succeeded';
    }
  }

  async function api(path, method = 'GET', data) {
    const response = await fetch(base + '/api' + path, {
      method, credentials: 'same-origin', cache: 'no-store',
      headers: { 'Content-Type': 'application/json', ...(csrf ? { 'X-CSRF-Token': csrf } : {}) },
      body: data === undefined ? undefined : JSON.stringify(data),
    });
    let result;
    try { result = await response.json(); } catch { result = {}; }
    if (!response.ok) {
      const e = new Error(typeof result?.detail === 'string' ? result.detail : 'Не удалось выполнить запрос. Повторите попытку.');
      e.status = response.status; throw e;
    }
    return result;
  }

  function safeHtml(html) {
    const parsed = new DOMParser().parseFromString(String(html || ''), 'text/html');
    const target = document.createElement('div');
    const allowed = new Set(['H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'P', 'STRONG', 'EM', 'UL', 'OL', 'LI', 'BLOCKQUOTE', 'BR', 'TABLE', 'THEAD', 'TBODY', 'TFOOT', 'TR', 'TH', 'TD', 'CAPTION']);
    const blocked = new Set(['SCRIPT', 'STYLE', 'IFRAME', 'OBJECT', 'EMBED', 'SVG', 'MATH', 'FORM', 'INPUT', 'BUTTON', 'TEXTAREA', 'SELECT', 'TEMPLATE', 'LINK', 'META', 'BASE', 'NOSCRIPT']);
    function clone(node) {
      if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.textContent);
      if (node.nodeType !== Node.ELEMENT_NODE || blocked.has(node.tagName)) return null;
      const tag = ({ B: 'STRONG', I: 'EM' })[node.tagName] || node.tagName;
      const result = allowed.has(tag) ? document.createElement(tag.toLowerCase()) : document.createDocumentFragment();
      for (const child of node.childNodes) { const next = clone(child); if (next) result.append(next); }
      return result;
    }
    for (const child of parsed.body.childNodes) { const next = clone(child); if (next) target.append(next); }
    return target;
  }

  function render() {
    $('progress').hidden = !active();
    $('phase').textContent = active() ? job.phase || 'Готовлю текст…' : '';
    if (job && (active() || !$('source').value)) $('source').value = job.source || '';
    const ready = job?.status === 'succeeded';
    $('result').hidden = !ready;
    $('article').replaceChildren(...safeHtml(ready ? job.html : '').childNodes);
    if (job?.status === 'failed') error(job.error || 'Не удалось создать текст. Уточните задание или повторите попытку.');
    $('source-count').textContent = `${$('source').value.length.toLocaleString('ru-RU')} / 60 000 символов ТЗ`;
    busy();
  }

  function clearClient() {
    clearTimeout(timer); version++; csrf = ''; job = null; loaded = false; refreshing = false;
    if ($('source')) $('source').value = '';
    if ($('article')) $('article').replaceChildren();
    if ($('result')) $('result').hidden = true;
    if ($('password')) $('password').value = '';
  }

  function signedOut() { clearClient(); location.replace(base + '/login'); }

  async function load() {
    const current = ++version; clearTimeout(timer); refreshing = true; busy();
    try {
      const result = await api('/state');
      if (current !== version) return;
      csrf = result.csrf_token; job = result.job || null; loaded = true; render();
    } catch (e) {
      if (current !== version) return;
      if (e.status === 401) { signedOut(); return; }
      error(e.message);
    } finally {
      if (current === version) { refreshing = false; busy(); if (active()) timer = setTimeout(() => void load(), 1500); }
    }
  }

  if (isLogin) {
    api('/state').then(() => location.replace(base + '/')).catch(() => {});
    $('login-form').addEventListener('submit', async event => {
      event.preventDefault(); if (pending) return;
      pending = true; clearMessages(); busy();
      try {
        await api('/login', 'POST', { login: $('login').value.trim(), password: $('password').value });
        location.replace(base + '/');
      } catch (e) { error(e.message); }
      finally { $('password').value = ''; pending = false; busy(); }
    });
    return;
  }

  $('generate-form').addEventListener('submit', async event => {
    event.preventDefault(); if (pending || refreshing || active() || !loaded) return;
    pending = true; clearMessages(); busy();
    try { await api('/generate', 'POST', { source: $('source').value.trim() }); await load(); }
    catch (e) { if (e.status === 401) signedOut(); else error(e.message); }
    finally { pending = false; busy(); }
  });
  $('source').addEventListener('input', () => { $('source-count').textContent = `${$('source').value.length.toLocaleString('ru-RU')} / 60 000 символов ТЗ`; });
  $('refresh').addEventListener('click', () => { if (!pending && !refreshing) { clearMessages(); void load(); } });
  $('reset').addEventListener('click', async () => {
    if (pending || refreshing || !loaded) return;
    pending = true; clearTimeout(timer); version++; clearMessages(); busy();
    try {
      await api('/reset', 'POST'); job = null; $('source').value = ''; render(); await load();
      notice('Задание и результат очищены.');
    } catch (e) { if (e.status === 401) signedOut(); else { error(e.message); await load(); } }
    finally { pending = false; busy(); }
  });
  $('copy-text').addEventListener('click', async () => {
    if (pending || job?.status !== 'succeeded') return;
    try {
      const safe = safeHtml(job.html);
      for (const el of safe.querySelectorAll('*')) {
        el.style.fontFamily = 'Arial,sans-serif'; el.style.fontSize = '11pt'; el.style.lineHeight = '1.15';
        if (['H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'P', 'UL', 'OL', 'LI', 'BLOCKQUOTE', 'TABLE'].includes(el.tagName)) { el.style.marginTop = '6pt'; el.style.marginBottom = '0'; }
        if (['H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'STRONG', 'TH', 'CAPTION'].includes(el.tagName)) el.style.fontWeight = 'bold';
        if (el.tagName === 'EM') el.style.fontStyle = 'italic';
        if (el.tagName === 'TABLE') { el.style.borderCollapse = 'collapse'; el.style.width = '100%'; }
        if (['TH', 'TD'].includes(el.tagName)) { el.style.border = '1px solid #bbc8b8'; el.style.padding = '6pt 8pt'; el.style.textAlign = 'left'; el.style.verticalAlign = 'top'; }
      }
      const html = `<div style="font-family:Arial,sans-serif;font-size:11pt;line-height:1.15">${safe.innerHTML}</div>`;
      await navigator.clipboard.write([new ClipboardItem({
        'text/html': new Blob([html], { type: 'text/html' }),
        'text/plain': new Blob([String(job.text || '')], { type: 'text/plain' }),
      })]);
      notice('Текст скопирован с оформлением.');
    } catch { error('Не удалось скопировать. Разрешите доступ к буферу обмена или выделите текст вручную.'); }
  });
  $('logout').addEventListener('click', async () => {
    if (pending) return;
    pending = true; refreshing = false; clearTimeout(timer); version++; clearMessages(); busy();
    try { await api('/logout', 'POST'); signedOut(); }
    catch (e) {
      if (e.status === 401) signedOut();
      else { error(e.message); pending = false; busy(); if (active()) timer = setTimeout(() => void load(), 1500); }
    }
  });
  busy(); void load();
})();
