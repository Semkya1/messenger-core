/* Клиент мессенджера + API для клиентских плагинов (window.Messenger). */
(() => {
  const $ = (id) => document.getElementById(id);
  const state = {
    session: null,       // {authenticated, locked, registration}
    me: null,
    config: { commands: [], client_scripts: [], client_styles: [], max_upload: 25 * 1024 * 1024 },
    chats: [],
    current: null,       // открытый чат
    messages: [],        // загруженные сообщения открытого чата
    hasMore: false,      // есть ли сообщения старше
    hasNewer: false,     // есть ли сообщения новее (после перехода к старому сообщению)
    loading: false,
    typing: {},          // chat_id -> {text, until}
    replyTo: null,       // сообщение, на которое отвечаем
    editing: null,       // сообщение, которое редактируем
    recording: null,
    es: null,
  };
  state.lang = 'en';
  state.languages = [];
  let strings = {};

  /** Перевод: t('chat.saved'), t('typing.typing', {name: 'Анна'}). Строки — в static/locales/<язык>.json */
  function t(key, params) {
    const s = strings[key] ?? key;
    return params ? s.replace(/\{(\w+)\}/g, (m, k) => (params[k] ?? m)) : s;
  }
  const hasT = (key) => key in strings;
  // Тексты системных сообщений хранятся ключом — каждый видит их на своём языке
  const sysText = (msg) => (msg.meta?.i18n ? t(msg.meta.i18n, msg.meta.params) : msg.text);
  // Текст для показа: секретный — расшифрованный, служебный (только от бота) — переведённый
  const msgText = (msg) => (msg.type === 'secret' ? (msg.plain ? msg.plain.text : t('secret.undecryptable'))
    : msg.sender?.is_bot ? sysText(msg) : msg.text);
  const userName = (u) => (!u ? '' : u.is_deleted ? t('user.deleted') : u.display_name);
  const chatName = (c) => (c.is_saved ? t('chat.saved') : c.peer ? userName(c.peer) : c.title);
  const cmdDescription = (c) => (hasT('cmd.' + c.name) ? t('cmd.' + c.name) : c.description);

  function applyStatic(root = document) {
    root.querySelectorAll('[data-i18n]').forEach((n) => { n.textContent = t(n.dataset.i18n); });
    root.querySelectorAll('[data-i18n-placeholder]').forEach((n) => { n.placeholder = t(n.dataset.i18nPlaceholder); });
    root.querySelectorAll('[data-i18n-title]').forEach((n) => { n.title = t(n.dataset.i18nTitle); });
  }

  async function initI18n() {
    const info = await fetch('/api/locales').then((r) => r.json()).catch(() => ({ languages: [], default: 'en' }));
    state.languages = info.languages;
    const codes = info.languages.map((l) => l.code);
    const browser = (navigator.languages || [navigator.language || '']).map((l) => l.toLowerCase().split('-')[0]);
    state.lang = [localStorage.getItem('lang'), ...browser, info.default, 'en'].find((c) => c && codes.includes(c)) || 'en';
    strings = await fetch('/api/locales/' + state.lang).then((r) => r.json()).catch(() => ({}));
    document.documentElement.lang = state.lang;
    document.title = t('app.name');
    applyStatic();
    const sel = $('auth-lang');
    sel.replaceChildren(...state.languages.map((l) => el('option', { value: l.code }, l.name)));
    sel.value = state.lang;
    sel.onchange = () => setLanguage(sel.value);
  }

  function setLanguage(code) {
    localStorage.setItem('lang', code);
    location.reload();
  }

  const listeners = {};
  const decorators = [];
  const actions = [];
  const chatDecorators = [];
  const PAGE = 50;

  // ================================================================ утилиты
  async function api(method, path, body) {
    const res = await fetch(path, {
      method,
      headers: { 'Content-Type': 'application/json', 'X-Lang': state.lang, 'X-Requested-With': 'messenger' },
      credentials: 'same-origin',
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 423) showLock();
    else if (res.status === 401 && state.me) sessionEnded();
    if (!res.ok) throw Object.assign(new Error(data.error || res.statusText), { status: res.status, data });
    return data;
  }

  async function upload(file) {
    if (file.size > state.config.max_upload) {
      throw new Error(t('err.file_too_big', { mb: Math.round(state.config.max_upload / 1024 / 1024) }));
    }
    const res = await fetch('/api/upload', {
      method: 'POST',
      headers: {
        'X-Lang': state.lang,
        'X-Requested-With': 'messenger',
        'Content-Type': file.type || 'application/octet-stream',
        'X-File-Name': encodeURIComponent(file.name || 'file'),
      },
      body: file,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || res.statusText);
    return data;
  }

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === 'class') node.className = v;
      else if (k === 'style') node.style.cssText = v;   // атрибут style запрещён CSP
      else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
      else if (v !== undefined && v !== null && v !== false) node.setAttribute(k, v);
    }
    for (const c of children.flat()) if (c != null && c !== false) node.append(c instanceof Node ? c : String(c));
    return node;
  }

  const COLORS = ['#e17076', '#7bc862', '#65aadd', '#a695e7', '#ee7aae', '#6ec9cb', '#faa774'];
  function avatar(name, id, opts = {}) {
    const a = el('span', { class: 'avatar' + (opts.size ? ' ' + opts.size : '') + (opts.online ? ' online' : '') });
    if (opts.saved) { a.textContent = '🔖'; a.style.background = 'var(--accent)'; return a; }
    if (opts.url) a.style.backgroundImage = `url("${opts.url}")`;
    else {
      a.textContent = (name || '?').trim()[0]?.toUpperCase() || '?';
      a.style.background = COLORS[Math.abs(id || 0) % COLORS.length];
    }
    return a;
  }
  const chatAvatar = (chat, size) => avatar(chatName(chat), chat.type === 'private' ? chat.peer?.id : -chat.id, {
    size, url: chat.avatar, saved: chat.is_saved, online: chat.type === 'private' && !chat.is_saved && chat.peer?.online,
  });
  const userAvatar = (u, size) => avatar(userName(u), u.id, { size, url: u.avatar, online: u.online });

  const sameDay = (a, b) => a.toDateString() === b.toDateString();
  function fmtTime(ts) {
    return new Date(ts * 1000).toLocaleTimeString(state.lang, { hour: '2-digit', minute: '2-digit' });
  }
  function fmtShort(ts) {
    const d = new Date(ts * 1000);
    return sameDay(d, new Date()) ? fmtTime(ts) : d.toLocaleDateString(state.lang, { day: 'numeric', month: 'short' });
  }
  function fmtDay(ts) {
    const d = new Date(ts * 1000), now = new Date(), y = new Date(Date.now() - 864e5);
    if (sameDay(d, now)) return t('date.today');
    if (sameDay(d, y)) return t('date.yesterday');
    return d.toLocaleDateString(state.lang, { day: 'numeric', month: 'long', year: d.getFullYear() === now.getFullYear() ? undefined : 'numeric' });
  }
  function fmtDuration(s) {
    s = Math.max(0, Math.round(s || 0));
    return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
  }
  function fmtSize(b) {
    if (b < 1024) return b + ' ' + t('size.b');
    if (b < 1048576) return (b / 1024).toFixed(1) + ' ' + t('size.kb');
    return (b / 1048576).toFixed(1) + ' ' + t('size.mb');
  }
  function lastSeenText(u) {
    if (!u) return '';
    if (u.is_bot) return t('status.bot');
    if (u.is_deleted) return t('user.deleted');
    if (u.last_seen_hidden) return t('status.recently');
    if (u.online) return t('status.online');
    if (!u.last_seen) return t('status.long_ago');
    const d = new Date(u.last_seen * 1000);
    return sameDay(d, new Date())
      ? t('status.seen_at', { time: fmtTime(u.last_seen) })
      : t('status.seen_on', { date: fmtShort(u.last_seen), time: fmtTime(u.last_seen) });
  }
  function previewText(msg) {
    if (!msg) return '';
    if (msg.type === 'system') return sysText(msg);
    if (msg.type === 'secret') return '🔒 ' + t('secret.message');
    const f = msg.meta?.file;
    const prefix = {
      voice: '🎤 ' + t('media.voice'), image: '🖼 ' + t('media.photo'), video: '🎬 ' + t('media.video'),
      file: '📎 ' + (f?.name || t('media.file')),
    }[msg.type];
    if (prefix) return msg.text ? prefix.split(' ')[0] + ' ' + msg.text : prefix;
    return msgText(msg);
  }

  // Текст со ссылками (без innerHTML — безопасно)
  function richText(text) {
    const frag = document.createDocumentFragment();
    let last = 0;
    for (const m of text.matchAll(/https?:\/\/[^\s<>"]+/g)) {
      const url = m[0].replace(/[.,!?;:)\]]+$/, '');
      frag.append(text.slice(last, m.index));
      frag.append(el('a', { href: url, target: '_blank', rel: 'noopener noreferrer' }, url));
      last = m.index + url.length;
    }
    frag.append(text.slice(last));
    return frag;
  }

  function toast(text, ms = 2500) {
    const t = $('toast');
    t.textContent = text;
    t.classList.remove('hidden');
    clearTimeout(toast._t);
    toast._t = setTimeout(() => t.classList.add('hidden'), ms);
  }

  function emit(event, data) {
    for (const fn of listeners[event] || []) {
      try { fn(data); } catch (e) { console.error('[plugin]', event, e); }
    }
  }

  // ================================================================ API для плагинов
  window.Messenger = {
    api,                                  // запрос к серверу: api('POST', '/api/...', {...})
    t,                                    // перевод: t('ключ', {параметры})
    upload,                               // загрузить файл: upload(file) -> {id, url, name, mime, size}
    el,                                   // создать DOM-элемент
    toast,                                // всплывающее уведомление
    get me() { return state.me; },
    get currentChat() { return state.current; },
    get chats() { return state.chats; },
    get messages() { return state.messages; },
    /** События: серверные (message:new, typing, свои события плагинов) и клиентские (ready, chat:open). */
    on(event, fn) { (listeners[event] ||= []).push(fn); },
    /** Изменить отрисовку сообщения: fn(msg, element). */
    addMessageDecorator(fn) { decorators.push(fn); },
    /** Пункт в меню сообщения (правый клик): fn(msg, element). filter(msg) — показывать ли пункт. */
    addMessageAction(label, fn, filter) { actions.push({ label, fn, filter }); },
    /** Изменить отрисовку чата в списке: fn(chat, element). */
    addChatDecorator(fn) { chatDecorators.push(fn); },
    /** Кнопка в шапке открытого чата. */
    addHeaderButton(label, title, fn) {
      const b = el('button', { title, onclick: () => fn(state.current) }, label);
      $('header-buttons').prepend(b);
      return b;
    },
    /** Кнопка в шапке списка чатов. */
    addSidebarButton(label, title, fn) {
      const b = el('button', { title, onclick: fn }, label);
      $('sidebar-buttons').prepend(b);
      return b;
    },
    sendMessage(chatId, text) { return api('POST', `/api/chats/${chatId}/messages`, { text }); },
    openChat: (id) => openChat(id),
    openProfile: (id) => openProfile(id),
    rerender: () => { renderChats(); renderMessages(false); },
    modal: (...a) => modal(...a),
  };

  // ================================================================ авторизация
  let registerMode = false;
  $('auth-toggle').onclick = (e) => {
    e.preventDefault();
    registerMode = !registerMode;
    $('auth-display').classList.toggle('hidden', !registerMode);
    $('auth-invite').classList.toggle('hidden', !registerMode || state.session?.registration !== 'invite');
    $('auth-code').classList.add('hidden');
    $('auth-submit').textContent = registerMode ? t('auth.register') : t('auth.login');
    $('auth-toggle').textContent = registerMode ? t('auth.to_login') : t('auth.to_register');
    $('auth-error').textContent = '';
  };

  $('auth-form').onsubmit = async (e) => {
    e.preventDefault();
    try {
      const body = { username: $('auth-username').value.trim(), password: $('auth-password').value };
      if (registerMode) {
        body.display_name = $('auth-display').value.trim();
        body.invite = $('auth-invite').value;
      } else if ($('auth-code').value) body.code = $('auth-code').value;
      await api('POST', registerMode ? '/api/register' : '/api/login', body);
      $('auth-password').value = $('auth-code').value = '';
      await start();
    } catch (err) {
      $('auth-error').textContent = err.message;
      if (err.data?.code_required) { $('auth-code').classList.remove('hidden'); $('auth-code').focus(); }
    }
  };

  /** Чужих ключей и данных в браузере не остаётся. */
  async function wipeLocal() {
    try { if (state.me && SecretChats.available()) await SecretChats.wipe(state.me.id); } catch {}
  }
  async function logout() {
    try { await api('POST', '/api/logout'); } catch (e) { if (e.status !== 401) return toast(e.message); }
    await wipeLocal();
    location.reload();
  }
  async function sessionEnded() {
    state.es?.close();
    await wipeLocal();
    state.me = null;
    location.reload();
  }

  // ---------------------------------------------------------------- код-пароль
  function showLock() {
    if (!$('lock').classList.contains('hidden')) return;
    state.es?.close();
    closeChat();
    state.chats = [];
    state.messages = [];
    $('messages').replaceChildren();
    $('chat-list').replaceChildren();
    closeModal();
    $('lightbox').classList.add('hidden');
    document.title = t('app.name');
    $('main').classList.add('hidden');
    $('auth').classList.add('hidden');
    $('lock').classList.remove('hidden');
    $('lock-code').value = $('lock-error').textContent = '';
    $('lock-code').focus();
  }
  $('lock-form').onsubmit = async (e) => {
    e.preventDefault();
    try {
      await api('POST', '/api/unlock', { passcode: $('lock-code').value });
      location.reload();
    } catch (err) {
      $('lock-code').value = '';
      $('lock-error').textContent = err.message;
      if (err.status === 401) sessionEnded();
    }
  };
  $('lock-logout').onclick = (e) => { e.preventDefault(); logout(); };
  async function lockNow() {
    try { await api('POST', '/api/lock'); showLock(); } catch (e) { toast(e.message); }
  }
  let lastInput = Date.now();
  for (const ev of ['pointerdown', 'keydown', 'pointermove']) document.addEventListener(ev, () => { lastInput = Date.now(); }, { passive: true });
  setInterval(() => {
    if (state.me?.auto_lock && state.me.has_passcode && $('lock').classList.contains('hidden')
      && Date.now() - lastInput > state.me.auto_lock * 1000) lockNow();
  }, 5000);

  // ================================================================ старт
  async function start() {
    try {
      state.me = await api('GET', '/api/me');
    } catch (e) {
      if (e.status !== 423) $('auth').classList.remove('hidden');
      return;
    }
    localStorage.removeItem('token');      // остался от старых версий
    $('auth').classList.add('hidden');
    $('main').classList.remove('hidden');
    renderMe();
    state.config = await api('GET', '/api/config');
    await loadPlugins();
    connectEvents();
    await loadChats();
    emit('ready', state.me);
  }

  function renderMe() {
    const a = avatar(state.me.display_name, state.me.id, { url: state.me.avatar });
    a.id = 'me-avatar';
    $('me-avatar').replaceWith(a);
    $('me-name').textContent = state.me.display_name;
  }

  function loadPlugins() {
    for (const css of state.config.client_styles) {
      document.head.append(el('link', { rel: 'stylesheet', href: '/plugins/' + css }));
    }
    return Promise.all(state.config.client_scripts.map((src) => new Promise((resolve) => {
      const s = el('script', { src: '/plugins/' + src });
      s.onload = resolve;
      s.onerror = () => { console.error('Plugin failed to load:', src); resolve(); };
      document.body.append(s);
    })));
  }

  // ================================================================ realtime
  let eventQueue = Promise.resolve();
  function connectEvents() {
    if (state.es) state.es.close();
    const es = new EventSource('/api/events');
    state.es = es;
    es.onmessage = (e) => {
      const { event, data } = JSON.parse(e.data);
      // по очереди: расшифровка асинхронная, а порядок сообщений важен
      eventQueue = eventQueue.then(() => handleEvent(event, data)).catch((err) => console.error(err));
      if (data?.type !== 'secret') emit(event, data);
    };
    // поток закрывается, когда сессию завершили или заблокировали
    es.onerror = () => {
      if (es.readyState !== EventSource.CLOSED || state.es !== es) return;
      setTimeout(async () => {
        if (state.es !== es || !state.me) return;
        try {
          const ses = await api('GET', '/api/session');
          if (ses.locked) showLock();
          else if (!ses.authenticated) sessionEnded();
          else connectEvents();
        } catch { es.onerror(); }
      }, 2000);
    };
    // EventSource сам переподключается; после переподключения обновим данные
    es.onopen = () => { if (state.chats.length) loadChats(); };
  }

  async function handleEvent(event, data) {
    const chat = state.chats.find((c) => c.id === data.chat_id);
    switch (event) {
      case 'message:new': {
        if (!chat) { await loadChats(); return; }
        await decryptAll([data]);
        chat.last_message = data;
        state.chats.sort((a, b) => (b.last_message?.id || 0) - (a.last_message?.id || 0));
        const mine = data.sender?.id === state.me.id;
        if (data.sender) delete state.typing[data.chat_id];
        const isOpen = state.current?.id === data.chat_id;
        if (isOpen && !state.hasNewer) {
          const box = $('messages');
          const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 120;
          appendMessage(data);
          if (atBottom || mine) scrollToBottom();
          else updateScrollButton(1);
        }
        if (!mine && (!isOpen || document.hidden || state.hasNewer)) {
          chat.unread = (chat.unread || 0) + 1;
          notify(chat, data);
        }
        if (isOpen) markRead();
        renderChats();
        renderHeader();
        break;
      }
      case 'message:update': {
        await decryptAll([data]);
        const i = state.messages.findIndex((m) => m.id === data.id);
        if (i >= 0) { state.messages[i] = data; replaceMessage(data); }
        if (chat?.last_message?.id === data.id) { chat.last_message = data; renderChats(); }
        if (chat?.pinned?.id === data.id) { chat.pinned = data; renderPinned(); }
        break;
      }
      case 'message:deleted': {
        if (state.current?.id === data.chat_id) {
          state.messages = state.messages.filter((m) => m.id !== data.id);
          renderMessages(false);
        }
        await loadChats();
        break;
      }
      case 'read': {
        if (!chat) return;
        const key = String(data.user_id);
        chat.read_state[key] = Math.max(chat.read_state[key] || 0, data.message_id);
        if (data.user_id === state.me.id) chat.unread = 0;
        if (state.current?.id === chat.id) updateTicks();
        renderChats();
        break;
      }
      case 'chat:new':
      case 'chat:update':
        await loadChats();
        break;
      case 'chat:removed':
        state.chats = state.chats.filter((c) => c.id !== data.chat_id);
        if (chat?.secret) SecretChats.forget(state.me.id, chat.id).catch(() => {});
        if (state.current?.id === data.chat_id) closeChat();
        renderChats();
        break;
      case 'presence':
        for (const c of state.chats) {
          for (const m of c.members) if (m.id === data.user_id) { m.online = data.online; if (data.last_seen) m.last_seen = data.last_seen; }
          if (c.peer?.id === data.user_id) { c.peer.online = data.online; if (data.last_seen) c.peer.last_seen = data.last_seen; }
        }
        renderChats();
        renderHeader();
        break;
      case 'user:update':
        if (data.id === state.me.id) { state.me = { ...state.me, ...data, last_seen_hidden: false }; renderMe(); }
        await loadChats();
        break;
      case 'typing': {
        const text = t(data.action === 'recording' ? 'typing.recording' : 'typing.typing', { name: userName(data.user) });
        state.typing[data.chat_id] = { text, until: Date.now() + 4000 };
        renderChats();
        renderHeader();
        setTimeout(() => { renderChats(); renderHeader(); }, 4100);
        break;
      }
    }
  }

  // ---------------------------------------------------------------- уведомления
  function notify(chat, msg) {
    if (chat.muted || localStorage.getItem('notify') !== '1') return;
    if (!('Notification' in window) || Notification.permission !== 'granted') return;
    if (!document.hidden && state.current?.id === chat.id) return;
    const n = new Notification(chatName(chat), {
      body: chat.secret ? t('secret.message') : (chat.type === 'group' && msg.sender ? msg.sender.display_name + ': ' : '') + previewText(msg),
      tag: 'chat-' + chat.id,
      icon: chat.avatar || undefined,
    });
    n.onclick = () => { window.focus(); openChat(chat.id); n.close(); };
  }

  function markRead() {
    const chat = state.current;
    if (!chat || document.hidden || state.hasNewer || !state.messages.length) return;
    const lastId = state.messages[state.messages.length - 1].id;
    const key = String(state.me.id);
    if ((chat.read_state[key] || 0) >= lastId && !chat.unread) return;
    chat.read_state[key] = lastId;
    chat.unread = 0;
    api('POST', `/api/chats/${chat.id}/read`, { message_id: lastId }).catch(() => {});
    renderChats();
  }
  document.addEventListener('visibilitychange', markRead);

  // ================================================================ список чатов
  async function loadChats() {
    const list = await api('GET', '/api/chats');
    state.chats = list;
    if (SecretChats.available()) {
      const secret = list.filter((c) => c.secret);
      for (const c of secret) {
        try { c.secretState = await SecretChats.activate(state.me.id, c); } catch { c.secretState = 'tampered'; }
      }
      SecretChats.prune(state.me.id, secret.map((c) => c.id)).catch(() => {});
    } else for (const c of list) if (c.secret) c.secretState = 'lost';
    if (state.current) {
      const fresh = state.chats.find((c) => c.id === state.current.id);
      const before = state.current.secretState;
      if (fresh) state.current = fresh;
      else closeChat();
      if (fresh?.secret && before !== fresh.secretState) loadLatest().catch(() => {});
    }
    renderChats();
    renderHeader();
    renderPinned();
    if (state.current) updateTicks();
  }

  function typingText(chatId) {
    const t = state.typing[chatId];
    return t && t.until > Date.now() ? t.text : null;
  }

  function renderChats() {
    const list = $('chat-list');
    list.replaceChildren();
    if (!state.chats.length) {
      list.append(el('div', { class: 'item-sub', style: 'padding:16px' }, t('chat.empty_list')));
    }
    for (const chat of state.chats) {
      const lm = chat.last_message;
      const typing = typingText(chat.id);
      let preview = typing;
      if (!preview && lm) {
        const who = lm.sender ? (lm.sender.id === state.me.id && !chat.is_saved ? t('chat.you_prefix') : chat.type === 'group' ? lm.sender.display_name + ': ' : '') : '';
        preview = who + previewText(lm);
      }
      const icon = chat.secret ? '🔒 ' : chat.type === 'group' ? '👥 ' : chat.peer?.is_bot ? '🤖 ' : '';
      const item = el('div', { class: 'item' + (state.current?.id === chat.id ? ' active' : ''), onclick: () => openChat(chat.id) },
        chatAvatar(chat),
        el('div', { class: 'item-body' },
          el('div', { class: 'item-top' },
            el('span', { class: 'item-title' + (chat.secret ? ' secret-title' : '') }, icon + chatName(chat) + (chat.muted ? ' 🔕' : '')),
            el('span', { class: 'item-time' }, lm ? fmtShort(lm.created_at) : '')),
          el('div', { class: 'item-top' },
            el('span', { class: 'item-sub' + (typing ? ' accent' : '') }, preview || (chat.secret && chat.secretState === 'pending' ? t(chat.secret.initiator ? 'secret.waiting' : 'secret.invited') : t('chat.no_messages'))),
            chat.unread ? el('span', { class: 'badge' + (chat.muted ? ' muted-badge' : '') }, chat.unread) : null)));
      for (const fn of chatDecorators) { try { fn(chat, item); } catch (e) { console.error(e); } }
      list.append(item);
    }
    const total = state.chats.reduce((s, c) => s + (c.muted ? 0 : c.unread || 0), 0);
    document.title = total ? `(${total}) ${t('app.name')}` : t('app.name');
  }

  // ================================================================ поиск людей
  let searchTimer;
  $('search').oninput = () => {
    clearTimeout(searchTimer);
    const q = $('search').value.trim();
    if (!q) { $('search-results').classList.add('hidden'); return; }
    searchTimer = setTimeout(async () => {
      const users = await api('GET', '/api/users?q=' + encodeURIComponent(q));
      const box = $('search-results');
      box.replaceChildren(...(users.length ? users.map((u) =>
        el('div', { class: 'item', onclick: () => startPrivate(u.id, u.username).catch((e) => toast(e.message)) },
          userAvatar(u),
          el('div', { class: 'item-body' },
            el('div', { class: 'item-title' }, (u.is_bot ? '🤖 ' : '') + u.display_name),
            el('div', { class: 'item-sub' }, '@' + u.username)))) :
        [el('div', { class: 'item-sub', style: 'padding:12px' }, t('search.nobody'))]));
      box.classList.remove('hidden');
    }, 250);
  };

  async function startPrivate(userId, username) {
    const chat = await api('POST', '/api/chats', { type: 'private', user_id: userId, username });
    $('search').value = '';
    $('search-results').classList.add('hidden');
    closeModal();
    await loadChats();
    openChat(chat.id);
  }

  $('open-saved').onclick = async () => {
    const chat = await api('POST', '/api/chats', { type: 'saved' });
    await loadChats();
    openChat(chat.id);
  };

  // ================================================================ модалка
  function modal(title, body, onOk, okText = t('common.ok')) {
    $('modal-title').textContent = title;
    $('modal-body').replaceChildren(body);
    $('modal-ok').textContent = okText;
    $('modal-ok').classList.toggle('hidden', !onOk);
    $('modal-cancel').textContent = onOk ? t('common.cancel') : t('common.close');
    $('modal').classList.remove('hidden');
    $('modal-cancel').onclick = closeModal;
    $('modal-ok').onclick = async () => {
      try { if ((await onOk()) !== false) closeModal(); } catch (e) { toast(e.message); }
    };
  }
  function closeModal() { $('modal').classList.add('hidden'); }
  $('modal').addEventListener('mousedown', (e) => { if (e.target === $('modal')) closeModal(); });

  function pickFile(accept) {
    return new Promise((resolve) => {
      const input = el('input', { type: 'file', accept });
      input.onchange = () => resolve(input.files[0] || null);
      input.click();
    });
  }

  async function pickUsers(exclude = []) {
    const users = (await api('GET', '/api/users?q=')).filter((u) => !exclude.includes(u.id));
    const box = el('div', {});
    for (const u of users) {
      box.append(el('label', { class: 'check-item' },
        el('input', { type: 'checkbox', value: u.id }),
        userAvatar(u, 'small'),
        (u.is_bot ? '🤖 ' : '') + u.display_name));
    }
    if (!users.length) box.append(el('div', { class: 'muted' }, t('group.no_users')));
    return { box, selected: () => [...box.querySelectorAll('input:checked')].map((i) => +i.value) };
  }

  $('new-group').onclick = async () => {
    const title = el('input', { placeholder: t('group.title_placeholder') });
    const picker = await pickUsers();
    modal(t('group.new'), el('div', { style: 'display:flex;flex-direction:column;gap:10px' },
      title, el('div', { class: 'section-title' }, t('group.members')), picker.box), async () => {
      const chat = await api('POST', '/api/chats', { type: 'group', title: title.value, member_ids: picker.selected() });
      await loadChats();
      openChat(chat.id);
    }, t('common.create'));
    title.focus();
  };

  // ================================================================ настройки профиля
  function field(label, input) { return el('label', { class: 'field' }, label, input); }

  function openSettings() {
    const me = state.me;
    let avatarFileId;  // undefined — не менять, null — удалить
    const av = el('div', {}, avatar(me.display_name, me.id, { size: 'big', url: me.avatar }));
    const name = el('input', { value: me.display_name, maxlength: 64 });
    const username = el('input', { value: me.username, maxlength: 32 });
    const bio = el('textarea', { maxlength: 200, placeholder: t('profile.bio_placeholder') }, me.bio || '');

    const changePhoto = el('button', { class: 'link', onclick: async () => {
      const file = await pickFile('image/png,image/jpeg,image/gif,image/webp');
      if (!file) return;
      try {
        const f = await upload(await cleanImage(file));
        avatarFileId = f.id;
        av.replaceChildren(avatar(me.display_name, me.id, { size: 'big', url: f.url }));
      } catch (e) { toast(e.message); }
    } }, t('profile.change_photo'));
    const removePhoto = el('button', { class: 'link', onclick: () => {
      avatarFileId = null;
      av.replaceChildren(avatar(name.value, me.id, { size: 'big' }));
    } }, t('profile.remove_photo'));

    const theme = el('input', { type: 'checkbox' });
    theme.checked = document.documentElement.dataset.theme === 'dark';
    theme.onchange = () => {
      const t = theme.checked ? 'dark' : 'light';
      document.documentElement.dataset.theme = t;
      localStorage.setItem('theme', t);
    };
    const notifyBox = el('input', { type: 'checkbox' });
    notifyBox.checked = localStorage.getItem('notify') === '1' && window.Notification?.permission === 'granted';
    notifyBox.onchange = async () => {
      if (notifyBox.checked) {
        if (!('Notification' in window)) { toast(t('settings.notify_unsupported')); notifyBox.checked = false; return; }
        const perm = await Notification.requestPermission();
        if (perm !== 'granted') { toast(t('settings.notify_denied')); notifyBox.checked = false; return; }
      }
      localStorage.setItem('notify', notifyBox.checked ? '1' : '0');
    };

    const lang = el('select', {}, state.languages.map((l) => el('option', { value: l.code }, l.name)));
    lang.value = state.lang;
    lang.onchange = () => setLanguage(lang.value);

    const body = el('div', { style: 'display:flex;flex-direction:column;gap:10px' },
      el('div', { class: 'profile-head' }, av, el('div', {}, changePhoto, ' · ', removePhoto)),
      field(t('profile.name'), name),
      field(t('profile.username'), username),
      field(t('profile.bio'), bio),
      el('div', { class: 'section-title' }, t('settings.appearance')),
      field(t('settings.language'), lang),
      el('label', { class: 'check-item' }, theme, t('settings.dark_theme')),
      el('label', { class: 'check-item' }, notifyBox, t('settings.notifications')),
      el('button', { class: 'secondary', onclick: openSecurity }, '🛡 ' + t('sec.title')),
      el('div', { class: 'section-title' }, t('settings.account')),
      el('button', { class: 'danger', onclick: () => logout() }, t('settings.logout')));

    modal(t('settings.title'), body, async () => {
      const patch = { display_name: name.value, username: username.value, bio: bio.value };
      if (avatarFileId !== undefined) patch.avatar_file_id = avatarFileId;
      state.me = { ...state.me, ...await api('PATCH', '/api/me', patch) };
      renderMe();
      toast(t('profile.saved'));
    }, t('common.save'));
  }
  $('me-button').onclick = openSettings;
  $('open-settings').onclick = openSettings;

  // ================================================================ приватность и безопасность
  const passInput = (key, auto) => el('input', { type: 'password', placeholder: t(key), autocomplete: auto || 'current-password', maxlength: 128 });
  const codeInput = () => el('input', { placeholder: t('auth.code'), inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: 20 });
  const column = (...c) => el('div', { class: 'column' }, ...c);
  const reloadMe = async () => { state.me = await api('GET', '/api/me'); };
  function choice(options, value, labels, onchange) {
    const sel = el('select', {}, options.map((o) => el('option', { value: o }, labels(o))));
    sel.value = value;
    sel.onchange = async () => { try { await onchange(sel.value); } catch (e) { toast(e.message); } };
    return sel;
  }

  async function openSecurity() {
    await reloadMe();
    const me = state.me;
    const go = (label, fn, value) => el('button', { class: 'menu-row', onclick: () => Promise.resolve(fn()).catch((e) => toast(e.message)) },
      el('span', {}, label), el('span', { class: 'muted' }, value || '›'));
    const rule = (key, options) => field(t('privacy.' + key), choice(options, me.privacy[key], (o) => t('privacy.' + o), async (v) => {
      state.me.privacy = await api('POST', '/api/me/privacy', { key, value: v });
    }));
    const all = ['everyone', 'contacts', 'nobody'];
    modal(t('sec.title'), column(
      el('div', { class: 'section-title' }, t('sec.protection')),
      go('🔑 ' + t('sec.2fa'), open2fa, t(me.two_factor ? 'common.on' : 'common.off')),
      go('🔒 ' + t('sec.passcode'), openPasscode, t(me.has_passcode ? 'common.on' : 'common.off')),
      me.has_passcode ? go('⏻ ' + t('sec.lock_now'), lockNow) : null,
      go('💻 ' + t('sec.sessions'), openSessions),
      go('✳ ' + t('settings.change_password'), openPassword),
      go('📜 ' + t('sec.log'), openLog),
      el('div', { class: 'section-title' }, t('privacy.title')),
      rule('last_seen', all), rule('photo', all), rule('groups', all), rule('messages', all.slice(0, 2)),
      el('div', { class: 'muted' }, t('privacy.hint')),
      go('🚫 ' + t('block.list'), openBlocked),
      el('div', { class: 'section-title' }, t('settings.account')),
      field(t('sec.delete_after'), choice([0, 30, 90, 180, 365, 548], me.delete_after_days,
        (d) => t(d ? 'sec.days' : 'common.never', { n: d }), (v) => api('POST', '/api/me/delete_after', { days: +v }))),
      el('button', { class: 'danger', onclick: openDelete }, t('sec.delete_account'))), null);
  }

  function openPassword() {
    const oldPass = passInput('settings.current_password');
    const newPass = passInput('settings.new_password', 'new-password');
    const code = codeInput();
    modal(t('settings.change_password'), column(oldPass, newPass, state.me.two_factor ? code : null,
      el('div', { class: 'muted' }, t('sec.password_hint'))), async () => {
      await api('POST', '/api/me/password', { old_password: oldPass.value, new_password: newPass.value, code: code.value });
      toast(t('settings.password_changed'));
    }, t('common.save'));
  }

  function open2fa() {
    const pass = passInput('settings.current_password');
    const code = codeInput();
    if (state.me.two_factor) {
      return modal(t('sec.2fa'), column(el('div', {}, t('sec.2fa_on')), pass, code), async () => {
        await api('POST', '/api/2fa/disable', { password: pass.value, code: code.value });
        await reloadMe();
        toast(t('sec.2fa_disabled'));
      }, t('sec.disable'));
    }
    modal(t('sec.2fa'), column(el('div', {}, t('sec.2fa_intro')), pass), async () => {
      const r = await api('POST', '/api/2fa/setup', { password: pass.value });
      modal(t('sec.2fa'), column(
        el('div', {}, t('sec.2fa_scan')),
        el('code', { class: 'secret-code' }, r.secret.match(/.{1,4}/g).join(' ')),
        el('a', { href: r.uri }, t('sec.2fa_open')),
        code), async () => {
        const done = await api('POST', '/api/2fa/enable', { code: code.value });
        await reloadMe();
        modal(t('sec.recovery'), column(el('div', {}, t('sec.recovery_hint')),
          el('code', { class: 'secret-code' }, done.recovery_codes.join('\n'))), null);
        return false;
      }, t('sec.enable'));
      return false;
    }, t('common.next'));
  }

  function openPasscode() {
    const pass = passInput('settings.current_password');
    const code = passInput('sec.new_passcode', 'off');
    const auto = choice([0, 60, 300, 3600, 18000], state.me.auto_lock || 300, (s) => t(s ? 'sec.minutes' : 'common.never', { n: s / 60 }), () => {});
    modal(t('sec.passcode'), column(el('div', {}, t('sec.passcode_intro')), pass, code, field(t('sec.auto_lock'), auto),
      el('div', { class: 'muted' }, t('sec.passcode_empty'))), async () => {
      await api('POST', '/api/passcode', { password: pass.value, passcode: code.value, auto_lock: +auto.value });
      await reloadMe();
      toast(t(code.value ? 'sec.passcode_set' : 'sec.passcode_removed'));
    }, t('common.save'));
  }

  async function openSessions() {
    const list = await api('GET', '/api/sessions');
    const rows = list.map((x) => el('div', { class: 'member-row' },
      el('div', { class: 'item-body' },
        el('div', {}, deviceName(x.agent) + (x.current ? ' · ' + t('sec.this_device') : '')),
        el('div', { class: 'muted' }, `${x.ip} · ${fmtDay(x.last_active)}, ${fmtTime(x.last_active)}`)),
      x.current ? null : el('button', { class: 'icon', title: t('sec.end_session'), onclick: async () => {
        try { await api('DELETE', `/api/sessions/${x.id}`); openSessions(); } catch (e) { toast(e.message); }
      } }, '✕')));
    modal(t('sec.sessions'), column(...rows, list.length > 1 ? el('button', { class: 'danger', onclick: async () => {
      try { await api('POST', '/api/sessions/end_others'); openSessions(); } catch (e) { toast(e.message); }
    } }, t('sec.end_others')) : null), null);
  }
  function deviceName(ua) {
    const b = /Edg\//.test(ua) ? 'Edge' : /OPR\//.test(ua) ? 'Opera' : /YaBrowser/.test(ua) ? 'Yandex' : /Firefox/.test(ua) ? 'Firefox' : /Chrome/.test(ua) ? 'Chrome' : /Safari/.test(ua) ? 'Safari' : '';
    const o = /Android/.test(ua) ? 'Android' : /iPhone|iPad/.test(ua) ? 'iOS' : /Windows/.test(ua) ? 'Windows' : /Mac OS/.test(ua) ? 'macOS' : /Linux/.test(ua) ? 'Linux' : '';
    return [b, o].filter(Boolean).join(', ') || ua.slice(0, 60) || '?';
  }

  async function openLog() {
    const list = await api('GET', '/api/security_log');
    modal(t('sec.log'), column(...list.map((x) => el('div', { class: 'profile-row' },
      el('span', {}, t('log.' + x.event)),
      el('span', { class: 'muted' }, `${fmtDay(x.created_at)}, ${fmtTime(x.created_at)} · ${x.ip} · ${deviceName(x.agent)}`)))), null);
  }

  async function openBlocked() {
    const list = await api('GET', '/api/blocks');
    modal(t('block.list'), column(list.length ? null : el('div', { class: 'muted' }, t('block.empty')), ...list.map((u) =>
      el('div', { class: 'member-row' }, userAvatar(u, 'small'), el('div', { class: 'item-body' }, userName(u)),
        el('button', { class: 'secondary', onclick: async () => {
          try { await api('DELETE', `/api/blocks/${u.id}`); openBlocked(); } catch (e) { toast(e.message); }
        } }, t('block.unblock'))))), null);
  }

  function openDelete() {
    const pass = passInput('settings.current_password');
    const code = codeInput();
    modal(t('sec.delete_account'), column(el('div', {}, t('sec.delete_warning')), pass, state.me.two_factor ? code : null), async () => {
      await api('POST', '/api/me/delete', { password: pass.value, code: code.value });
      await sessionEnded();
    }, t('sec.delete_account'));
  }

  // ================================================================ секретные чаты
  async function startSecret(userId) {
    if (!SecretChats.available()) return toast(t('secret.unavailable'));
    try {
      const pair = await SecretChats.newPair();
      const chat = await api('POST', '/api/secret', { user_id: userId, key: pair.pub });
      await SecretChats.save(state.me.id, chat.id, pair, true);
      closeModal();
      await loadChats();
      openChat(chat.id);
    } catch (e) { toast(e.message); }
  }

  async function acceptSecret(chat) {
    if (!SecretChats.available()) return toast(t('secret.unavailable'));
    try {
      const pair = await SecretChats.newPair();
      await SecretChats.save(state.me.id, chat.id, pair, false);   // сначала ключ: потерять его нельзя
      await api('POST', `/api/secret/${chat.id}/accept`, { key: pair.pub });
      await loadChats();
      await loadLatest();
    } catch (e) { toast(e.message); }
  }

  async function decryptAll(list) {
    for (const m of list) {
      if (m.type !== 'secret' || m.plain) continue;
      try { m.plain = await SecretChats.decrypt(state.me.id, m); } catch { m.plain = null; }
    }
    return list;
  }
  const fetchMessages = async (path) => decryptAll(await api('GET', path));

  /** Отправить в секретный чат: текст и/или файл, зашифрованные на этом устройстве. */
  async function sendSecret(chat, text, file, extra = {}) {
    if (chat.secretState !== 'ready') throw new Error(t('err.secret_state'));
    const payload = { text };
    let fileId;
    if (file) {
      const sealed = await SecretChats.encryptFile(file);
      const up = await upload(new File([sealed.blob], 'encrypted', { type: 'application/octet-stream' }));
      fileId = up.id;
      payload.file = { name: file.name, mime: file.type, size: file.size, key: sealed.key, iv: sealed.iv, ...extra };
    }
    const body = await SecretChats.encrypt(state.me.id, chat.id, payload);
    if (fileId) body.file_id = fileId;
    await api('POST', `/api/secret/${chat.id}/messages`, body);
  }

  const blobUrls = new Map();      // id сообщения -> ссылка на расшифрованный файл в памяти
  function dropBlobs() { for (const u of blobUrls.values()) URL.revokeObjectURL(u); blobUrls.clear(); }
  async function secretUrl(msg) {
    if (blobUrls.has(msg.id)) return blobUrls.get(msg.id);
    const f = msg.plain.file;
    const res = await fetch(msg.meta.file.url, { credentials: 'same-origin' });
    if (!res.ok) throw new Error(t('err.file_not_found'));
    const data = await SecretChats.decryptFile(await res.arrayBuffer(), f.key, f.iv);
    // тип из сообщения собеседника: разрешаем только безопасные для показа
    const mime = String(f.mime || '').split(';')[0];
    const safe = /^(image\/(png|jpeg|gif|webp)|audio\/[\w.+-]+|video\/(mp4|webm|ogg|quicktime))$/.test(mime) ? mime : 'application/octet-stream';
    const url = URL.createObjectURL(new Blob([data], { type: safe }));
    blobUrls.set(msg.id, url);
    return url;
  }
  function renderSecretMedia(msg) {
    const f = msg.plain?.file;
    if (!f || !msg.meta?.file) return null;
    const mime = String(f.mime || '');
    const name = String(f.name || t('media.file')).slice(0, 200);
    const box = el('div', {}, el('span', { class: 'muted' }, '…'));
    const show = async () => {
      try {
        const url = await secretUrl(msg);
        if (f.voice) box.replaceChildren(voicePlayer({ url, duration: +f.duration || 0 }));
        else if (/^image\/(png|jpeg|gif|webp)$/.test(mime)) box.replaceChildren(el('img', { class: 'media-img', src: url, alt: name, onclick: () => openLightbox(url) }));
        else if (/^video\/(mp4|webm|ogg|quicktime)$/.test(mime)) box.replaceChildren(el('video', { class: 'media-video', src: url, controls: true }));
        else { const a = el('a', { href: url, download: name }); a.click(); }
      } catch (e) { box.replaceChildren(el('span', { class: 'error' }, e.message || t('secret.undecryptable'))); }
    };
    if (f.voice || /^(image\/(png|jpeg|gif|webp)|video\/(mp4|webm|ogg|quicktime))$/.test(mime)) show();
    else {
      box.replaceChildren(el('div', { class: 'file-box', onclick: show }, el('span', { class: 'file-icon' }, '📄'),
        el('span', {}, el('div', { class: 'file-name' }, name), el('div', { class: 'muted' }, fmtSize(+f.size || 0)))));
    }
    return box;
  }

  async function openSecretInfo(chat) {
    const fp = chat.secretState === 'ready' ? await SecretChats.fingerprint(state.me.id, chat.id) : null;
    modal(t('secret.title'), column(
      el('div', { class: 'profile-head' }, chatAvatar(chat, 'big'), el('div', { class: 'profile-name' }, chatName(chat))),
      el('div', {}, t('secret.about')),
      fp ? el('div', { class: 'section-title' }, t('secret.key')) : null,
      fp ? el('code', { class: 'secret-code' }, fp.match(/.{8}/g).join(' ')) : null,
      fp ? el('div', { class: 'muted' }, t('secret.key_hint', { name: chatName(chat) })) : null,
      field(t('secret.timer'), choice([0, 5, 30, 60, 3600, 86400, 604800], chat.ttl, ttlLabel, (v) => api('POST', `/api/secret/${chat.id}/ttl`, { ttl: +v }))),
      muteToggle(chat),
      deleteChatButton(chat, 'secret.close', 'secret.close_confirm')), null);
  }

  // ---------------------------------------------------------------- автоудаление и удаление чатов
  function ttlLabel(s) {
    s = +s;
    if (!s) return t('common.off');
    const [n, unit] = s >= 2592000 ? [s / 2592000, 'month'] : s >= 604800 ? [s / 604800, 'week'] : s >= 86400 ? [s / 86400, 'day']
      : s >= 3600 ? [s / 3600, 'hour'] : s >= 60 ? [s / 60, 'minute'] : [s, 'second'];
    return t('ttl.' + unit, { n });
  }
  const isService = (chat) => chat.peer?.username === 'messenger_service';
  const ttlField = (chat) => (isService(chat) ? null : field(t('ttl.title'), choice(state.config.ttl_choices || [0], chat.ttl, ttlLabel,
    (v) => api('POST', `/api/chats/${chat.id}/ttl`, { ttl: +v }))));
  function deleteChatButton(chat, label, question) {
    if (isService(chat)) return null;
    return el('button', { class: 'danger', onclick: async () => {
      if (!confirm(t(question))) return;
      try { await api('DELETE', `/api/chats/${chat.id}`); closeModal(); } catch (e) { toast(e.message); }
    } }, t(label));
  }

  /** Убрать из фото скрытые данные (место съёмки, модель телефона): перерисовываем картинку. */
  async function cleanImage(file) {
    if (!/^image\/(png|jpeg|webp)$/.test(file.type)) return file;
    const bmp = await createImageBitmap(file);
    const c = el('canvas');
    c.width = bmp.width;
    c.height = bmp.height;
    c.getContext('2d').drawImage(bmp, 0, 0);
    bmp.close();
    const blob = await new Promise((r) => c.toBlob(r, file.type, 0.92));
    if (!blob) throw new Error(t('err.image_required'));
    return new File([blob], file.name, { type: blob.type });
  }

  // ================================================================ профили и инфо о чате
  async function openProfile(userId) {
    if (userId === state.me.id) return openSettings();
    const u = await api('GET', `/api/users/${userId}`);
    const body = el('div', {},
      el('div', { class: 'profile-head' },
        avatar(userName(u), u.id, { size: 'big', url: u.avatar, online: u.online }),
        el('div', { class: 'profile-name' }, (u.is_bot ? '🤖 ' : '') + userName(u)),
        el('div', { class: 'muted' }, lastSeenText(u))),
      el('div', { class: 'profile-row' }, el('span', {}, '@' + u.username), el('span', { class: 'muted' }, t('profile.username_label'))),
      u.bio ? el('div', { class: 'profile-row' }, el('span', {}, u.bio), el('span', { class: 'muted' }, t('profile.bio'))) : null,
      el('div', { class: 'column' },
        u.is_deleted ? null : el('button', { onclick: () => startPrivate(u.id, u.username).catch((e) => toast(e.message)) }, t('profile.send_message')),
        u.is_deleted || u.is_bot || u.blocked ? null : el('button', { class: 'secondary', onclick: () => startSecret(u.id) }, '🔒 ' + t('secret.start')),
        u.is_deleted || u.username === 'messenger_service' ? null : el('button', { class: 'secondary', onclick: async () => {
          if (!u.blocked && !confirm(t('block.confirm', { name: userName(u) }))) return;
          try { await api(u.blocked ? 'DELETE' : 'POST', `/api/blocks/${u.id}`); await loadChats(); closeModal(); } catch (e) { toast(e.message); }
        } }, t(u.blocked ? 'block.unblock' : 'block.block'))));
    modal(t('profile.title'), body, null);
  }

  function muteToggle(chat) {
    const box = el('input', { type: 'checkbox' });
    box.checked = chat.muted;
    box.onchange = async () => {
      await api('POST', `/api/chats/${chat.id}/mute`, { muted: box.checked });
      chat.muted = box.checked;
      renderChats();
    };
    return el('label', { class: 'check-item' }, box, t('chat.mute'));
  }

  function openChatInfo() {
    const chat = state.current;
    if (!chat) return;
    if (chat.secret) return openSecretInfo(chat);
    if (chat.type === 'private' && !chat.is_saved) return openProfileWithMute(chat);
    if (chat.is_saved) {
      return modal(t('chat.saved'), el('div', { class: 'profile-head' }, chatAvatar(chat, 'big'),
        el('div', { class: 'muted' }, t('chat.saved_hint')), ttlField(chat)), null);
    }
    const isOwner = chat.owner_id === state.me.id;
    let avatarFileId;
    const av = el('div', {}, chatAvatar(chat, 'big'));
    const title = el('input', { value: chat.title, maxlength: 64, disabled: !isOwner });
    const members = el('div', {});
    for (const m of chat.members) {
      members.append(el('div', { class: 'member-row', onclick: () => openProfile(m.id) },
        userAvatar(m, 'small'),
        el('div', { class: 'item-body' },
          el('div', {}, userName(m) + (m.id === chat.owner_id ? ' 👑' : '')),
          el('div', { class: 'muted' }, lastSeenText(m))),
        isOwner && m.id !== state.me.id ? el('button', { class: 'icon', title: t('group.remove'), onclick: async (e) => {
          e.stopPropagation();
          if (!confirm(t('group.remove_confirm', { name: userName(m) }))) return;
          try { await api('DELETE', `/api/chats/${chat.id}/members/${m.id}`); closeModal(); } catch (err) { toast(err.message); }
        } }, '✕') : null));
    }
    const body = el('div', { style: 'display:flex;flex-direction:column;gap:10px' },
      el('div', { class: 'profile-head' }, av,
        isOwner ? el('button', { class: 'link', onclick: async () => {
          const file = await pickFile('image/png,image/jpeg,image/gif,image/webp');
          if (!file) return;
          try { const f = await upload(await cleanImage(file)); avatarFileId = f.id; av.replaceChildren(avatar(chat.title, -chat.id, { size: 'big', url: f.url })); }
          catch (e) { toast(e.message); }
        } }, t('group.change_photo')) : null),
      field(t('group.title'), title),
      muteToggle(chat),
      el('div', { class: 'row-between' },
        el('div', { class: 'section-title' }, t('group.members_count', { n: chat.members.length })),
        el('button', { class: 'link', onclick: addMembers }, '＋ ' + t('common.add'))),
      members,
      isOwner ? ttlField(chat) : null,
      el('button', { class: 'danger', onclick: leaveGroup }, t('group.leave')),
      isOwner ? deleteChatButton(chat, 'group.delete', 'group.delete_confirm') : null);
    modal(t('group.info'), body, isOwner ? async () => {
      const patch = {};
      if (title.value.trim() !== chat.title) patch.title = title.value;
      if (avatarFileId !== undefined) patch.avatar_file_id = avatarFileId;
      if (Object.keys(patch).length) await api('PATCH', `/api/chats/${chat.id}`, patch);
    } : null, t('common.save'));
  }

  async function openProfileWithMute(chat) {
    await openProfile(chat.peer.id);
    $('modal-body').append(column(muteToggle(chat), ttlField(chat), deleteChatButton(chat, 'chat.delete', 'chat.delete_confirm')));
  }

  async function addMembers() {
    const chat = state.current;
    const picker = await pickUsers(chat.members.map((m) => m.id));
    modal(t('group.add_members'), picker.box, async () => {
      for (const id of picker.selected()) await api('POST', `/api/chats/${chat.id}/members`, { user_id: id });
    }, t('common.add'));
  }

  async function leaveGroup() {
    if (!confirm(t('group.leave_confirm'))) return;
    try { await api('POST', `/api/chats/${state.current.id}/leave`); closeModal(); } catch (e) { toast(e.message); }
  }

  $('chat-info').onclick = openChatInfo;

  // ================================================================ открытый чат
  async function openChat(id) {
    const chat = state.chats.find((c) => c.id === id);
    if (!chat) return;
    if (state.current?.id !== id) { cancelContext(); dropBlobs(); }
    state.current = chat;
    $('empty').classList.add('hidden');
    $('chat-view').classList.remove('hidden');
    $('main').classList.add('chat-open');
    $('chat-search').classList.add('hidden');
    renderChats();
    renderHeader();
    renderPinned();
    await loadLatest();
    $('input').focus();
    emit('chat:open', chat);
  }

  async function loadLatest() {
    const chat = state.current;
    const msgs = await fetchMessages(`/api/chats/${chat.id}/messages?limit=${PAGE}`);
    if (state.current?.id !== chat.id) return;
    state.messages = msgs;
    state.hasMore = msgs.length >= PAGE;
    state.hasNewer = false;
    renderMessages(true);
    markRead();
  }

  function closeChat() {
    state.current = null;
    state.messages = [];
    $('messages').replaceChildren();
    dropBlobs();
    $('chat-view').classList.add('hidden');
    $('empty').classList.remove('hidden');
    $('main').classList.remove('chat-open');
    renderChats();
  }
  $('back').onclick = closeChat;

  function renderHeader() {
    const chat = state.current;
    if (!chat) return;
    const av = chatAvatar(chat);
    av.id = 'chat-avatar';
    $('chat-avatar').replaceWith(av);
    $('chat-title').textContent = (chat.secret ? '🔒 ' : '') + chatName(chat) + (chat.muted ? ' 🔕' : '');
    const typing = typingText(chat.id);
    let sub;
    if (typing) sub = typing;
    else if (chat.is_saved) sub = t('chat.saved_sub');
    else if (chat.type === 'group') sub = t('group.members_online', { n: chat.members.length, online: chat.members.filter((m) => m.online).length });
    else sub = lastSeenText(chat.peer);
    if (chat.ttl) sub += ' · ⏱ ' + ttlLabel(chat.ttl);
    $('chat-subtitle').textContent = sub;
    $('toggle-search').classList.toggle('hidden', !!chat.secret);
    renderBanner(chat);
    $('chat-subtitle').classList.toggle('accent', !!typing || (chat.type === 'private' && !!chat.peer?.online));
  }

  /** Плашка вместо поля ввода: приглашение в секретный чат, блокировка, потерянные ключи. */
  function renderBanner(chat) {
    const box = $('chat-banner');
    let content = null;
    const st = chat.secretState;
    if (chat.secret && st === 'pending' && !chat.secret.initiator) {
      content = [t('secret.invite', { name: chatName(chat) }),
        el('button', { onclick: () => acceptSecret(chat) }, t('secret.accept')),
        el('button', { class: 'secondary', onclick: () => api('DELETE', `/api/chats/${chat.id}`).catch((e) => toast(e.message)) }, t('secret.decline'))];
    } else if (chat.secret && st === 'pending') content = [t('secret.waiting')];
    else if (chat.secret && st === 'lost') content = [t('secret.lost')];
    else if (chat.secret && st === 'tampered') content = ['⚠ ' + t('secret.tampered')];
    else if (chat.blocked) {
      content = [t('block.you_blocked'), el('button', { onclick: async () => {
        try { await api('DELETE', `/api/blocks/${chat.peer.id}`); await loadChats(); } catch (e) { toast(e.message); }
      } }, t('block.unblock'))];
    } else if (chat.peer?.is_deleted) content = [t('user.deleted')];
    box.classList.toggle('hidden', !content);
    $('composer').classList.toggle('hidden', !!content || !!state.recording);
    if (content) box.replaceChildren(...content);
  }

  function renderPinned() {
    const chat = state.current;
    const p = chat?.pinned;
    $('pinned').classList.toggle('hidden', !p);
    if (p) $('pinned-text').textContent = previewText(p);
  }
  $('pinned').onclick = (e) => { if (e.target !== $('unpin') && state.current?.pinned) jumpTo(state.current.pinned.id); };
  $('unpin').onclick = () => api('POST', `/api/chats/${state.current.id}/pin`, { message_id: null }).catch((e) => toast(e.message));

  // ---------------------------------------------------------------- сообщения
  function isReadByOthers(msg) {
    const chat = state.current;
    if (!chat || chat.is_saved) return true;
    return Object.entries(chat.read_state).some(([uid, last]) => +uid !== state.me.id && last >= msg.id);
  }

  function renderMessages(scrollToEnd) {
    const box = $('messages');
    box.replaceChildren();
    let prev = null;
    for (const msg of state.messages) {
      if (!prev || !sameDay(new Date(prev.created_at * 1000), new Date(msg.created_at * 1000))) {
        box.append(el('div', { class: 'date-sep' }, fmtDay(msg.created_at)));
      }
      box.append(renderMessage(msg));
      prev = msg;
    }
    if (scrollToEnd) scrollToBottom();
    updateScrollButton();
  }

  function appendMessage(msg) {
    if (state.messages.some((m) => m.id === msg.id)) return;
    const prev = state.messages[state.messages.length - 1];
    state.messages.push(msg);
    const box = $('messages');
    if (!prev || !sameDay(new Date(prev.created_at * 1000), new Date(msg.created_at * 1000))) {
      box.append(el('div', { class: 'date-sep' }, fmtDay(msg.created_at)));
    }
    box.append(renderMessage(msg));
  }

  function replaceMessage(msg) {
    const old = $('messages').querySelector(`.msg[data-id="${msg.id}"]`);
    if (old) old.replaceWith(renderMessage(msg));
  }

  function updateTicks() {
    for (const msg of state.messages) {
      const t = $('messages').querySelector(`.msg[data-id="${msg.id}"] .ticks`);
      if (t) t.textContent = isReadByOthers(msg) ? '✓✓' : '✓';
    }
  }

  function scrollToBottom() {
    const box = $('messages');
    box.scrollTop = box.scrollHeight;
    // картинки догружаются позже — докрутим ещё раз
    setTimeout(() => { box.scrollTop = box.scrollHeight; }, 150);
  }

  let pendingBelow = 0;
  function updateScrollButton(add = 0) {
    const box = $('messages');
    const far = box.scrollHeight - box.scrollTop - box.clientHeight > 300 || state.hasNewer;
    pendingBelow = far ? pendingBelow + add : 0;
    $('scroll-down').classList.toggle('hidden', !far);
    $('scroll-badge').textContent = pendingBelow;
    $('scroll-badge').classList.toggle('hidden', !pendingBelow);
  }
  $('scroll-down').onclick = async () => {
    pendingBelow = 0;
    if (state.hasNewer) await loadLatest(); else scrollToBottom();
    updateScrollButton();
  };

  $('messages').addEventListener('scroll', async () => {
    const box = $('messages');
    updateScrollButton();
    if (state.loading || !state.current) return;
    const chat = state.current;
    if (box.scrollTop < 150 && state.hasMore && state.messages.length) {
      state.loading = true;
      try {
        const older = await fetchMessages(`/api/chats/${chat.id}/messages?before=${state.messages[0].id}&limit=${PAGE}`);
        if (state.current?.id !== chat.id) return;
        state.hasMore = older.length >= PAGE;
        const prevHeight = box.scrollHeight;
        state.messages = [...older, ...state.messages];
        renderMessages(false);
        box.scrollTop += box.scrollHeight - prevHeight;
      } finally { state.loading = false; }
    } else if (state.hasNewer && box.scrollHeight - box.scrollTop - box.clientHeight < 150) {
      state.loading = true;
      try {
        const newer = await fetchMessages(`/api/chats/${chat.id}/messages?after=${state.messages[state.messages.length - 1].id}&limit=${PAGE}`);
        if (state.current?.id !== chat.id) return;
        state.hasNewer = newer.length >= PAGE;
        for (const m of newer) appendMessage(m);
        markRead();
      } finally { state.loading = false; }
    }
  });

  async function jumpTo(messageId) {
    const chat = state.current;
    let row = $('messages').querySelector(`.msg[data-id="${messageId}"]`);
    if (!row) {
      const msgs = await api('GET', `/api/chats/${chat.id}/messages?around=${messageId}`);
      if (state.current?.id !== chat.id) return;
      state.messages = msgs;
      state.hasMore = true;
      state.hasNewer = msgs.filter((m) => m.id > messageId).length >= 30;
      renderMessages(false);
      row = $('messages').querySelector(`.msg[data-id="${messageId}"]`);
    }
    if (!row) return toast(t('err.message_not_found'));
    row.scrollIntoView({ block: 'center' });
    row.classList.add('highlight');
    setTimeout(() => row.classList.remove('highlight'), 1500);
    updateScrollButton();
  }

  // ---------------------------------------------------------------- голосовой плеер
  let playingAudio = null;
  function voicePlayer(file) {
    const audio = new Audio(file.url);
    audio.preload = 'metadata';
    const total = () => (isFinite(audio.duration) && audio.duration > 0 ? audio.duration : file.duration || 0);
    const btn = el('button', { class: 'voice-btn', type: 'button' }, '▶');
    const fill = el('div', { class: 'voice-fill' });
    const bar = el('div', { class: 'voice-bar' }, fill);
    const time = el('div', { class: 'voice-time' }, fmtDuration(file.duration));
    btn.onclick = () => {
      if (audio.paused) {
        if (playingAudio && playingAudio !== audio) playingAudio.pause();
        playingAudio = audio;
        audio.play().catch(() => toast(t('voice.play_error')));
      } else audio.pause();
    };
    audio.onplay = () => { btn.textContent = '❚❚'; };
    audio.onpause = () => { btn.textContent = '▶'; };
    audio.onended = () => { btn.textContent = '▶'; fill.style.width = '0'; time.textContent = fmtDuration(total()); };
    audio.ontimeupdate = () => {
      const t = total();
      fill.style.width = t ? Math.min(100, (audio.currentTime / t) * 100) + '%' : '0';
      time.textContent = fmtDuration(audio.currentTime) + ' / ' + fmtDuration(t);
    };
    bar.onclick = (e) => {
      const r = bar.getBoundingClientRect();
      const t = total();
      if (t) audio.currentTime = ((e.clientX - r.left) / r.width) * t;
    };
    return el('div', { class: 'voice' }, btn, el('div', { class: 'voice-body' }, bar, time));
  }

  function renderMedia(msg) {
    if (msg.type === 'secret') return renderSecretMedia(msg);
    const f = msg.meta?.file;
    if (!f) return null;
    switch (msg.type) {
      case 'image':
        return el('img', { class: 'media-img', src: f.url, alt: f.name, loading: 'lazy', onclick: () => openLightbox(f.url) });
      case 'video':
        return el('video', { class: 'media-video', src: f.url, controls: true, preload: 'metadata' });
      case 'voice':
        return voicePlayer(f);
      default:
        return el('a', { class: 'file-box', href: f.url, download: f.name, target: '_blank', rel: 'noopener' },
          el('span', { class: 'file-icon' }, '📄'),
          el('span', {}, el('div', { class: 'file-name' }, f.name), el('div', { class: 'muted' }, fmtSize(f.size))));
    }
  }

  function openLightbox(url) {
    $('lightbox-img').src = url;
    $('lightbox').classList.remove('hidden');
  }
  $('lightbox').onclick = () => $('lightbox').classList.add('hidden');

  function renderMessage(msg) {
    const mine = msg.sender?.id === state.me.id;
    const isGroup = state.current?.type === 'group';
    const row = el('div', { class: 'msg' + (mine ? ' mine' : '') + (msg.type === 'system' ? ' system' : '') });
    row.dataset.id = msg.id;
    if (msg.type === 'system') {
      row.append(el('div', { class: 'bubble' }, sysText(msg)));
      for (const fn of decorators) { try { fn(msg, row); } catch (e) { console.error(e); } }
      return row;
    }
    const showName = !mine && msg.sender && (isGroup || msg.sender.is_bot);
    const bubble = el('div', { class: 'bubble' },
      msg.forwarded_from ? el('div', { class: 'forwarded' }, '↪ ' + t('msg.forwarded_from', { name: msg.forwarded_from })) : null,
      showName ? el('div', { class: 'sender', onclick: () => openProfile(msg.sender.id) }, userName(msg.sender)) : null,
      msg.reply ? el('div', { class: 'quote', onclick: () => !msg.reply.deleted && jumpTo(msg.reply.id) },
        el('div', { class: 'quote-name' }, msg.reply.sender_name || t('msg.message')),
        el('div', { class: 'quote-text' }, msg.reply.deleted ? t('msg.deleted') : previewText({ ...msg.reply, meta: { file: { name: msg.reply.file_name } } }))) : null,
      renderMedia(msg),
      msgText(msg) ? el('div', { class: 'text' + (msg.type === 'secret' && !msg.plain ? ' muted' : '') }, richText(msgText(msg))) : null,
      el('div', { class: 'msg-footer' },
        msg.expires_at || msg.ttl ? el('span', { title: t('ttl.title') }, '⏱') : null,
        msg.edited ? el('span', {}, t('msg.edited')) : null,
        el('span', { class: 'time' }, fmtTime(msg.created_at)),
        mine ? el('span', { class: 'ticks' }, isReadByOthers(msg) ? '✓✓' : '✓') : null));
    if (!mine && msg.sender && isGroup) {
      const a = userAvatar({ ...msg.sender, online: false }, 'small');
      a.onclick = () => openProfile(msg.sender.id);
      row.append(a);
    }
    row.append(bubble);
    const secret = msg.type === 'secret';
    row.append(el('div', { class: 'msg-actions' },
      secret ? null : el('button', { title: t('msg.reply'), onclick: () => startReply(msg) }, '↩'),
      el('button', { title: t('common.more'), onclick: (e) => { e.stopPropagation(); openContextMenu(msg, e.clientX, e.clientY, row); } }, '⋯')));
    row.addEventListener('contextmenu', (e) => { e.preventDefault(); openContextMenu(msg, e.clientX, e.clientY, row); });
    row.addEventListener('dblclick', (e) => { if (!secret && !e.target.closest('a,button,img,video')) startReply(msg); });
    if (secret) return row;      // плагины не видят секретные сообщения
    for (const fn of decorators) { try { fn(msg, row); } catch (e) { console.error(e); } }
    return row;
  }

  // ---------------------------------------------------------------- контекстное меню
  function openContextMenu(msg, x, y, row) {
    const chat = state.current;
    const mine = msg.sender?.id === state.me.id;
    const canDelete = mine || (chat.type === 'group' && chat.owner_id === state.me.id);
    const pinned = chat.pinned?.id === msg.id;
    const secret = msg.type === 'secret';
    const text = msgText(msg);
    const items = [
      secret ? null : ['↩ ' + t('msg.reply'), () => startReply(msg)],
      text && (!secret || msg.plain) ? ['📋 ' + t('msg.copy'), () => navigator.clipboard.writeText(text).then(() => toast(t('msg.copied')))] : null,
      mine && !secret && msg.type !== 'voice' && !msg.forwarded_from ? ['✏️ ' + t('msg.edit'), () => startEdit(msg)] : null,
      secret ? null : ['📌 ' + (pinned ? t('pin.unpin') : t('pin.pin')), () => api('POST', `/api/chats/${chat.id}/pin`, { message_id: pinned ? null : msg.id }).catch((e) => toast(e.message))],
      secret ? null : ['↪ ' + t('msg.forward'), () => forwardMessage(msg)],
      msg.meta?.file && !secret ? ['⬇ ' + t('msg.download'), () => { const a = el('a', { href: msg.meta.file.url, download: msg.meta.file.name }); a.click(); }] : null,
      ...actions.filter((a) => !secret && (!a.filter || a.filter(msg))).map((a) => [a.label, (item) => a.fn(msg, item || row)]),
      canDelete ? ['🗑 ' + t('msg.delete'), async () => {
        if (!confirm(t('msg.delete_confirm'))) return;
        try { await api('DELETE', `/api/messages/${msg.id}`); } catch (e) { toast(e.message); }
      }, 'danger-item'] : null,
    ].filter(Boolean);
    const menu = $('context-menu');
    menu.replaceChildren(...items.map(([label, fn, cls]) => {
      const b = el('button', { class: cls || '' }, label);
      b.onclick = (e) => { e.stopPropagation(); fn(b); menu.classList.add('hidden'); };
      return b;
    }));
    menu.classList.remove('hidden');
    const r = menu.getBoundingClientRect();
    menu.style.left = Math.min(x, innerWidth - r.width - 8) + 'px';
    menu.style.top = Math.min(y, innerHeight - r.height - 8) + 'px';
  }
  document.addEventListener('click', () => $('context-menu').classList.add('hidden'));
  window.addEventListener('blur', () => $('context-menu').classList.add('hidden'));

  async function forwardMessage(msg) {
    const list = el('div', {});
    for (const c of state.chats.filter((x) => !x.secret)) {
      list.append(el('div', { class: 'member-row', onclick: async () => {
        try {
          await api('POST', `/api/messages/${msg.id}/forward`, { chat_id: c.id });
          closeModal();
          toast(t('msg.forwarded_to', { chat: chatName(c) }));
        } catch (e) { toast(e.message); }
      } }, chatAvatar(c, 'small'), el('div', { class: 'item-body' }, chatName(c))));
    }
    modal(t('msg.forward_to'), list, null);
  }

  // ---------------------------------------------------------------- ответ / редактирование
  function showContext(title, text) {
    $('compose-context-title').textContent = title;
    $('compose-context-text').textContent = text;
    $('compose-context').classList.remove('hidden');
  }
  function cancelContext() {
    const wasEditing = !!state.editing;
    state.replyTo = null;
    state.editing = null;
    $('compose-context').classList.add('hidden');
    if (wasEditing) { input.value = ''; autosize(); }
    updateSendButton();
  }
  $('compose-context-cancel').onclick = cancelContext;

  function startReply(msg) {
    state.editing = null;
    state.replyTo = msg;
    showContext(t('msg.reply_to', { name: userName(msg.sender) }), previewText(msg));
    input.focus();
    updateSendButton();
  }

  function startEdit(msg) {
    state.replyTo = null;
    state.editing = msg;
    showContext(t('msg.editing'), previewText(msg));
    input.value = msg.text;
    autosize();
    input.focus();
    updateSendButton();
  }

  // ---------------------------------------------------------------- поиск по чату
  $('toggle-search').onclick = () => {
    const box = $('chat-search');
    box.classList.toggle('hidden');
    if (!box.classList.contains('hidden')) { $('chat-search-input').value = ''; $('chat-search-results').replaceChildren(); $('chat-search-input').focus(); }
  };
  let chatSearchTimer;
  $('chat-search-input').oninput = () => {
    clearTimeout(chatSearchTimer);
    const q = $('chat-search-input').value.trim();
    chatSearchTimer = setTimeout(async () => {
      if (!q) { $('chat-search-results').replaceChildren(); return; }
      const found = await api('GET', `/api/chats/${state.current.id}/search?q=${encodeURIComponent(q)}`);
      $('chat-search-results').replaceChildren(...(found.length ? found.map((m) =>
        el('div', { class: 'item', onclick: () => { $('chat-search').classList.add('hidden'); jumpTo(m.id); } },
          el('div', { class: 'item-body' },
            el('div', { class: 'item-top' },
              el('span', { class: 'item-title' }, m.sender?.display_name || ''),
              el('span', { class: 'item-time' }, fmtShort(m.created_at))),
            el('div', { class: 'item-sub' }, previewText(m))))) :
        [el('div', { class: 'muted', style: 'padding:8px 4px' }, t('search.nothing'))]));
    }, 300);
  };

  // ================================================================ отправка
  const input = $('input');
  let lastTyping = 0;
  let hintIndex = 0;

  function autosize() {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 160) + 'px';
  }

  window.addEventListener('resize', autosize);

  function updateSendButton() {
    const voice = !input.value.trim() && !state.editing;
    $('send').textContent = voice ? '🎤' : state.editing ? '✓' : '➤';
    $('send').title = voice ? t('voice.record') : t('common.send');
  }

  function currentHints() {
    const v = input.value;
    if (!v.startsWith('/') || v.includes(' ')) return [];
    return state.config.commands.filter((c) => ('/' + c.name).startsWith(v.toLowerCase()));
  }

  function renderHints() {
    const hints = currentHints();
    const box = $('command-hints');
    box.classList.toggle('hidden', !hints.length);
    hintIndex = Math.min(hintIndex, Math.max(hints.length - 1, 0));
    box.replaceChildren(...hints.map((c, i) => el('div', {
      class: i === hintIndex ? 'sel' : '',
      onclick: () => { input.value = '/' + c.name + ' '; renderHints(); input.focus(); },
    }, el('b', {}, '/' + c.name), ' — ' + cmdDescription(c))));
  }

  function sendTyping(action = 'typing') {
    if (state.current && Date.now() - lastTyping > 2500) {
      lastTyping = Date.now();
      api('POST', `/api/chats/${state.current.id}/typing`, { action }).catch(() => {});
    }
  }

  input.addEventListener('input', () => {
    autosize();
    renderHints();
    updateSendButton();
    if (input.value.trim()) sendTyping();
  });

  input.addEventListener('keydown', (e) => {
    const hints = currentHints();
    if (hints.length && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
      e.preventDefault();
      hintIndex = (hintIndex + (e.key === 'ArrowDown' ? 1 : hints.length - 1)) % hints.length;
      renderHints();
      return;
    }
    if (hints.length && e.key === 'Tab') {
      e.preventDefault();
      input.value = '/' + hints[hintIndex].name + ' ';
      renderHints();
      return;
    }
    if (e.key === 'ArrowUp' && !input.value) {
      const lastMine = [...state.messages].reverse().find((m) => m.sender?.id === state.me.id && !['voice', 'secret', 'system'].includes(m.type) && !m.forwarded_from);
      if (lastMine) { e.preventDefault(); startEdit(lastMine); }
      return;
    }
    if (e.key === 'Escape') { cancelContext(); return; }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      $('composer').requestSubmit();
    }
  });

  async function sendPayload(payload) {
    const chat = state.current;
    if (chat.secret) return sendSecret(chat, payload.text || '', payload.file);
    if (state.replyTo) payload.reply_to = state.replyTo.id;
    await api('POST', `/api/chats/${chat.id}/messages`, payload);
    if (state.hasNewer) await loadLatest();
  }

  $('composer').onsubmit = async (e) => {
    e.preventDefault();
    if (!state.current) return;
    const text = input.value.trim();
    if (!text && !state.editing) return startRecording();
    const editing = state.editing;
    input.value = '';
    autosize();
    renderHints();
    try {
      if (editing) await api('PATCH', `/api/messages/${editing.id}`, { text });
      else await sendPayload({ text });
      state.editing = null;
      cancelContext();
    } catch (err) {
      toast(err.message);
      input.value = text;
    }
    updateSendButton();
  };

  // ---------------------------------------------------------------- файлы
  $('attach').onclick = () => $('file-input').click();
  $('file-input').onchange = () => {
    const files = [...$('file-input').files];
    $('file-input').value = '';
    if (files.length) confirmFiles(files);
  };

  function confirmFiles(files) {
    if (!state.current) return;
    const preview = el('div', { class: 'upload-preview' });
    for (const f of files) {
      if (/^image\/(png|jpeg|gif|webp)$/.test(f.type)) {
        const img = el('img', { alt: f.name });
        img.src = URL.createObjectURL(f);
        preview.append(img);
      } else preview.append(el('div', { class: 'file-chip' }, '📄 ' + f.name + ' · ' + fmtSize(f.size)));
    }
    const caption = el('input', { placeholder: t('files.caption'), value: input.value.trim() });
    modal(files.length > 1 ? t('files.send_many', { n: files.length }) : t('files.send_one'), el('div', { style: 'display:flex;flex-direction:column;gap:10px' }, preview, caption), async () => {
      $('modal-ok').disabled = true;
      $('modal-ok').textContent = t('files.uploading');
      try {
        for (let i = 0; i < files.length; i++) {
          const file = await cleanImage(files[i]);
          const text = i === 0 ? caption.value : '';
          if (state.current.secret) await sendPayload({ file, text });
          else await sendPayload({ file_id: (await upload(file)).id, text });
        }
        if (caption.value && caption.value === input.value.trim()) { input.value = ''; autosize(); updateSendButton(); }
        cancelContext();
      } finally {
        $('modal-ok').disabled = false;
      }
    }, t('common.send'));
    caption.focus();
  }

  input.addEventListener('paste', (e) => {
    const files = [...(e.clipboardData?.files || [])];
    if (files.length) { e.preventDefault(); confirmFiles(files); }
  });

  let dragDepth = 0;
  document.addEventListener('dragenter', (e) => {
    if (!state.current || !e.dataTransfer?.types.includes('Files')) return;
    dragDepth++;
    $('drop-overlay').classList.remove('hidden');
  });
  document.addEventListener('dragleave', () => { if (--dragDepth <= 0) { dragDepth = 0; $('drop-overlay').classList.add('hidden'); } });
  document.addEventListener('dragover', (e) => { if (state.current) e.preventDefault(); });
  document.addEventListener('drop', (e) => {
    dragDepth = 0;
    $('drop-overlay').classList.add('hidden');
    if (!state.current) return;
    e.preventDefault();
    const files = [...(e.dataTransfer?.files || [])];
    if (files.length) confirmFiles(files);
  });

  // ---------------------------------------------------------------- голосовые
  async function startRecording() {
    if (state.recording) return;
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
      return toast(t('voice.unsupported'));
    }
    let stream;
    try { stream = await navigator.mediaDevices.getUserMedia({ audio: true }); }
    catch { return toast(t('voice.no_mic')); }
    const mime = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus', 'audio/mp4']
      .find((t) => MediaRecorder.isTypeSupported(t)) || '';
    const rec = new MediaRecorder(stream, mime ? { mimeType: mime } : {});
    const chunks = [];
    const startedAt = Date.now();
    const chat = state.current;
    const replyTo = state.replyTo;
    const r = { rec, cancelled: false };
    state.recording = r;
    rec.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
    const timer = setInterval(() => {
      $('rec-time').textContent = fmtDuration((Date.now() - startedAt) / 1000);
      lastTyping = 0;
      sendTyping('recording');
    }, 1000);
    rec.onstop = async () => {
      clearInterval(timer);
      stream.getTracks().forEach((t) => t.stop());
      state.recording = null;
      $('recording').classList.add('hidden');
      $('composer').classList.remove('hidden');
      const duration = (Date.now() - startedAt) / 1000;
      if (r.cancelled || duration < 0.7) return;
      const type = (rec.mimeType || 'audio/webm').split(';')[0];
      const ext = type.includes('ogg') ? 'ogg' : type.includes('mp4') ? 'm4a' : 'webm';
      try {
        const file = new File(chunks, `voice.${ext}`, { type });
        if (chat.secret) return await sendSecret(chat, '', file, { voice: true, duration });
        const f = await upload(file);
        const payload = { type: 'voice', file_id: f.id, duration };
        if (replyTo) payload.reply_to = replyTo.id;
        await api('POST', `/api/chats/${chat.id}/messages`, payload);
        if (state.replyTo === replyTo) cancelContext();
      } catch (e) { toast(e.message); }
    };
    rec.start(250);
    $('rec-time').textContent = '0:00';
    $('recording').classList.remove('hidden');
    $('composer').classList.add('hidden');
    sendTyping('recording');
  }
  $('rec-send').onclick = () => state.recording?.rec.stop();
  $('rec-cancel').onclick = () => { if (state.recording) { state.recording.cancelled = true; state.recording.rec.stop(); } };

  // ---------------------------------------------------------------- горячие клавиши
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (!$('lightbox').classList.contains('hidden')) $('lightbox').classList.add('hidden');
    else if (!$('context-menu').classList.contains('hidden')) $('context-menu').classList.add('hidden');
    else if (!$('modal').classList.contains('hidden')) closeModal();
    else if (!$('chat-search').classList.contains('hidden')) $('chat-search').classList.add('hidden');
  });

  // ================================================================ поехали
  initI18n().then(async () => {
    state.session = await api('GET', '/api/session').catch(() => null);
    updateSendButton();
    if (!state.session) { toast(t('err.internal'), 10000); return; }
    $('auth-toggle').classList.toggle('hidden', state.session.registration === 'closed');
    if (state.session.locked) showLock();
    else if (state.session.authenticated) start();
    else $('auth').classList.remove('hidden');
  });
})();
