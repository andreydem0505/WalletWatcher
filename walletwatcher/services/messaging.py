"""Command replies through the persistent Telegram outbox."""
from uuid import uuid4


class Replies:
    def __init__(self, settings, outbox):
        self.settings, self.outbox = settings, outbox

    def reply(self, chat, text):
        # Plain text avoids user-supplied Markdown/HTML breaking command replies.
        for start in range(0, len(text), 1500):
            self.outbox.enqueue(chat, text[start:start + 1500])

    def broadcast(self, text):
        for chat in self.settings.config.recipients:
            for start in range(0, len(text), 1500):
                self.outbox.enqueue(chat, text[start:start + 1500], key='broadcast:' + uuid4().hex)

    def allows_delivery(self, chat, key):
        config = self.settings.config
        if key.startswith(('wallet:', 'broadcast:')):
            return chat in config.recipients
        return chat in config.chat_ids
