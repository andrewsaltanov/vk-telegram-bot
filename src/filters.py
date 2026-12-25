"""Reusable aiogram filters."""
from aiogram.filters import BaseFilter
from aiogram.types import Message

from config import Config


class IsAdmin(BaseFilter):
    """Allows the update only for configured admins.

    A missing admin configuration or sender is denied, never unrestricted.
    """

    async def __call__(self, message: Message, config: Config) -> bool:
        return bool(message.from_user and message.from_user.id in config.ADMIN_IDS)
