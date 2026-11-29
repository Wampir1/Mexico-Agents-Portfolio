'use strict';

(() => {
  const API = '/blog/api';
  const ui = Object.fromEntries(['initial-status', 'login-panel', 'login-form', 'login', 'password', 'login-button', 'error-panel', 'error-message', 'refresh-button'].map(id => [id, document.getElementById(id)]));
  let pending = false;

  class RequestError extends Error {
    constructor(message, status) { super(message); this.status = status; }
  }

  async function api(path, method = 'GET', body) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    let response;
    try {
      response = await fetch(`${API}${path}`, {
        method,
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal,
        headers: { 'Content-Type': 'application/json' },
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
      });
      let result = {};
      try { result = await response.json(); } catch { /* A proxy error may have no JSON body. */ }
      if (!response.ok) {
        const detail = typeof result.detail === 'string' ? result.detail : '';
        const fallback = response.status === 401 ? 'Неверный логин или пароль. Попробуйте ещё раз.' : response.status === 403 ? 'Не удалось подтвердить сессию. Войдите в кабинет ещё раз.' : 'Сервер временно недоступен. Попробуйте ещё раз.';
        throw new RequestError(detail || fallback, response.status);
      }
      return result;
    } catch (error) {
      if (error instanceof RequestError) throw error;
      throw new RequestError('Не удалось связаться с сервером. Проверьте соединение и попробуйте ещё раз.', 0);
    } finally {
      clearTimeout(timeout);
    }
  }

  function setPending(value) {
    pending = value;
    ui.login.disabled = value;
    ui.password.disabled = value;
    ui['login-button'].disabled = value;
    ui['refresh-button'].disabled = value;
    ui['login-button'].textContent = value ? 'Входим…' : 'Войти';
    ui['login-form'].setAttribute('aria-busy', String(value));
  }

  function showLogin() {
    ui['initial-status'].hidden = true;
    ui['login-panel'].hidden = false;
  }

  function clearError() {
    ui['error-panel'].hidden = true;
    ui['refresh-button'].hidden = true;
  }

  function showError(error, retry) {
    ui['error-message'].textContent = error.message;
    ui['error-panel'].hidden = false;
    ui['refresh-button'].hidden = !retry;
  }

  function openCabinet() {
    window.location.replace('/blog/');
  }

  async function checkSession() {
    if (pending) return;
    clearError();
    setPending(true);
    ui['initial-status'].textContent = 'Проверяем вход…';
    ui['initial-status'].hidden = false;
    try {
      await api('/state');
      openCabinet();
    } catch (error) {
      showLogin();
      if (error.status !== 401) showError(error, true);
    } finally {
      setPending(false);
    }
  }

  ui['login-form'].addEventListener('submit', async event => {
    event.preventDefault();
    if (pending) return;
    clearError();
    const credentials = { login: ui.login.value, password: ui.password.value };
    setPending(true);
    try {
      await api('/login', 'POST', credentials);
      openCabinet();
    } catch (error) {
      showLogin();
      showError(error, error.status !== 401);
    } finally {
      credentials.password = '';
      ui.password.value = '';
      setPending(false);
    }
  });

  ui['refresh-button'].addEventListener('click', () => void checkSession());
  void checkSession();
})();
