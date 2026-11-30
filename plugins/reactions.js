// Клиентская часть плагина reactions. Доступен глобальный объект Messenger.
(() => {
  let EMOJIS = ['👍', '❤️', '😂', '😮', '😢', '🔥'];
  Messenger.api('GET', '/api/plugins/reactions/emojis').then((e) => { EMOJIS = e; }).catch(() => {});

  const toggle = (msg, emoji) =>
    Messenger.api('POST', '/api/plugins/reactions/toggle', { message_id: msg.id, emoji })
      .catch((e) => Messenger.toast(e.message));

  // Пункт «Реакция» в меню сообщения
  Messenger.addMessageAction(Messenger.t('reactions.action'), (msg, button) => {
    document.querySelector('.reaction-picker')?.remove();
    const picker = Messenger.el('div', { class: 'reaction-picker' },
      EMOJIS.map((e) => Messenger.el('button', { onclick: () => { toggle(msg, e); picker.remove(); } }, e)));
    const r = button.getBoundingClientRect();
    picker.style.left = Math.max(8, Math.min(r.left - 100, innerWidth - 280)) + 'px';
    picker.style.top = Math.max(8, r.top - 48) + 'px';
    document.body.append(picker);
    setTimeout(() => document.addEventListener('click', () => picker.remove(), { once: true }));
  });

  // Отрисовка реакций под текстом
  Messenger.addMessageDecorator((msg, row) => {
    if (!msg.reactions?.length) return;
    const box = Messenger.el('div', { class: 'reactions' },
      msg.reactions.map((r) => Messenger.el('button', {
        class: 'reaction' + (r.users.includes(Messenger.me.id) ? ' mine' : ''),
        onclick: () => toggle(msg, r.emoji),
      }, `${r.emoji} ${r.users.length}`)));
    row.querySelector('.bubble').insertBefore(box, row.querySelector('.msg-footer'));
  });
})();
