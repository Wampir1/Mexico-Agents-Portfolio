import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import DOMPurify from 'dompurify';
import { ArrowDown, ArrowRight, Check, ChevronRight, Copy, ExternalLink, FileText, Globe2, Layers3, LoaderCircle, LogOut, Newspaper, Search, ShieldCheck, Sparkles } from 'lucide-react';
import './styles.css';

type Runtime = {basePath?: string; login?: string; guest?: boolean; expiresAt?: string; guestAccessEnabled?: boolean; siteAccessEnabled?: boolean};
const runtime = (window as Window & {__MEXICO_CONFIG__?: Runtime}).__MEXICO_CONFIG__ || {};
const BASE = runtime.basePath || (location.pathname.startsWith('/mexico_agents/guest') ? '/mexico_agents/guest' : '/mexico_agents');
const DEFAULT_LOGIN = runtime.login || 'editor';
type Card = { id: string; title: string; publisher: string; url: string; bullets: string[]; significance: string; technical: boolean; published_at?: string };
type Article = { html: string; text: string; source_url: string; technical: boolean; published_at?: string };
type Job = { id: string; kind: string; status: string; phase: string; error?: string; created_at: string; events: { phase: string; at: string }[] };
type State = { login: string; brand: string; csrf_token: string; mode: string; site_password_active?: boolean; workspace: { cards: Card[]; selected_id: string | null; results: { en?: Article; sp?: Article } }; job: Job | null; search_report?: { started_at: string; window_start: string; explanation: string; read_count: number; skipped_count: number; feeds: { id: string; publisher: string; status: string; error?: string }[] } | null };
class ApiError extends Error { constructor(message: string, public status: number) { super(message); } }
async function api(path: string, method = 'GET', body?: unknown, csrf?: string) {
  let response: Response;
  try { response = await fetch(`${BASE}/api${path}`, { method, credentials: 'same-origin', headers: { 'Content-Type': 'application/json', ...(csrf ? { 'X-CSRF-Token': csrf } : {}) }, ...(body ? { body: JSON.stringify(body) } : {}) }); }
  catch { throw new ApiError('Нет связи с кабинетом. Соединение будет проверено автоматически.', 0); }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiError(typeof data.detail === 'string' ? data.detail : data.detail?.message || 'Не удалось выполнить действие. Повторите попытку.', response.status);
  return data;
}
function sourceUrl(value: string) { try { const u = new URL(value); return ['https:', 'http:'].includes(u.protocol) ? u.href : undefined; } catch { return undefined; } }
function cleanHtml(value: string) {
  const safe = DOMPurify.sanitize(value, { ALLOWED_TAGS: ['h1', 'h2', 'h3', 'h4', 'p', 'em', 'strong', 'ul', 'ol', 'li', 'br', 'blockquote'], ALLOWED_ATTR: [] });
  const doc = new DOMParser().parseFromString(safe, 'text/html');
  doc.querySelectorAll('h1,h2,h3,h4').forEach((el, index) => {
    const heading = doc.createElement(index === 0 ? 'h1' : 'h2');
    heading.innerHTML = el.innerHTML;
    el.replaceWith(heading);
  });
  return doc.body.innerHTML;
}

