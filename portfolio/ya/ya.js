(() => {
  'use strict';
  const base = '/blog/ya', $ = id => document.getElementById(id);
  let csrf = '', job = null, timer, pending = false, version = 0;
  const active = () => job && ['queued','running'].includes(job.status);
  const error = message => { $('error').textContent = message; $('error').hidden = false; };
  const notice = message => { $('notice').textContent = message; $('notice').hidden = false; };
  const clear = () => { $('error').hidden = true; $('notice').hidden = true; };
  function busy() {
    document.querySelectorAll('form button,form input,form textarea').forEach(el => el.disabled = pending || Boolean(active()));
    if ($('logout')) $('logout').disabled = pending;
  }
  async function api(path, method = 'GET', data) {
    const response = await fetch(base + '/api' + path, {method, credentials:'same-origin', cache:'no-store', headers:{'Content-Type':'application/json',...(csrf ? {'X-CSRF-Token':csrf}: {})}, body:data === undefined ? undefined : JSON.stringify(data)});
    let result; try { result = await response.json(); } catch { result = {}; }
    if (!response.ok) { const e = new Error(typeof result.detail === 'string' ? result.detail : 'Не удалось выполнить запрос. Повторите попытку.'); e.status=response.status; throw e; }
    return result;
  }
  function safeHtml(html) {
    const parsed = new DOMParser().parseFromString(String(html), 'text/html'), target = document.createElement('div');
    const allowed = new Set(['H3','P','EM','STRONG','UL','OL','LI']);
    const blocked = new Set(['SCRIPT','STYLE','IFRAME','OBJECT','EMBED','SVG','MATH','FORM','INPUT','BUTTON','TEMPLATE','LINK','META','BASE']);
    function clone(node) {
      if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.textContent);
      if (node.nodeType !== Node.ELEMENT_NODE || blocked.has(node.tagName)) return null;
      const heading = /^H[1-6]$/.test(node.tagName);
      const result = heading ? document.createElement('h3') : allowed.has(node.tagName) ? document.createElement(node.tagName.toLowerCase()) : document.createDocumentFragment();
      for (const child of node.childNodes) { const next = clone(child); if (next) result.append(next); }
      return result;
    }
    for (const child of parsed.body.childNodes) { const next=clone(child); if(next)target.append(next); }
    return target;
  }
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); notice('Скопировано.'); } catch { error('Не удалось скопировать. Выделите текст вручную.'); }
  }
  function options(id, items) {
    $(id).replaceChildren();
    for (const text of items || []) {
      const li = document.createElement('li'), value = document.createElement('span'), button=document.createElement('button');
      value.textContent=text; button.textContent='Копировать'; button.type='button'; button.setAttribute('aria-label','Копировать: ' + text);
      button.addEventListener('click', () => void copyText(text)); li.append(value,button); $(id).append(li);
    }
  }
  function render() {
    $('progress').hidden = !active(); $('phase').textContent = active() ? job.phase : '';
    if (job && (active() || !$('source').value)) $('source').value=job.source;
    const ready=job && job.status==='succeeded'; $('result').hidden=!ready;
    $('article').replaceChildren(...safeHtml(ready ? job.html : '').childNodes);
    options('headlines',ready ? job.metadata.suggestions.headlines : []); options('banners',ready ? job.metadata.suggestions.banners : []);
    $('char-count').textContent=ready ? `${job.metadata.length.char_count} символов с пробелами · только статья с подзаголовками` : '';
    if (job?.status==='failed') error(job.error || 'Не удалось создать статью. Повторите попытку.');
    $('source-count').textContent=`${$('source').value.length.toLocaleString('ru-RU')} / 60 000 символов исходника`;
    busy();
  }
  async function load() {
    const current=++version; clearTimeout(timer);
    try {
      const result=await api('/state'); if(current!==version)return;
      csrf=result.csrf_token; job=result.job; render();
    } catch(e) {
      if(e.status===401){location.replace(base+'/login');return;} error(e.message);
    }
    if(active())timer=setTimeout(()=>void load(),1500);
  }
  if($('login-form')) {
    api('/account').then(()=>location.replace(base+'/')).catch(()=>{});
    $('login-form').addEventListener('submit',async event=>{
      event.preventDefault();if(pending)return;pending=true;clear();busy();
      try{await api('/login','POST',{login:$('login').value.trim(),password:$('password').value});location.replace(base+'/');}
      catch(e){error(e.message);}finally{$('password').value='';pending=false;busy();}
    });return;
  }
  $('generate-form').addEventListener('submit',async event=>{
    event.preventDefault();if(pending||active())return;pending=true;clear();busy();
    try{await api('/generate','POST',{source:$('source').value.trim()});await load();}
    catch(e){if(e.status===401)location.replace(base+'/login');else error(e.message);}finally{pending=false;busy();}
  });
  $('source').addEventListener('input',()=>{$('source-count').textContent=`${$('source').value.length.toLocaleString('ru-RU')} / 60 000 символов исходника`;});
  $('copy-article').addEventListener('click',async()=>{
    if(!job||job.status!=='succeeded')return;
    try {
      const safe=safeHtml(job.html);
      for(const el of safe.querySelectorAll('*')) {
        el.style.fontFamily='Arial,sans-serif';el.style.fontSize='11pt';el.style.lineHeight='1.15';
        if (['H3','P','UL','OL','LI'].includes(el.tagName)) {el.style.marginTop='6pt';el.style.marginBottom='0';}
        if (el.tagName==='H3') el.style.fontWeight='bold';
      }
      const html=`<div style="font-family:Arial,sans-serif;font-size:11pt;line-height:1.15">${safe.innerHTML}</div>`;
      await navigator.clipboard.write([new ClipboardItem({'text/html':new Blob([html],{type:'text/html'}),'text/plain':new Blob([job.text],{type:'text/plain'})})]);notice('Статья скопирована с оформлением.');
    } catch { error('Не удалось скопировать. Выделите текст вручную.'); }
  });
  $('logout').addEventListener('click',async()=>{
    if(pending)return;pending=true;clearTimeout(timer);version++;busy();
    try {await api('/reset','POST');await api('/logout','POST');$('source').value='';$('article').replaceChildren();location.replace(base+'/login');}
    catch(e){error(e.message);pending=false;busy();}
  });
  let sharedPassword = false;
  $('account-form').addEventListener('submit',async event=>{
    event.preventDefault();if(pending||active())return;clear();
    if (!sharedPassword && $('account-password').value!==$('account-confirm').value){error('Пароли не совпадают.');return;}
    pending=true;busy();
    try{await api('/account','POST',{login:$('account-login').value.trim(),current_password:$('account-current').value, ...(!sharedPassword ? {password: $('account-password').value} : {})});location.replace(base+'/login');}
    catch(e){error(e.message);}finally{for(const id of ['account-current','account-password','account-confirm'])$(id).value='';pending=false;busy();}
  });
  api('/account').then(data=>{
    $('account-login').value=data.login;
    sharedPassword = data.site_password_active === true;
    $('shared-password-info').hidden = !sharedPassword;
    $('account-summary').textContent = sharedPassword ? 'Логин' : 'Логин и пароль';
    $('account-submit').textContent = sharedPassword ? 'Сохранить логин' : 'Сохранить логин и пароль';
    for (const id of ['account-password', 'account-confirm']) {
      $(id).required = !sharedPassword;
      $(id).parentElement.hidden = sharedPassword;
    }
  }).catch(()=>{});
  void load();
})();
