from . import i18n


class HttpError(Exception):
    """Ошибка для клиента. `key` — ключ перевода (err.*) или готовый текст."""

    def __init__(self, status, key, extra=None, **params):
        super().__init__(key)
        self.status = status
        self.key = key
        self.extra = extra or {}      # дополнительные поля JSON-ответа
        self.params = params

    @property
    def message(self):
        return i18n.t(self.key, **self.params)