function App() {
  const [data, setData] = useState<State | null>(null);
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const [error, setError] = useState('');
  const [networkError, setNetworkError] = useState('');
  const [pending, setPending] = useState(false);
  const [login, setLogin] = useState(DEFAULT_LOGIN);
  const [password, setPassword] = useState('');
  const [notice, setNotice] = useState('');
  const [expired, setExpired] = useState(false);
  const alive = useRef(true);
  const load = useCallback(async () => {
    try {
      const value = await api('/state');
      if (!alive.current) return;
      setData(value); setAuthenticated(true); setNetworkError('');
      if (location.pathname.endsWith('/login')) history.replaceState({}, '', BASE + '/' + (location.hash === '#site-access' ? location.hash : ''));
    } catch (e) {
      if (!alive.current) return;
      if (e instanceof ApiError && ([401,410].includes(e.status))) { if(e.status===410){setExpired(true);setNotice('');setPassword('');} setAuthenticated(false); setData(null); history.replaceState({}, '', BASE + '/login' + (['#site-access', '#password-saved'].includes(location.hash) ? location.hash : '')); }
      else setNetworkError((e as Error).message);
    }
  }, []);
  useEffect(() => {
    alive.current = true; void load();
    const timer = window.setInterval(() => void load(), 1000);
    return () => { alive.current = false; clearInterval(timer); };
  }, [load]);
  useEffect(() => { if (!notice) return; const t = setTimeout(() => setNotice(''), 3500); return () => clearTimeout(t); }, [notice]);
  async function submitLogin(e: React.FormEvent) {
    e.preventDefault(); if (pending) return; setPending(true); setError('');
    try { await api('/login', 'POST', { login, password }); setPassword(''); await load(); }
    catch (e) { setError((e as Error).message); }
    finally { setPending(false); }
  }
  async function action(path: string, body?: unknown) {
    if (pending || !data) return;
    setPending(true); setError('');
    try { await api(path, 'POST', body, data.csrf_token); await load(); }
    catch (e) { setError((e as Error).message); if (e instanceof ApiError && e.status === 401) await load(); }
    finally { setPending(false); }
  }
  async function logout() {
    if (!data || pending) return;
    setPending(true); setError('');
    try { await api('/logout', 'POST', undefined, data.csrf_token); setAuthenticated(false); setData(null); history.replaceState({}, '', BASE + '/login'); }
    catch (e) { setError((e as Error).message); }
    finally { setPending(false); }
  }
  async function copy(article: Article) {
    setNotice('');
    try {
      if (typeof ClipboardItem !== 'undefined' && navigator.clipboard?.write) {
        const doc = new DOMParser().parseFromString(cleanHtml(article.html), 'text/html');
        doc.querySelectorAll('p,ul,ol,blockquote,h1,h2').forEach(el => el.setAttribute('style', 'font-family:Arial,sans-serif;font-size:11pt;line-height:1.15;margin:6pt 0 0;'));
        doc.querySelectorAll('h1,h2').forEach(el => el.setAttribute('style', el.getAttribute('style') + 'font-weight:bold;'));
        doc.querySelectorAll('blockquote').forEach(el => el.setAttribute('style', el.getAttribute('style') + 'font-style:italic;'));
        const html = `<div style="font-family:Arial,sans-serif;font-size:11pt;line-height:1.15;">${doc.body.innerHTML}</div>`;
        await navigator.clipboard.write([new ClipboardItem({ 'text/html': new Blob([html], { type: 'text/html' }), 'text/plain': new Blob([article.text], { type: 'text/plain' }) })]);
        setNotice('Скопированы HTML с форматированием и обычный текст');
      } else { setError('Этот браузер не поддерживает копирование с оформлением. Откройте кабинет в современном Chrome или Edge.'); }
    } catch { setError('Браузер не разрешил копирование. Разрешите доступ к буферу обмена и повторите.'); }
  }
  const job = data?.job;
  const busy = pending || (!!job && ['queued', 'running'].includes(job.status));
  const cards = data?.workspace.cards || [];
  const selected = data?.workspace.selected_id;
  const hasResults = !!data?.workspace.results.en && !!data?.workspace.results.sp;
  const canRetry = job?.kind === 'generate' && job.status === 'failed' && !!selected;
  const status = busy ? job?.phase || 'Сохраняю задание…' : 'Требуется ручной повтор';

  if (expired) return <main className="expired-guest"><Brand/><h1>Гостевой доступ завершён</h1><p>Срок действия этой учётной записи истёк.</p></main>;
  if (authenticated === null) return <div className="loading-screen"><LoaderCircle className="spin"/><p>{networkError || 'Открываю рабочее пространство…'}</p></div>;
  if (!authenticated) return <div className="login-page"><div className="login-story"><Brand/><div><span className="eyebrow">MEXICO AGENTS</span><h1>Важное событие.<br/>Два языка.<br/><span>Один кабинет.</span></h1><p>Рабочее пространство для материалов об экономике Мексики.</p></div><span className="login-foot"><ShieldCheck size={16}/> Доступ только для вашей команды</span></div><main className="login-side"><form onSubmit={submitLogin} className="login-form"><span className="mini-logo"><Layers3 size={24}/></span><h2>С возвращением</h2><p>Войдите в свой рабочий кабинет.</p>{location.hash === '#password-saved' && <p role="status">Общий пароль сохранен. Войдите с ним.</p>}<label htmlFor="login">Логин</label><input id="login" name="username" autoComplete="username" value={login} onChange={e => setLogin(e.target.value)} required/><label htmlFor="password">Пароль</label><input id="password" name="password" type="password" autoComplete="current-password" value={password} onChange={e => setPassword(e.target.value)} required/>{(error || networkError) && <p className="error" role="alert">{error || networkError}</p>}<button className="primary" disabled={pending}>{pending ? <LoaderCircle className="spin" size={18}/> : <ArrowRight size={18}/>} Войти в кабинет</button><p className="login-note">Личный доступ · без регистрации</p></form></main></div>;

  return <div className="app-shell"><aside className="sidebar"><Brand name={data?.brand}/><div className="workspace-label">ВАШЕ ПРОСТРАНСТВО</div><a className="nav-item active" href={`${BASE}/`}><Layers3 size={19}/> Материалы <ChevronRight size={15}/></a>{runtime.siteAccessEnabled && <a className="nav-item" href="#site-access" onClick={() => { const panel = document.querySelector<HTMLDetailsElement>('#site-access'); if (panel) panel.open = true; }}><ShieldCheck size={19}/> Общий пароль <ChevronRight size={15}/></a>}<div className="sidebar-context"><Globe2 size={21}/><strong>Фокус на Мексике</strong><span>Отбор событий.<br/>Материалы на EN и SP.</span><div className="country-mark">MX <span>●</span></div></div><div className="sidebar-bottom"><span className="avatar">{(data?.login || DEFAULT_LOGIN)[0]}</span><div><strong>{data?.login || DEFAULT_LOGIN}</strong><small>Личный кабинет</small></div><button className="icon-button" title="Выйти" aria-label="Выйти" onClick={() => void logout()} disabled={pending}><LogOut size={18}/></button></div></aside><div className="main-wrap"><header className="topbar"><span>Рабочее пространство <ChevronRight size={14}/> <strong>Материалы</strong></span><span className="private-label"><ShieldCheck size={14}/> Закрытый доступ</span></header><main className="content"><div className="page-intro"><div><div className="eyebrow"><span className="green-dot"/> MEXICO AGENTS</div><h1>От события — к материалу<span>.</span></h1></div><div className="edition"><Globe2 size={20}/><div>Экономика Мексики<small>EN / SP</small></div></div></div>{runtime.guest && runtime.expiresAt && <p className="guest-expiry" role="status">Гостевой доступ до {new Date(runtime.expiresAt).toLocaleString('ru-RU', {timeZone: 'Europe/Sofia'})} (София).</p>}<div className="workflow"><Step n="01" title="Найдите событие" text="Последние 8 часов · до 3 тем" active={!selected}/><ChevronRight/><Step n="02" title="Выберите материал" text="Одна тема для вашей статьи" active={!!selected && !hasResults}/><ChevronRight/><Step n="03" title="Заберите результат" text="Английский и испанский" active={hasResults}/></div>{(error || networkError || job?.error || canRetry) && <div className="error" role="alert">{error || networkError || job?.error || 'Не удалось написать материал.'}{canRetry && <div><button className="secondary" disabled={busy || !!networkError} onClick={() => void action('/select', { card_id: selected })}><ArrowRight size={14}/>Попробовать ещё раз</button><p>Повтор запускается только по вашей кнопке.</p></div>}</div>}<section className="news-section" aria-labelledby="news-heading"><div className="section-top"><div><span className="eyebrow subtle">01 / ОТБОР МАТЕРИАЛОВ</span><h2 id="news-heading">Что происходит в Мексике</h2></div><button className="primary search-button" disabled={busy || !!networkError} onClick={() => void action('/search')}>{busy && job?.kind === 'search' ? <LoaderCircle size={17} className="spin"/> : <Search size={17}/>}Запустить поиск материалов</button></div>{(busy || job?.status === 'failed') && <div className="status-line" role="status" aria-live="polite"><span className={busy ? 'green-dot pulse' : 'status-dot'}/>{status}<span className="status-meta">{job ? `Задание ${job.id.slice(0, 8)} · ${job.kind === 'generate' ? 'OpenAI · EN / SP' : 'RSS / OpenAI'}` : ''}</span></div>}{busy && job && <div className="phase-list">{(job.kind === 'generate' ? ['Готовлю исходный материал', 'Пишу статью и перевод', 'Сохраняю результат'] : ['Изучаю ленты RSS', 'Выбираю самые важные материалы', 'Готовлю резюме']).map(phase => <span key={phase} className={job.phase === phase ? 'current' : ''}>{job.events.some(e => e.phase === phase) ? <Check size={13}/> : <span className="phase-dot"/>}{phase}</span>)}</div>}<SearchReport report={data?.search_report} busy={busy}/><div className="cards">{[0, 1, 2].map(i => <NewsCard key={cards[i]?.id || i} index={i} card={cards[i]} busy={busy || !!networkError || (selected === cards[i]?.id && (hasResults || job?.kind === 'generate'))} selected={selected === cards[i]?.id} choose={() => void action('/select', { card_id: cards[i].id })}/>)}</div></section><div className="connector"><span/><ArrowDown size={16}/><span/></div><section aria-labelledby="results-heading"><div className="section-top result-top"><div><span className="eyebrow subtle">02 / ВАШ РЕЗУЛЬТАТ</span><h2 id="results-heading">Одна история. Два языка.</h2></div><span className="readonly-label"><ShieldCheck size={14}/> Только для чтения</span></div><div className="results-grid">{(['en', 'sp'] as const).map(lang => { const article = data?.workspace.results[lang]; return <article className="result-card" key={lang}><div className="result-header"><span className="language-chip">{lang.toUpperCase()}</span><div><h3>Ваш материал ({lang.toUpperCase()})</h3><span>{lang === 'en' ? 'English version' : 'Versión en español'}</span></div>{article && <span className="result-ready"><Check size={14}/> Готово</span>}</div><div className="source-row">{article ? <a href={sourceUrl(article.source_url)} target="_blank" rel="noreferrer">Оригинал <ExternalLink size={12}/></a> : selected ? <a href={sourceUrl(cards.find(c => c.id === selected)?.url || '')} target="_blank" rel="noreferrer">Оригинал выбранной темы <ExternalLink size={12}/></a> : <span>Ссылка на оригинал появится здесь</span>}</div>{article ? <div className="article-body" role="textbox" aria-readonly="true" aria-label={`Ваш материал (${lang.toUpperCase()})`} tabIndex={0} dangerouslySetInnerHTML={{ __html: cleanHtml(article.html) }}/> : <div className="article-empty" role="textbox" aria-readonly="true" aria-label={`Ваш материал (${lang.toUpperCase()})`}><FileText size={28} strokeWidth={1.3}/><strong>Здесь появится ваш материал</strong><p>{busy && job?.kind === 'generate' ? 'OpenAI пишет статью и перевод. Можно оставить кабинет открытым или вернуться позже.' : canRetry ? 'Материал пока не готов. Повторите написание выбранной темы кнопкой выше.' : 'Выберите тему — статья и перевод появятся здесь.'}</p><div className="paper-lines"><i/><i/><i/></div></div>}<div className="copy-bar"><button className="secondary rich-copy" disabled={!article} onClick={() => article && void copy(article)}><Copy size={18}/>Копировать</button></div></article>; })}</div></section>{runtime.siteAccessEnabled && data && <SiteAccess csrf={data.csrf_token}/>}{!runtime.guest && data && !data.site_password_active && <NewsAccess csrf={data.csrf_token}/>}{!runtime.guest && data && !data.site_password_active && <YAAccess csrf={data.csrf_token}/>}{!runtime.guest && data && !data.site_password_active && <BlogAccess csrf={data.csrf_token}/>}{runtime.guestAccessEnabled && data && <GuestAccess csrf={data.csrf_token}/>}<footer><span>{data?.brand && <>{data.brand} <span className="footer-dot">·</span> </>}Mexico Agents</span><span>Создано для осмысленной работы с новостями <Sparkles size={12}/></span></footer></main></div>{notice && <div className="toast" role="status"><Check size={18}/>{notice}</div>}</div>;
}
function Brand({ name }: { name?: string }) { return <div className="brand"><span className="brand-symbol" aria-hidden="true">{name?.[0] || "M"}</span><span>{name || "Mexico Agents"}{name && <small>MEXICO AGENTS</small>}</span></div>; }

