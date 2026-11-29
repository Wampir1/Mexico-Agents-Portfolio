'use strict';

(() => {
  const API = '/blog/api';
  const byId = id => document.getElementById(id);
  const ui = Object.fromEntries(['initial-status', 'login-panel', 'login-form', 'login', 'password', 'login-button', 'workspace', 'generate-form', 'article-title', 'generate-button', 'job-progress', 'job-phase', 'result-panel', 'article-result', 'copy-button', 'logout-button', 'error-panel', 'error-message', 'refresh-button', 'notice'].map(id => [id, byId(id)]));
  let csrf = '';
  let job = null;
  let pending = false;
  let pollTimer;
  let requestVersion = 0;
  let cleanResult = '';

  class RequestError extends Error {
    constructor(message, status) { super(message); this.status = status; }
  }

  async function api(path, method = 'GET', body) {
    let response;
    try {
      response = await fetch(`${API}${path}`, {
        method,
        credentials: 'same-origin',
        cache: 'no-store',
        headers: { 'Content-Type': 'application/json', ...(method !== 'GET' && csrf ? { 'X-CSRF-Token': csrf } : {}) },
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
      });
    } catch {
      throw new RequestError('Не удалось связаться с сервером. Проверьте соединение и обновите статус.', 0);
    }
    let result = {};
    try { result = await response.json(); } catch { /* A proxy error may have no JSON body. */ }
    if (!response.ok) {
      const detail = typeof result.detail === 'string' ? result.detail : '';
      const fallback = response.status === 401 ? 'Войдите в кабинет, чтобы продолжить.' : response.status === 409 ? 'Статья уже создаётся. Дождитесь результата.' : response.status === 403 ? 'Не удалось подтвердить сессию. Обновите страницу и войдите снова.' : 'Сервер временно недоступен. Попробуйте ещё раз.';
      throw new RequestError(detail || fallback, response.status);
    }
    return result;
  }

  function showError(message, refresh = false) {
    ui['error-message'].textContent = message;
    ui['error-panel'].hidden = false;
    ui['refresh-button'].hidden = !refresh;
  }

  function clearMessages() {
    ui['error-panel'].hidden = true;
    ui.notice.hidden = true;
  }

  const active = () => job && (job.status === 'queued' || job.status === 'running');

  function setBusy() {
    const busy = pending || active();
    ui['article-title'].disabled = Boolean(busy);
    ui['generate-button'].disabled = Boolean(busy);
    ui['login-button'].disabled = pending;
    ui['logout-button'].disabled = pending;
    document.querySelectorAll('#account-form input,#account-form button').forEach(el => el.disabled = Boolean(busy));
    ui['generate-button'].replaceChildren(document.createTextNode(busy ? 'Создаём статью…' : 'Сгенерировать '));
    if (!busy) {
      const arrow = document.createElement('span');
      arrow.setAttribute('aria-hidden', 'true');
      arrow.textContent = '↗';
      ui['generate-button'].append(arrow);
    }
  }

  function signedOut() {
    clearTimeout(pollTimer);
    requestVersion += 1;
    csrf = '';
    job = null;
    cleanResult = '';
    ui['article-result'].replaceChildren();
    ui['article-title'].value = '';
    ui.password.value = '';
    ui.workspace.hidden = true;
    ui['login-panel'].hidden = false;
    ui['initial-status'].hidden = true;
    ui['result-panel'].hidden = true;
    ui['job-progress'].hidden = true;
    setBusy();
    location.replace('/blog/login');
  }

  function sanitizeHtml(html) {
    const parsed = new DOMParser().parseFromString(String(html || ''), 'text/html');
    const allowed = new Set(['H1', 'H2', 'P', 'STRONG', 'EM', 'UL', 'OL', 'LI', 'BR', 'BLOCKQUOTE']);
    const blocked = new Set(['SCRIPT', 'STYLE', 'IFRAME', 'OBJECT', 'EMBED', 'SVG', 'MATH', 'TEMPLATE', 'NOSCRIPT', 'FORM', 'INPUT', 'BUTTON', 'TEXTAREA', 'SELECT', 'LINK', 'META', 'BASE']);
    const target = document.createElement('div');
    function clone(node) {
      if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.textContent);
      if (node.nodeType !== Node.ELEMENT_NODE || blocked.has(node.tagName)) return null;
      const result = allowed.has(node.tagName) ? document.createElement(node.tagName.toLowerCase()) : document.createDocumentFragment();
      for (const child of node.childNodes) {
        const safe = clone(child);
        if (safe) result.append(safe);
      }
      return result;
    }
    for (const child of parsed.body.childNodes) {
      const safe = clone(child);
      if (safe) target.append(safe);
    }
    return target;
  }

  function render() {
    ui['login-panel'].hidden = true;
    ui.workspace.hidden = false;
    ui['initial-status'].hidden = true;
    ui['job-progress'].hidden = !active();
    ui['job-phase'].textContent = active() ? job.phase || (job.status === 'queued' ? 'Задание сохранено. Скоро начнём…' : 'Пишем материал. Можно оставить страницу открытой.') : '';
    if (job && job.title && (active() || !ui['article-title'].value)) ui['article-title'].value = job.title;
    const hasResult = job && job.status === 'succeeded' && typeof job.html === 'string' && job.html.trim();
    if (hasResult) {
      const safe = sanitizeHtml(job.html);
      const next = safe.innerHTML;
      if (next !== cleanResult) {
        cleanResult = next;
        ui['article-result'].replaceChildren(...safe.childNodes);
      }
    } else {
      cleanResult = '';
      ui['article-result'].replaceChildren();
    }
    ui['result-panel'].hidden = !hasResult;
    const wordCount = byId('article-word-count');
    wordCount.hidden = !(hasResult && Number.isInteger(job.word_count));
    wordCount.textContent = wordCount.hidden ? '' : `Объём статьи: ${job.word_count} слов · без названия и анонса`;
    if (job && job.status === 'failed') showError(job.error || 'Статью не удалось создать. Попробуйте ещё раз через час.');
    setBusy();
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    if (active()) pollTimer = setTimeout(() => void loadState(false), 1500);
  }

  async function loadState(showLoading = true) {
    const version = ++requestVersion;
    clearTimeout(pollTimer);
    try {
      const data = await api('/state');
      if (version !== requestVersion) return;
      csrf = data.csrf_token;
      job = data.job || null;
      ui['error-panel'].hidden = true;
      render();
      schedulePoll();
    } catch (error) {
      if (version !== requestVersion) return;
      if (error.status === 401) { signedOut(); return; }
      ui['initial-status'].hidden = true;
      showError(error.message, true);
      if (active()) schedulePoll();
      else if (showLoading) ui.workspace.hidden = true;
    }
  }

  ui['login-form'].addEventListener('submit', async event => {
    event.preventDefault();
    if (pending) return;
    pending = true;
    clearMessages();
    setBusy();
    const password = ui.password.value;
    try {
      const data = await api('/login', 'POST', { login: ui.login.value.trim(), password });
      csrf = data.csrf_token || '';
      ui.password.value = '';
      await loadState();
    } catch (error) {
      ui.password.value = '';
      showError(error.status === 401 ? 'Неверный логин или пароль.' : error.message);
    } finally {
      pending = false;
      setBusy();
    }
  });

  ui['generate-form'].addEventListener('submit', async event => {
    event.preventDefault();
    if (pending || active()) return;
    const title = ui['article-title'].value.trim();
    if (!title || title.length > 300) { showError('Введите название статьи: от 1 до 300 символов.'); return; }
    pending = true;
    clearMessages();
    setBusy();
    try {
      await api('/generate', 'POST', { title });
      await loadState(false);
    } catch (error) {
      if (error.status === 401) signedOut();
      else if (error.status === 409) await loadState(false);
      else showError(error.message);
    } finally {
      pending = false;
      setBusy();
    }
  });

  ui['refresh-button'].addEventListener('click', () => void loadState(false));

  function plainText(root) {
    function text(node) {
      if (node.nodeType === Node.TEXT_NODE) return node.textContent;
      if (node.nodeType !== Node.ELEMENT_NODE) return '';
      if (node.tagName === 'BR') return '\n';
      if (node.tagName === 'UL' || node.tagName === 'OL') {
        return '\n' + Array.from(node.children).map((item, index) => `${node.tagName === 'OL' ? `${index + 1}.` : '•'} ${Array.from(item.childNodes).map(text).join('').trim()}`).join('\n') + '\n\n';
      }
      const content = Array.from(node.childNodes).map(text).join('');
      return ['P', 'H1', 'H2', 'BLOCKQUOTE'].includes(node.tagName) ? content.trim() + '\n\n' : content;
    }
    return Array.from(root.childNodes).map(text).join('').replace(/\n{3,}/g, '\n\n').trim();
  }

  ui['copy-button'].addEventListener('click', async () => {
    if (!cleanResult) return;
    clearMessages();
    ui['copy-button'].disabled = true;
    try {
      if (!navigator.clipboard || !navigator.clipboard.write || !window.ClipboardItem) throw new Error('Этот браузер не поддерживает копирование с оформлением. Откройте страницу в актуальной версии Chrome, Edge или Safari.');
      const safe = sanitizeHtml(cleanResult);
      for (const el of safe.querySelectorAll('*')) {
        el.style.fontFamily = 'Arial, sans-serif';
        el.style.fontSize = el.tagName === 'H1' ? '16pt' : el.tagName === 'H2' ? '13pt' : '11pt';
        el.style.lineHeight = '1.15';
        if (['H1', 'H2', 'P', 'UL', 'OL', 'BLOCKQUOTE'].includes(el.tagName)) { el.style.marginTop = '6pt'; el.style.marginBottom = '0'; }
      }
      const html = `<div style="font-family:Arial,sans-serif;font-size:11pt;line-height:1.15">${safe.innerHTML}</div>`;
      const plain = plainText(safe);
      await navigator.clipboard.write([new ClipboardItem({ 'text/html': new Blob([html], { type: 'text/html' }), 'text/plain': new Blob([plain], { type: 'text/plain' }) })]);
      ui.notice.textContent = 'Статья скопирована с оформлением.';
      ui.notice.hidden = false;
    } catch (error) { showError(error.message || 'Не удалось скопировать статью. Разрешите доступ к буферу обмена и попробуйте ещё раз.'); }
    finally { ui['copy-button'].disabled = false; }
  });

  ui['logout-button'].addEventListener('click', async () => {
    if (pending) return;
    pending = true;
    clearMessages();
    clearTimeout(pollTimer);
    requestVersion += 1;
    setBusy();
    try {
      await api('/reset', 'POST');
      await api('/logout', 'POST');
      signedOut();
    } catch (error) {
      if (error.status === 401) signedOut();
      else { showError(error.message); schedulePoll(); }
    } finally { pending = false; setBusy(); }
  });

  let sharedPassword = false;
  const accountForm = byId('account-form');
  byId('account-settings').addEventListener('toggle', async () => {
    if (!byId('account-settings').open) return;
    try {
      const account = await api('/account');
      byId('account-login').value = account.login;
      sharedPassword = account.site_password_active === true;
      byId('shared-password-info').hidden = !sharedPassword;
      byId('account-summary').textContent = sharedPassword ? 'Логин' : 'Логин и пароль';
      byId('account-submit').textContent = sharedPassword ? 'Сохранить логин' : 'Сохранить логин и пароль';
      for (const id of ['account-password', 'account-confirm']) {
        byId(id).required = !sharedPassword;
        byId(id).parentElement.hidden = sharedPassword;
      }
    } catch (error) { if (error.status === 401) signedOut(); else showError(error.message); }
  });
  accountForm.addEventListener('submit', async event => {
    event.preventDefault();
    if (pending || active()) return;
    clearMessages();
    if (!sharedPassword && byId('account-password').value !== byId('account-confirm').value) {
      showError('Новые пароли не совпадают.'); return;
    }
    pending = true;
    setBusy();
    try {
      await api('/account', 'POST', { login: byId('account-login').value.trim(),
        current_password: byId('account-current').value, ...(!sharedPassword ? {password: byId('account-password').value} : {}) });
      location.replace('/blog/login');
    } catch (error) { if (error.status === 401) signedOut(); else showError(error.message); }
    finally {
      byId('account-current').value = ''; byId('account-password').value = ''; byId('account-confirm').value = '';
      pending = false; setBusy();
    }
  });

  void loadState();
})();
