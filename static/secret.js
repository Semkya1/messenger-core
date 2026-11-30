/* Секретные чаты: сквозное шифрование на WebCrypto.
 *
 * ECDH P-256 (свежая пара ключей на каждый чат) -> HKDF-SHA-256 -> два ключа AES-256-GCM, по одному на направление.
 * Закрытые ключи неизвлекаемые и лежат в IndexedDB этого браузера; сервер видит только открытые ключи и шифротекст.
 * Номер сообщения, чат и направление входят в аутентифицированные данные: повтор, подмена и перенос не проходят.
 */
(() => {
  const enc = new TextEncoder();
  const dec = new TextDecoder();
  const subtle = window.crypto?.subtle;
  const EC = { name: 'ECDH', namedCurve: 'P-256' };

  const b64 = (buf) => {
    let s = '';
    for (const b of new Uint8Array(buf)) s += String.fromCharCode(b);
    return btoa(s);
  };
  const unb64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));

  // ---------------------------------------------------------------- хранилище
  let dbPromise;
  function open() {
    dbPromise ||= new Promise((resolve, reject) => {
      const r = indexedDB.open('messenger-secret', 1);
      r.onupgradeneeded = () => r.result.createObjectStore('chats');
      r.onsuccess = () => resolve(r.result);
      r.onerror = () => reject(r.error);
    });
    return dbPromise;
  }
  /** Чтение и запись одной транзакцией: две вкладки не возьмут один номер сообщения. */
  async function update(key, fn) {
    const db = await open();
    return new Promise((resolve, reject) => {
      const tx = db.transaction('chats', 'readwrite');
      const store = tx.objectStore('chats');
      let result;
      const get = store.get(key);
      get.onsuccess = () => {
        try {
          const next = fn(get.result, (r) => { result = r; });
          if (next === null) store.delete(key);
          else if (next !== undefined) store.put(next, key);
        } catch (e) { tx.abort(); reject(e); }
      };
      tx.oncomplete = () => resolve(result);
      tx.onerror = () => reject(tx.error);
    });
  }
  const read = (key) => update(key, (v, out) => { out(v); });

  // ---------------------------------------------------------------- ключи
  async function newPair() {
    const pair = await subtle.generateKey(EC, false, ['deriveBits']);
    return { priv: pair.privateKey, pub: b64(await subtle.exportKey('raw', pair.publicKey)) };
  }

  async function derive(chatId, rec, peerPub, initiator) {
    const peerKey = await subtle.importKey('raw', unb64(peerPub), EC, false, []);   // проверяет, что точка на кривой
    const shared = await subtle.deriveBits({ name: 'ECDH', public: peerKey }, rec.priv, 256);
    const a = unb64(initiator ? rec.pub : peerPub);
    const b = unb64(initiator ? peerPub : rec.pub);
    const transcript = new Uint8Array([...enc.encode(`messenger-core secret v1|${chatId}|`), ...a, ...b]);
    const salt = await subtle.digest('SHA-256', transcript);
    const base = await subtle.importKey('raw', shared, 'HKDF', false, ['deriveKey', 'deriveBits']);
    const hkdf = (label) => ({ name: 'HKDF', hash: 'SHA-256', salt, info: enc.encode(label) });
    const aes = (label, usage) => subtle.deriveKey(hkdf(label), base, { name: 'AES-GCM', length: 256 }, false, [usage]);
    return {
      sendKey: await aes(initiator ? 'initiator' : 'responder', 'encrypt'),
      recvKey: await aes(initiator ? 'responder' : 'initiator', 'decrypt'),
      // свои сообщения тоже нужно читать после перезагрузки страницы
      ownKey: await aes(initiator ? 'initiator' : 'responder', 'decrypt'),
      fingerprint: [...new Uint8Array(await subtle.deriveBits(hkdf('fingerprint'), base, 256))]
        .map((x) => x.toString(16).padStart(2, '0')).join(''),
    };
  }

  const aad = (chatId, initiator, n) => enc.encode(`${chatId}|${initiator ? 'i' : 'r'}|${n}`);
  // Содержимое пишет собеседник: приводим к ожидаемым типам, чтобы мусор не сломал показ чата
  const str = (v, max) => (typeof v === 'string' ? v.slice(0, max) : '');
  const num = (v, max) => (Number.isFinite(v) && v >= 0 && v <= max ? v : 0);
  function clean(p) {
    const out = { text: str(p?.text, 4000) };
    const f = p?.file;
    if (f && typeof f === 'object') {
      out.file = {
        // без символов, разворачивающих текст: «фотоgpj.exe» не притворится картинкой
        name: str(f.name, 200).replace(/[\u0000-\u001f\u007f\u200b-\u200f\u202a-\u202e\u2060-\u2069\\/:*?"<>|]/g, '_'),
        mime: str(f.mime, 100), key: str(f.key, 100), iv: str(f.iv, 100),
        size: num(f.size, 1e10), duration: num(f.duration, 3600), voice: f.voice === true,
      };
    }
    return out;
  }

  const id = (userId, chatId) => `${userId}:${chatId}`;

  window.SecretChats = {
    available: () => !!(subtle && window.indexedDB && window.isSecureContext),
    newPair,

    /** Сохранить свою пару ключей для созданного или принятого чата. */
    save: (userId, chatId, pair, initiator) =>
      update(id(userId, chatId), () => ({ ...pair, initiator, n: 0, seen: {} })),

    /** Готов ли чат: 'ready' | 'pending' | 'lost' (ключей нет на этом устройстве) | 'tampered'. */
    async activate(userId, chat) {
      const key = id(userId, chat.id);
      const s = chat.secret;
      const rec = await read(key);
      if (!rec) return s.status === 'pending' && !s.initiator ? 'pending' : 'lost';
      const mine = s.initiator ? s.initiator_key : s.peer_key;
      const peer = s.initiator ? s.peer_key : s.initiator_key;
      if (rec.keys) return mine === rec.pub && peer === rec.peerPub ? 'ready' : 'tampered';
      if (s.status !== 'active' || !peer) return 'pending';
      if (mine !== rec.pub || rec.initiator !== s.initiator) return 'tampered';
      const keys = await derive(chat.id, rec, peer, rec.initiator);
      // после вывода ключей закрытый ключ больше не нужен — стираем
      await update(key, (v) => (v && !v.keys ? { pub: v.pub, initiator: v.initiator, n: v.n, seen: v.seen, peerPub: peer, keys } : undefined));
      return 'ready';
    },

    async fingerprint(userId, chatId) { return (await read(id(userId, chatId)))?.keys?.fingerprint || null; },

    async encrypt(userId, chatId, payload) {
      const rec = await update(id(userId, chatId), (v, out) => {
        if (!v?.keys) throw new Error('no keys');
        v.n += 1;
        out({ key: v.keys.sendKey, n: v.n, initiator: v.initiator });
        return v;
      });
      const iv = crypto.getRandomValues(new Uint8Array(12));
      const ct = await subtle.encrypt(
        { name: 'AES-GCM', iv, additionalData: aad(chatId, rec.initiator, rec.n) }, rec.key, enc.encode(JSON.stringify(payload)));
      return { n: rec.n, iv: b64(iv), ct: b64(ct) };
    },

    /** Расшифровать сообщение. Бросает ошибку, если оно подделано, повторено или ключей нет. */
    async decrypt(userId, msg) {
      const key = id(userId, msg.chat_id);
      const rec = await read(key);
      const e = msg.meta?.enc;
      if (!rec?.keys || !e) throw new Error('no keys');
      const own = msg.sender?.id === userId;
      const fromInitiator = own ? rec.initiator : !rec.initiator;
      const plain = await subtle.decrypt(
        { name: 'AES-GCM', iv: unb64(e.iv), additionalData: aad(msg.chat_id, fromInitiator, e.n) },
        own ? rec.keys.ownKey : rec.keys.recvKey, unb64(e.ct));
      // один номер — одно сообщение: сервер не может показать старое сообщение (и своё тоже) ещё раз под новым id
      const slot = (own ? 'own' : 'peer') + e.n;
      const ok = await update(key, (v, out) => {
        const known = v.seen[slot];
        out(known === undefined || known === msg.id);
        if (known !== undefined) return undefined;
        v.seen[slot] = msg.id;
        return v;
      });
      if (!ok) throw new Error('replay');
      return clean(JSON.parse(dec.decode(plain)));
    },

    async encryptFile(file) {
      const key = await subtle.generateKey({ name: 'AES-GCM', length: 256 }, true, ['encrypt']);
      const iv = crypto.getRandomValues(new Uint8Array(12));
      const ct = await subtle.encrypt({ name: 'AES-GCM', iv }, key, await file.arrayBuffer());
      return { blob: new Blob([ct]), key: b64(await subtle.exportKey('raw', key)), iv: b64(iv) };
    },

    async decryptFile(data, keyB64, ivB64) {
      const key = await subtle.importKey('raw', unb64(keyB64), 'AES-GCM', false, ['decrypt']);
      return subtle.decrypt({ name: 'AES-GCM', iv: unb64(ivB64) }, key, data);
    },

    forget: (userId, chatId) => update(id(userId, chatId), () => null),

    /** Стереть ключи чатов, которых больше нет на сервере. */
    async prune(userId, chatIds) {
      const db = await open();
      const keep = new Set(chatIds.map((c) => id(userId, c)));
      await new Promise((resolve) => {
        const tx = db.transaction('chats', 'readwrite');
        const store = tx.objectStore('chats');
        const all = store.getAllKeys();
        all.onsuccess = () => all.result.forEach((k) => { if (k.startsWith(userId + ':') && !keep.has(k)) store.delete(k); });
        tx.oncomplete = tx.onerror = resolve;
      });
    },

    /** Стереть все ключи пользователя (при выходе). */
    wipe(userId) { return this.prune(userId, []); },
  };
})();