type SiteAccessInfo = { active: boolean; logins: Record<'mexico' | 'blog' | 'ya' | 'news', string | null> };
const siteLoginNames = { mexico: 'Mexico Agents', blog: 'Статьи для блога', ya: 'Статьи Я', news: 'News' };

function SiteAccess({csrf}: {csrf: string}) {
  const [info, setInfo] = useState<SiteAccessInfo | null>(null);
  const [current, setCurrent] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState('');
  const [pending, setPending] = useState(false);
  const panel = useRef<HTMLDetailsElement>(null);

  useEffect(() => {
    if (location.hash === '#site-access' && panel.current) {
      panel.current.open = true;
      panel.current.scrollIntoView();
    }
  }, []);

  async function load() {
    try { setInfo(await api('/site-access')); setError(''); }
    catch (error) { setError((error as Error).message); }
  }

  async function save(event: React.FormEvent) {
    event.preventDefault();
    if (!info || pending) return;
    setError('');
    if (password !== confirm) {
      setError('Новые пароли не совпадают.');
      return;
    }
    setPending(true);
    try {
      await api('/site-access', 'POST', {current_password: current, password, confirm}, csrf);
      location.replace(BASE + '/login#password-saved');
    } catch (error) { setError((error as Error).message); }
    finally {
      setCurrent('');
      setPassword('');
      setConfirm('');
      setPending(false);
    }
  }

  const unavailable = !info || Object.values(info.logins).some(login => login === null);
  return <details className="guest-access" id="site-access" ref={panel} onToggle={event => {
    if (event.currentTarget.open && !info) void load();
  }}>
    <summary>Общий пароль для сайта</summary>
    <p>Этот пароль действует во всех семи разделах сайта. Для входа в «Прочее» используйте логин Mexico Agents. После сохранения войдите в разделы заново.</p>
    {info && <>
      <p>{info.active ? 'Общий пароль уже включен.' : 'Сейчас у разделов отдельные пароли.'}</p>
      <ul>{Object.entries(siteLoginNames).map(([key, title]) => <li key={key}>{title} — <strong>{info.logins[key as keyof SiteAccessInfo['logins']] || 'логин не настроен'}</strong></li>)}</ul>
    </>}
    <form onSubmit={save}>
      <label>{info?.active ? 'Текущий общий пароль' : 'Текущий пароль Mexico Agents'}<input type="password" name="current-password" autoComplete="current-password" value={current} onChange={event => setCurrent(event.target.value)} required maxLength={1024} disabled={pending || unavailable}/></label>
      <label>Новый общий пароль (от 12 символов)<input type="password" name="new-password" autoComplete="new-password" value={password} onChange={event => setPassword(event.target.value)} required minLength={12} maxLength={1024} disabled={pending || unavailable}/></label>
      <label>Повторите новый пароль<input type="password" autoComplete="new-password" value={confirm} onChange={event => setConfirm(event.target.value)} required minLength={12} maxLength={1024} disabled={pending || unavailable}/></label>
      <button className="secondary" disabled={pending || unavailable}>{pending ? 'Сохраняю…' : 'Сохранить общий пароль'}</button>
    </form>
    {error && <p role="alert">{error}</p>}
  </details>;
}

