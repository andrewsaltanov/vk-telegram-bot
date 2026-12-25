"""Render only known VK service hashtags for Telegram without altering source text."""

import re

VK_SERVICE_TAGS = frozenset({
    "#сниму_гнездышко",
    "#сниму_гнездышко_комната",
    "#сниму_гнездышко_студия",
    "#сниму_гнездышко_1шка",
    "#сниму_гнездышко_2шка",
    "#сниму_гнездышко_3шка",
    "#сниму_гнездышко_4шка",
    "#сниму_гнездышко_дети",
    "#сниму_гнездышко_питомец",
    "#сдаю_гнездышко",
    "#сдаю_гнездышко_комната",
    "#сдаю_гнездышко_студия",
    "#сдаю_гнездышко_1шка",
    "#сдаю_гнездышко_2шка",
    "#сдаю_гнездышко_3шка",
    "#сдаю_гнездышко_питомец",
    "#сдаю_гнездышко_дети",
    "#подселение_гнездышко",
    "#компаньон_гнездышко",
    "#сосед_гнездышко",
    "#доверительноеуправление",
    "#проверено",
})

_TAG_ALTERNATIVES = "|".join(re.escape(tag) for tag in sorted(
    VK_SERVICE_TAGS, key=lambda x: (-len(x), x)
))
_SERVICE_SUFFIX = re.compile(
    r"(?P<url>\b(?:https?://|tg://|vk://|www\.)[^\s<>]+)"
    r"|(?<![\w#@/])(?P<tag>" + _TAG_ALTERNATIVES
    + r")@(?ai:yuytnoe_gnezdishko)(?![\w@]|\.[\w])",
    flags=re.IGNORECASE,
)


def adapt_vk_service_hashtags(text: str) -> str:
    """Return display text with only the allowed service-tag suffix removed.

    Unicode word boundaries guard against longer tags/usernames and embedded
    tokens. The full original tag spelling, all surrounding text, and every
    nonmatching mention remain unchanged. Safe to apply more than once.
    """
    return _SERVICE_SUFFIX.sub(lambda match: match.group("tag") or match.group(0), text)
