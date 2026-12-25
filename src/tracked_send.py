"""Track Telegram message IDs at each confirmed response.

A timeout, network failure or crash is not proof that Telegram rejected a
request. Never silently retry an ambiguous send, as Bot API has no idempotency
key for these operations.
"""
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter, TelegramUnauthorizedError

SAFE_REJECTION = (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter, TelegramUnauthorizedError)


class TrackedSender:
    def __init__(self, bot, persist):
        self.bot = bot
        self.persist = persist
        self.ids = []

    def __getattr__(self, name):
        method = getattr(self.bot, name)
        if name not in ("send_message", "send_photo", "send_media_group"):
            return method

        async def send(*args, **kwargs):
            result = await method(*args, **kwargs)
            messages = result if isinstance(result, list) else [result]
            self.ids.extend(message.message_id for message in messages)
            # If persistence fails after a successful send, propagate: caller
            # marks uncertain and refuses an automatic duplicate.
            await self.persist(list(self.ids))
            return result
        return send
