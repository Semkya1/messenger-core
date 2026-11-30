"""Пример: фильтр сообщений (модерация). Меняет текст или блокирует сообщение."""
import re

NAME = "word_filter"

BAD_WORDS = ["дурак", "идиот"]          # дополните своим списком
MAX_LINKS = 3
# Простое выражение без вложенных повторов: на "(...+.*){4,}" одно хитрое сообщение вешало весь сервер (ReDoS)
LINK = re.compile(r"https?://", re.I)


def setup(api):
    api.add_translations({
        "en": {"word_filter.spam": "Looks like spam: too many links"},
        "ru": {"word_filter.spam": "Похоже на спам: слишком много ссылок"},
    })

    @api.on("message:before")
    def moderate(draft):
        if len(LINK.findall(draft["text"])) > MAX_LINKS:
            raise api.reject("word_filter.spam")   # ключ перевода — пользователь увидит текст на своём языке
        text = draft["text"]
        for word in BAD_WORDS:
            text = re.sub(re.escape(word), lambda m: "*" * len(m.group()), text, flags=re.I)
        draft["text"] = text
        return draft