function NewsAccess({csrf}: {csrf: string}) {
  const [login, setLogin] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [message, setMessage] = useState('');
  const [pending, setPending] = useState(false);
  const [loaded, setLoaded] = useState(false);
  async function load() {
    try { const data = await api('/news-access'); setLogin(data.login || 'editor'); setLoaded(true); }
    catch { setMessage('Не удалось загрузить настройки.'); }
  }
  async function save(event: React.FormEvent) {
    event.preventDefault(); setMessage('');
    if (password !== confirm) { setMessage('Пароли не совпадают.'); return; }
    setPending(true);
    try {
      await api('/news-access', 'POST', {login, password}, csrf);
      setMessage('Логин и пароль сохранены. Откройте News и войдите.');
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Не удалось сохранить доступ.'); }
    finally { setPending(false); setPassword(''); setConfirm(''); }
  }
  return <details className="guest-access" id="news-access" onToggle={event => {if (event.currentTarget.open && !loaded) void load();}}>
    <summary>Доступ к News</summary>
    <p>Задайте отдельные логин и пароль для нового раздела. Сохранение завершит прежние сессии только этого раздела.</p>
    <form onSubmit={event => void save(event)}>
      <label>Логин для News<input name="news-username" autoComplete="username" disabled={pending || !loaded} required maxLength={100} value={login} onChange={event => setLogin(event.target.value)}/></label>
      <label>Пароль для News<input type="password" name="news-password" autoComplete="new-password" disabled={pending || !loaded} required minLength={12} maxLength={1024} value={password} onChange={event => setPassword(event.target.value)}/></label>
      <label>Повторите пароль для News<input type="password" autoComplete="new-password" disabled={pending || !loaded} required minLength={12} maxLength={1024} value={confirm} onChange={event => setConfirm(event.target.value)}/></label>
      <p>Минимум 12 символов.</p><button className="secondary" disabled={pending || !loaded}>Сохранить доступ к News</button>
    </form>
    <a href="/blog/news/" target="_blank" rel="noreferrer">Открыть News</a>
    {message && <p role="status">{message}</p>}
  </details>;
}

function YAAccess({csrf}: {csrf: string}) {
  const [login, setLogin] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [message, setMessage] = useState('');
  const [pending, setPending] = useState(false);
  const [loaded, setLoaded] = useState(false);
  async function load() {
    try { const data = await api('/ya-access'); setLogin(data.login || 'editor'); setLoaded(true); }
    catch { setMessage('Не удалось загрузить настройки.'); }
  }
  async function save(event: React.FormEvent) {
    event.preventDefault(); setMessage('');
    if (password !== confirm) { setMessage('Пароли не совпадают.'); return; }
    setPending(true);
    try {
      await api('/ya-access', 'POST', {login, password}, csrf);
      setMessage('Логин и пароль сохранены. Откройте «Статьи Я» и войдите.');
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Не удалось сохранить доступ.'); }
    finally { setPending(false); setPassword(''); setConfirm(''); }
  }
  return <details className="guest-access" id="ya-access" onToggle={event => {if (event.currentTarget.open && !loaded) void load();}}>
    <summary>Доступ к «Статьи Я»</summary>
    <p>Задайте отдельные логин и пароль для нового раздела. Сохранение завершит прежние сессии только этого раздела.</p>
    <form onSubmit={event => void save(event)}>
      <label>Логин для «Статьи Я»<input name="ya-username" autoComplete="username" disabled={pending || !loaded} required maxLength={100} value={login} onChange={event => setLogin(event.target.value)}/></label>
      <label>Пароль для «Статьи Я»<input type="password" name="ya-password" autoComplete="new-password" disabled={pending || !loaded} required minLength={12} maxLength={1024} value={password} onChange={event => setPassword(event.target.value)}/></label>
      <label>Повторите пароль для «Статьи Я»<input type="password" autoComplete="new-password" disabled={pending || !loaded} required minLength={12} maxLength={1024} value={confirm} onChange={event => setConfirm(event.target.value)}/></label>
      <p>Минимум 12 символов.</p><button className="secondary" disabled={pending || !loaded}>Сохранить доступ к «Статьи Я»</button>
    </form>
    <a href="/blog/ya/" target="_blank" rel="noreferrer">Открыть «Статьи Я»</a>
    {message && <p role="status">{message}</p>}
  </details>;
}

type BlogAccessInfo = {login: string; can_reveal: boolean; password?: string};
function BlogAccess({csrf}: {csrf: string}) {
  const [info, setInfo] = useState<BlogAccessInfo | null>(null);
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState('');
  async function request(path = '') {
    setPending(true); setMessage('');
    try { setInfo(await api('/blog-access' + path, path ? 'POST' : 'GET', undefined, csrf)); }
    catch (error) { setMessage(error instanceof Error ? error.message : 'Не удалось восстановить доступ.'); }
    finally { setPending(false); }
  }
  async function copyAccess() {
    if (!info?.password) return;
    try {
      await navigator.clipboard.writeText(`${location.origin}/blog/login\nЛогин: ${info.login}\nПароль: ${info.password}`);
      setMessage('Данные входа скопированы.');
    } catch { setMessage('Выделите и скопируйте данные вручную.'); }
  }
  return <details className="guest-access" id="blog-access" onToggle={event => {if (event.currentTarget.open && !info) void request();}}>
    <summary>Доступ к блогу</summary>
    <p>Восстановление входа в «Статьи для блога». Статьи сохраняются; прежние сессии блога завершаются.</p>
    {info && <><p>Логин: <strong>{info.login}</strong></p>
      {info.password ? <><label>Новый пароль блога<input aria-label="Новый пароль блога" value={info.password} readOnly autoComplete="off" spellCheck={false}/></label><button className="secondary" onClick={() => void copyAccess()}>Скопировать доступ к блогу</button><p>Сохраните пароль: он показывается один раз.</p></> : info.can_reveal ? <button className="secondary" disabled={pending} onClick={() => void request('/reveal')}>Получить новый пароль блога</button> : <button className="secondary" disabled={pending} onClick={() => void request('/password')}>Сбросить пароль блога</button>}
      {!info.password && <p>Новый пароль — 12 символов. Получить его можно в течение часа после сброса. Если срок истёк, выполните сброс заново.</p>}
      <a href="/blog/login" target="_blank" rel="noreferrer">Открыть блог</a>
    </>}
    {message && <p role="status">{message}</p>}
  </details>;
}

type GuestInfo = {active: boolean; login?: string; brand?: string; url: string; expires_at?: string; can_reveal?: boolean; password?: string};
function GuestAccess({csrf}: {csrf: string}) {
  const [info, setInfo] = useState<GuestInfo | null>(null);
  const [message, setMessage] = useState('');
  const [pending, setPending] = useState(false);
  async function load() {
    try { setInfo(await api('/guest-access')); } catch { setMessage('Не удалось загрузить данные доступа.'); }
  }
  async function obtain(path: string) {
    setPending(true); setMessage('');
    try { setInfo(await api('/guest-access/' + path, 'POST', undefined, csrf)); }
    catch (error) { setMessage(error instanceof Error ? error.message : 'Не удалось получить доступ.'); }
    finally { setPending(false); }
  }
  async function copyAccess() {
    if (!info?.password) return;
    try {
      await navigator.clipboard.writeText(`${location.origin}${info.url}\nЛогин: ${info.login}\nПароль: ${info.password}\nДо: ${new Date(info.expires_at || '').toLocaleString('ru-RU', {timeZone:'Europe/Sofia'})} (София)`);
      setMessage('Данные доступа скопированы.');
    } catch { setMessage('Не удалось скопировать. Выделите данные вручную.'); }
  }
  return <details className="guest-access" onToggle={event => {if (event.currentTarget.open && !info) void load();}}>
    <summary>Доступ для коллеги</summary>
    {info && <><p>{info.active ? `Только Mexico Agents · ${info.brand} · отдельные материалы` : 'Гостевой доступ закрыт'}</p>
      {info.expires_at && <p>Срок: до {new Date(info.expires_at).toLocaleString('ru-RU', {timeZone:'Europe/Sofia'})} (София).</p>}
      {info.active && <><a href={info.url} target="_blank" rel="noreferrer">Открыть гостевой кабинет</a>
        <p>Логин: <strong>{info.login}</strong></p>
        {info.password ? <><label>Пароль коллеги<input aria-label="Пароль коллеги" value={info.password} readOnly autoComplete="off" spellCheck={false}/></label><button className="secondary" onClick={() => void copyAccess()}>Скопировать доступ</button><p>Сохраните пароль: после закрытия страницы он больше не показывается.</p></> : info.can_reveal && <button className="secondary" disabled={pending} onClick={() => void obtain('reveal')}>Получить логин и пароль</button>}
        <button className="secondary" disabled={pending} onClick={() => void obtain('password')}>Создать новый пароль</button>
        <p>Новый пароль завершит прежние сессии коллеги. Срок доступа не продлевается.</p>
      </>}
    </>}
    {message && <p role="status">{message}</p>}
  </details>;
}
function Step({ n, title, text, active }: { n: string; title: string; text: string; active: boolean }) { return <div className={`step ${active ? 'step-active' : ''}`}><span className="step-n">{n}</span><div><strong>{title}</strong><small>{text}</small></div></div>; }
function NewsCard({ index, card, busy, selected, choose }: { index: number; card?: Card; busy: boolean; selected: boolean; choose: () => void }) {
  return <article className={`news-card ${card ? 'filled' : ''} ${selected ? 'selected' : ''}`}><div className="card-meta"><span>МАТЕРИАЛ 0{index + 1}</span>{card ? <span className="waiting-tag">{card.technical ? 'ТЕСТ' : 'ПРОЧИТАН'}</span> : <span className="waiting-tag">Ожидает поиска</span>}</div>{card ? <><div className="publisher"><Newspaper size={13}/>{card.publisher}{card.published_at && <small> · {new Date(card.published_at).toLocaleString('ru-RU', { timeZone: 'UTC', dateStyle: 'short', timeStyle: 'short' })} UTC</small>}</div><h3>{card.title}</h3><ul>{card.bullets.map(b => <li key={b}>{b}</li>)}</ul><div className="significance">{card.significance}</div><a className="card-source" href={sourceUrl(card.url)} target="_blank" rel="noreferrer">Оригинал <ExternalLink size={12}/></a></> : <div className="empty-news"><span className="news-icon"><Newspaper size={26} strokeWidth={1.2}/></span><h3>Следующая важная тема</h3><p>Здесь будет заголовок,<br/>краткое резюме и источник.</p><div className="placeholder-lines"><i/><i/><i/></div></div>}<button className={selected ? 'choose chosen' : 'choose'} disabled={!card || busy} onClick={choose}>{selected ? <Check size={18}/> : <ArrowRight size={18}/>}Выбрать и создать статью</button></article>;
}
function SearchReport({ report, busy }: { report: State['search_report']; busy: boolean }) {
  if (!report) return null;
  const failed = report.feeds.filter(f => f.status !== 'ok');
  return <div className="search-report"><p>Окно UTC: {new Date(report.window_start).toLocaleString('ru-RU', { timeZone: 'UTC' })} — {new Date(report.started_at).toLocaleString('ru-RU', { timeZone: 'UTC' })}. Прочитано оригиналов: {report.read_count}. Пропущено: {report.skipped_count}.</p>{!busy && report.explanation && <p role="status">{report.explanation}</p>}{failed.length > 0 && <details><summary>Недоступные ленты: {failed.length} из 15</summary><ul>{failed.map(f => <li key={f.id}>{f.publisher}: {f.error || f.status}</li>)}</ul></details>}</div>;
}
createRoot(document.getElementById('root')!).render(<App/>);
