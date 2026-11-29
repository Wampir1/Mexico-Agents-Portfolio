(() => {
  'use strict';
  const base = '/blog/news', $ = id => document.getElementById(id);
  const isLogin = Boolean($('login-form'));
  let csrf = '', job = null, timer, pending = false, loaded = false, accountLoaded = false, version = 0;
  let selectionJob = '', selections = [-1, -1];
  let exportEnabled = false, exportState = null, exportTimer, exportPending = false, exportUncertain = false;
  let exportEpoch = 0, exportCheckedJob = '', editorJob = '', editorSelected = false, editorRange = null;
  const active = () => Boolean(job && ['queued', 'running'].includes(job.status));
  const error = message => { $('error').textContent = message; $('error').hidden = false; };
  const notice = message => { $('notice').textContent = message; $('notice').hidden = false; };
  const clearMessages = () => { $('error').hidden = true; $('notice').hidden = true; };
  const headlines = () => Array.isArray(job?.headlines) ? job.headlines : [];
  const variants = () => Array.isArray(job?.variants) ? job.variants : [];

  function busy() {
    document.querySelectorAll('form button,form input,form textarea').forEach(el => el.disabled = pending || (!isLogin && (!loaded || active())));
    if (!isLogin) {
      document.querySelectorAll('#account-form input,#account-form button').forEach(el => el.disabled = pending || !loaded || !accountLoaded || active());
      $('logout').disabled = pending;
      for (let i = 0; i < 2; i++) {
        const count = combinedCount(i);
        $('copy-variant-' + i).disabled = pending || job?.status !== 'succeeded' || count === null || count > 1500;
        $('headline-select-' + i).disabled = pending || job?.status !== 'succeeded';
        $('select-variant-' + i).hidden = !exportEnabled;
        $('select-variant-' + i).disabled = pending || exportPending || Boolean(exportState) || job?.status !== 'succeeded';
      }
      const editable = exportEnabled && editorSelected && editorJob === job?.id && !pending && !active() && !exportPending && !exportState && !exportUncertain;
      $('editor-title').disabled = !editable;
      $('editor-body').contentEditable = String(editable);
      $('editor-body').setAttribute('aria-disabled', String(!editable));
      for (const id of ['editor-bold', 'editor-italic']) $(id).disabled = !editable;
      const draft = editorDraft();
      $('create-document').disabled = !editable || !draft.text || draft.count > 1500;
      $('export-retry').disabled = pending || exportPending || exportUncertain;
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
      const e = new Error(typeof result.detail === 'string' ? result.detail : 'Не удалось выполнить запрос. Повторите попытку.');
      e.status = response.status; throw e;
    }
    return result;
  }

  function safeHtml(html) {
    const parsed = new DOMParser().parseFromString(String(html || ''), 'text/html');
    const target = document.createElement('div');
    const allowed = new Set(['P', 'STRONG', 'EM', 'UL', 'OL', 'LI']);
    const blocked = new Set(['SCRIPT', 'STYLE', 'IFRAME', 'OBJECT', 'EMBED', 'SVG', 'MATH', 'FORM', 'INPUT', 'BUTTON', 'TEXTAREA', 'SELECT', 'TEMPLATE', 'LINK', 'META', 'BASE', 'NOSCRIPT']);
    function clone(node) {
      if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.textContent);
      if (node.nodeType !== Node.ELEMENT_NODE || blocked.has(node.tagName)) return null;
      if (/^H[1-6]$/.test(node.tagName)) {
        const p = document.createElement('p'), strong = document.createElement('strong');
        for (const child of node.childNodes) { const next = clone(child); if (next) strong.append(next); }
        p.append(strong); return p;
      }
      const tag = ({ B: 'STRONG', I: 'EM', DIV: 'P' })[node.tagName] || node.tagName;
      if (tag === 'BR') return document.createTextNode('\n');
      const result = allowed.has(tag) ? document.createElement(tag.toLowerCase()) : document.createDocumentFragment();
      for (const child of node.childNodes) { const next = clone(child); if (next) result.append(next); }
      return result;
    }
    for (const child of parsed.body.childNodes) { const next = clone(child); if (next) target.append(next); }
    return target;
  }

  function headlineParagraph(text) {
    const p = document.createElement('p'), strong = document.createElement('strong');
    strong.textContent = text; p.append(strong); return p;
  }

  async function copyRich(root, plain, message) {
    for (const el of root.querySelectorAll('*')) {
      el.style.fontFamily = 'Arial,sans-serif'; el.style.fontSize = '11pt'; el.style.lineHeight = '1.15';
      if (['P', 'UL', 'OL', 'LI'].includes(el.tagName)) { el.style.marginTop = '6pt'; el.style.marginBottom = '0'; }
      if (el.tagName === 'STRONG') el.style.fontWeight = 'bold';
    }
    const html = `<div style="font-family:Arial,sans-serif;font-size:11pt;line-height:1.15">${root.innerHTML}</div>`;
    await navigator.clipboard.write([new ClipboardItem({
      'text/html': new Blob([html], { type: 'text/html' }),
      'text/plain': new Blob([plain], { type: 'text/plain' }),
    })]);
    notice(message);
  }

  function combinedCount(index) {
    const item = variants()[index];
    if (!item || !Number.isInteger(item.body_chars) || item.body_chars < 0) return null;
    if (selections[index] < 0) return item.body_chars;
    const titleCount = job?.metadata?.headline_counts?.[selections[index]];
    if (!Number.isInteger(titleCount) || titleCount < 0) return null;
    return item.body_chars + titleCount + 1;
  }

  async function copyVariant(index) {
    if (job?.status !== 'succeeded' || pending) return;
    const count = combinedCount(index);
    if (count === null || count > 1500) { error('Вариант превышает лимит или его объем не определен. Повторите создание новости.'); return; }
    const item = variants()[index], root = document.createElement('div');
    const title = selections[index] >= 0 ? headlines()[selections[index]] : '';
    if (title) root.append(headlineParagraph(title));
    root.append(...safeHtml(item.html).childNodes);
    try { await copyRich(root, (title ? title + '\n\n' : '') + item.text, `Вариант ${index + 1} скопирован с оформлением.`); }
    catch { error('Не удалось скопировать. Разрешите доступ к буферу обмена или выделите текст вручную.'); }
  }

  const collapse = text => String(text || '').replace(/[\t\n\v\f\r \u001c-\u001f\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/gu, ' ').trim();

  function visibleText(root) {
    function text(node) {
      if (node.nodeType === Node.TEXT_NODE) return node.textContent;
      const body = Array.from(node.childNodes, text).join('');
      return ['P', 'UL', 'OL', 'LI', 'BR'].includes(node.tagName) ? ' ' + body + ' ' : body;
    }
    return collapse(text(root));
  }

  function editorDraft() {
    const root = safeHtml($('editor-body')?.innerHTML || '');
    const title = collapse($('editor-title')?.value || ''), text = visibleText(root);
    return { title, html: root.innerHTML, text, count: Array.from((title ? title + ' ' : '') + text).length };
  }

  function renderEditorCount() {
    const draft = editorDraft(), counter = $('editor-count');
    counter.classList.toggle('above-target', draft.count > 1200);
    counter.classList.toggle('over-limit', draft.count > 1500);
    counter.textContent = editorSelected ? `${draft.count} символов с пробелами вместе с заголовком · максимум 1500${draft.count > 1500 ? ' · сократите текст' : ''}` : '';
  }

  function resetExport() {
    clearTimeout(exportTimer); exportEpoch++; exportState = null; exportPending = false; exportUncertain = false;
    exportCheckedJob = ''; editorJob = ''; editorSelected = false; editorRange = null;
    if ($('editor-title')) $('editor-title').value = '';
    if ($('editor-body')) $('editor-body').replaceChildren();
  }

  function documentUrl(value) {
    try {
      const url = new URL(value);
      return url.protocol === 'https:' && url.hostname === 'docs.google.com' && /^\/document\/d\/[A-Za-z0-9_-]+(?:\/|$)/.test(url.pathname) && !url.username && !url.password ? url.href : '';
    } catch { return ''; }
  }

  function renderExport() {
    const ready = exportEnabled && job?.status === 'succeeded' && variants().length === 2 && headlines().length === 5;
    $('editor-section').hidden = !ready;
    const status = exportState?.status;
    const statuses = { queued: 'Документ в очереди.', writing: 'Готовлю документ…', exporting: 'Сохраняю документ в Google Docs…', done: 'Документ готов.', failed: 'Не удалось создать документ.' };
    $('export-result').hidden = !exportState && !exportUncertain && !exportPending;
    $('export-status').textContent = status === 'failed' ? exportState.error || statuses.failed : statuses[status] || (exportPending ? 'Отправляю новость…' : 'Проверяю состояние документа…');
    const url = status === 'done' ? documentUrl(exportState.url) : '';
    $('export-link').hidden = !url;
    if (url) $('export-link').href = url; else $('export-link').removeAttribute('href');
    $('export-retry').hidden = status !== 'failed' || exportState.retryable !== true;
    $('editor-hint').textContent = exportState ? 'Для этой пары новостей документ уже создается или создан. Для другого документа создайте новую пару новостей.' : 'Выберите один из двух вариантов выше. Здесь можно изменить заголовок и текст перед созданием документа.';
    renderEditorCount(); busy();
  }

  function scheduleExport(target, epoch) {
    clearTimeout(exportTimer);
    if (exportEnabled && job?.id === target && epoch === exportEpoch && (exportUncertain || ['queued', 'writing', 'exporting'].includes(exportState?.status))) {
      exportTimer = setTimeout(() => void refreshExport(target, epoch), 1500);
    }
  }

  async function refreshExport(target, epoch = exportEpoch) {
    clearTimeout(exportTimer);
    try {
      const result = await api('/export?job_id=' + encodeURIComponent(target));
      if (job?.id !== target || epoch !== exportEpoch || !exportEnabled) return;
      if (result !== null && (!result || !['queued', 'writing', 'exporting', 'done', 'failed'].includes(result.status))) throw new Error('Не удалось получить состояние документа.');
      exportState = result; exportUncertain = false;
    } catch (e) {
      if (job?.id !== target || epoch !== exportEpoch) return;
      if (e.status === 401) { signedOut(); return; }
      exportUncertain = true;
    }
    if (job?.id === target && epoch === exportEpoch) { renderExport(); scheduleExport(target, epoch); }
  }

  async function createExport(retry = false) {
    if (!exportEnabled || pending || exportPending || exportUncertain || job?.status !== 'succeeded') return;
    const draft = editorDraft();
    if (retry ? exportState?.status !== 'failed' || exportState.retryable !== true : Boolean(exportState) || !editorSelected || !draft.text || draft.count > 1500) return;
    const target = job.id, epoch = ++exportEpoch;
    clearTimeout(exportTimer); exportPending = true; clearMessages(); renderExport();
    try {
      const result = await api(retry ? '/export/retry' : '/export', 'POST', retry ? { job_id: target } : { job_id: target, title: draft.title, html: draft.html });
      if (job?.id !== target || epoch !== exportEpoch) return;
      if (!result || !['queued', 'writing', 'exporting', 'done', 'failed'].includes(result.status)) throw new Error('Не удалось получить состояние документа.');
      exportState = result; exportUncertain = false;
    } catch (e) {
      if (job?.id !== target || epoch !== exportEpoch) return;
      if (e.status === 401) { signedOut(); return; }
      error(e.message); exportUncertain = true;
      await refreshExport(target, epoch);
    } finally {
      if (job?.id === target && epoch === exportEpoch) { exportPending = false; renderExport(); scheduleExport(target, epoch); }
    }
  }

  function chooseVariant(index) {
    if (!exportEnabled || pending || exportPending || exportState || job?.status !== 'succeeded') return;
    $('editor-title').value = selections[index] >= 0 ? headlines()[selections[index]] : '';
    $('editor-body').replaceChildren(...safeHtml(variants()[index]?.html || '').childNodes);
    editorJob = job.id; editorSelected = true; editorRange = null;
    renderExport(); $('editor-section').scrollIntoView({ behavior: 'smooth', block: 'start' }); $('editor-title').focus({ preventScroll: true });
  }

  function rememberSelection() {
    const selection = window.getSelection();
    if (selection?.rangeCount && $('editor-body').contains(selection.anchorNode) && $('editor-body').contains(selection.focusNode)) editorRange = selection.getRangeAt(0).cloneRange();
  }

  function formatEditor(command) {
    if ($('editor-body').contentEditable !== 'true') return;
    $('editor-body').focus();
    if (editorRange) { const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(editorRange); }
    document.execCommand(command, false); rememberSelection(); updateEditor();
  }

  function updateEditor() {
    renderEditorCount(); busy();
    for (const [id, command] of [['editor-bold', 'bold'], ['editor-italic', 'italic']]) $(id).setAttribute('aria-pressed', String(document.queryCommandState(command)));
  }

  function insertPlainText(text) {
    const root = document.createElement('div');
    for (const line of String(text || '').replace(/\r\n?/g, '\n').split('\n')) { const p = document.createElement('p'); p.textContent = line; root.append(p); }
    document.execCommand('insertHTML', false, root.innerHTML); rememberSelection(); updateEditor();
  }

  function renderHeadlines() {
    $('headlines').replaceChildren();
    headlines().forEach((title, index) => {
      const li = document.createElement('li'), text = document.createElement('span'), button = document.createElement('button');
      text.textContent = title; button.type = 'button'; button.className = 'headline-copy';
      button.textContent = 'Копировать заголовок'; button.setAttribute('aria-label', `Копировать заголовок ${index + 1}`);
      button.addEventListener('click', async () => {
        const root = document.createElement('div'); root.append(headlineParagraph(title));
        try { await copyRich(root, title, `Заголовок ${index + 1} скопирован.`); }
        catch { error('Не удалось скопировать. Выделите заголовок вручную.'); }
      });
      li.append(text, button); $('headlines').append(li);
    });
    for (let i = 0; i < 2; i++) {
      const select = $('headline-select-' + i); select.replaceChildren(new Option('Без заголовка', '-1'));
      headlines().forEach((title, index) => select.append(new Option(title, String(index))));
      select.value = String(selections[i]);
    }
  }

  function renderVariant(index) {
    const item = variants()[index], title = selections[index] >= 0 ? headlines()[selections[index]] : '';
    const titleNode = $('variant-title-' + index); titleNode.replaceChildren(); titleNode.hidden = !title;
    if (title) { const strong = document.createElement('strong'); strong.textContent = title; titleNode.append(strong); }
    $('variant-' + index).replaceChildren(...safeHtml(item?.html || '').childNodes);
    const count = combinedCount(index), counter = $('char-count-' + index);
    counter.classList.toggle('above-target', count !== null && count > 1200);
    counter.classList.toggle('over-limit', count !== null && count > 1500);
    counter.textContent = count === null ? '' : `${count} символов с пробелами · ${title ? 'с выбранным заголовком' : 'без заголовка'}${count > 1200 ? ' · в пределах максимума 1500' : ''}`;
    if (count !== null && count > 1500) counter.textContent = `${count} символов · превышен максимум 1500`;
  }

  function render() {
    if (job?.id !== selectionJob) { selectionJob = job?.id || ''; selections = [-1, -1]; resetExport(); }
    $('progress').hidden = !active(); $('phase').textContent = active() ? job.phase || 'Готовлю новости…' : '';
    if (job && (active() || !$('source').value)) $('source').value = job.source || '';
    const ready = job?.status === 'succeeded' && variants().length === 2 && headlines().length === 5;
    $('result').hidden = !ready;
    if (ready) { renderHeadlines(); for (let i = 0; i < 2; i++) renderVariant(i); }
    else {
      $('headlines').replaceChildren();
      for (let i = 0; i < 2; i++) { $('variant-' + i).replaceChildren(); $('variant-title-' + i).replaceChildren(); $('char-count-' + i).textContent = ''; }
    }
    if (job?.status === 'failed') error(job.error || 'Не удалось создать новости. Повторите попытку.');
    if (job?.status === 'succeeded' && !ready) error('Ответ получен не полностью. Повторите создание новости.');
    $('source-count').textContent = `${$('source').value.length.toLocaleString('ru-RU')} / 60 000 символов ТЗ`;
    renderExport();
  }

  function clearClient() {
    clearTimeout(timer); version++; csrf = ''; job = null; loaded = false; selections = [-1, -1]; selectionJob = '';
    resetExport(); exportEnabled = false;
    if ($('source')) $('source').value = '';
    if ($('result')) { $('result').hidden = true; $('headlines').replaceChildren(); for (let i = 0; i < 2; i++) { $('variant-' + i).replaceChildren(); $('variant-title-' + i).replaceChildren(); } }
    for (const id of ['password', 'account-current', 'account-password', 'account-confirm']) if ($(id)) $(id).value = '';
  }

  function signedOut() { clearClient(); location.replace(base + '/login'); }

  async function load() {
    const current = ++version; clearTimeout(timer);
    try {
      const result = await api('/state'); if (current !== version) return;
      csrf = result.csrf_token; job = result.job || null; exportEnabled = result.export_enabled === true; loaded = true; render();
      if (exportEnabled && job?.status === 'succeeded' && exportCheckedJob !== job.id) {
        exportCheckedJob = job.id; exportUncertain = true; renderExport(); void refreshExport(job.id);
      }
    } catch (e) {
      if (current !== version) return;
      if (e.status === 401) { signedOut(); return; } error(e.message); busy();
    }
    if (active()) timer = setTimeout(() => void load(), 1500);
  }

  if (isLogin) {
    api('/account').then(() => location.replace(base + '/')).catch(() => {});
    $('login-form').addEventListener('submit', async event => {
      event.preventDefault(); if (pending) return; pending = true; clearMessages(); busy();
      try { await api('/login', 'POST', { login: $('login').value.trim(), password: $('password').value }); location.replace(base + '/'); }
      catch (e) { error(e.message); }
      finally { $('password').value = ''; pending = false; busy(); }
    });
    return;
  }

  $('generate-form').addEventListener('submit', async event => {
    event.preventDefault(); if (pending || active() || !loaded) return;
    pending = true; clearMessages(); busy();
    try { await api('/generate', 'POST', { source: $('source').value.trim() }); await load(); }
    catch (e) { if (e.status === 401) signedOut(); else error(e.message); }
    finally { pending = false; busy(); }
  });
  $('source').addEventListener('input', () => { $('source-count').textContent = `${$('source').value.length.toLocaleString('ru-RU')} / 60 000 символов ТЗ`; });
  for (let i = 0; i < 2; i++) {
    $('headline-select-' + i).addEventListener('change', () => {
      const next = Number($('headline-select-' + i).value); selections[i] = Number.isInteger(next) && next >= 0 && next < 5 ? next : -1;
      renderVariant(i); busy();
    });
    $('copy-variant-' + i).addEventListener('click', () => void copyVariant(i));
    $('select-variant-' + i).addEventListener('click', () => chooseVariant(i));
  }
  $('editor-title').addEventListener('input', updateEditor);
  $('editor-body').addEventListener('input', updateEditor);
  $('editor-body').addEventListener('keyup', () => { rememberSelection(); updateEditor(); });
  $('editor-body').addEventListener('mouseup', rememberSelection);
  $('editor-body').addEventListener('paste', event => {
    event.preventDefault();
    if ($('editor-body').contentEditable === 'true') insertPlainText(event.clipboardData?.getData('text/plain') || '');
  });
  $('editor-body').addEventListener('drop', event => {
    event.preventDefault();
    if ($('editor-body').contentEditable === 'true') insertPlainText(event.dataTransfer?.getData('text/plain') || '');
  });
  for (const [id, command] of [['editor-bold', 'bold'], ['editor-italic', 'italic']]) {
    $(id).addEventListener('mousedown', event => event.preventDefault());
    $(id).addEventListener('click', () => formatEditor(command));
  }
  $('create-document').addEventListener('click', () => void createExport());
  $('export-retry').addEventListener('click', () => void createExport(true));
  $('logout').addEventListener('click', async () => {
    if (pending) return; pending = true; clearTimeout(timer); clearTimeout(exportTimer); exportEpoch++; version++; clearMessages(); busy();
    try { await api('/reset', 'POST'); await api('/logout', 'POST'); signedOut(); }
    catch (e) { if (e.status === 401) signedOut(); else { error(e.message); pending = false; busy(); if (active()) timer = setTimeout(() => void load(), 1500); scheduleExport(job?.id, exportEpoch); } }
  });
  let sharedPassword = false;
  $('account-form').addEventListener('submit', async event => {
    event.preventDefault(); if (pending || active() || !loaded || !accountLoaded) return; clearMessages();
    if (!sharedPassword && $('account-password').value !== $('account-confirm').value) { error('Пароли не совпадают.'); return; }
    pending = true; busy();
    try { await api('/account', 'POST', { login: $('account-login').value.trim(), current_password: $('account-current').value, ...(!sharedPassword ? {password: $('account-password').value} : {}) }); signedOut(); }
    catch (e) { if (e.status === 401) signedOut(); else error(e.message); }
    finally { for (const id of ['account-current', 'account-password', 'account-confirm']) $(id).value = ''; pending = false; busy(); }
  });
  api('/account').then(data => {
    $('account-login').value = data.login;
    sharedPassword = data.site_password_active === true;
    $('shared-password-info').hidden = !sharedPassword;
    $('account-summary').textContent = sharedPassword ? 'Логин' : 'Логин и пароль';
    $('account-submit').textContent = sharedPassword ? 'Сохранить логин' : 'Сохранить логин и пароль';
    for (const id of ['account-password', 'account-confirm']) {
      $(id).required = !sharedPassword;
      $(id).parentElement.hidden = sharedPassword;
    }
    accountLoaded = true;
    busy();
  }).catch(e => { if (e.status !== 401) error(e.message); });
  busy(); void load();
})();
