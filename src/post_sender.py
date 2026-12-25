"""
Formatting and sending VK posts to Telegram (aiogram 3.7).
"""
import asyncio
import html
import logging
import re
from typing import List, Optional

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from tracked_send import SAFE_REJECTION
from aiogram.types import BufferedInputFile, InputMediaPhoto

from keyboards import get_manual_post_keyboard
from vk_hashtags import adapt_vk_service_hashtags

logger = logging.getLogger(__name__)

MAX_CAPTION = 1024
MAX_TEXT = 4096

def _html_len(s: str) -> int:
    """Rendered character count Telegram uses for its limit (strips tags, decodes entities)."""
    return _telegram_units(html.unescape(re.sub(r'<[^>]+>', '', s)))


BRAND_LINK = "https://ugnest.com/links"
BRAND_TEXT = "Уютное гнездышко – поиск жилья, жильцов и соседей без посредников"
SEP = "\n\n"


# ── Retry on flood control / transient media-fetch failures ─────────────────

# Telegram fetches media URLs itself; a burst of several photo fetches in one
# sendMediaGroup call can trip VK CDN's own rate-limiting even though every
# URL is independently reachable — a short backoff before retrying the exact
# same request often succeeds once that burst has passed.
WEBPAGE_FETCH_RETRY_DELAYS = (5, 10, 20)


async def _retry(coro_fn, max_retries: int = 3):
    for attempt in range(max_retries + 1):
        try:
            return await coro_fn()
        except TelegramRetryAfter as e:
            if attempt == max_retries:
                raise
            wait = e.retry_after + 1
            logger.warning(f"Flood control: waiting {wait}s (attempt {attempt + 1}/{max_retries})")
            await asyncio.sleep(wait)
        except TelegramBadRequest as e:
            if "webpage_curl_failed" not in str(e).lower() or attempt >= len(WEBPAGE_FETCH_RETRY_DELAYS):
                raise
            wait = WEBPAGE_FETCH_RETRY_DELAYS[attempt]
            logger.warning(
                f"WEBPAGE_CURL_FAILED, retrying in {wait}s (attempt {attempt + 1}/{len(WEBPAGE_FETCH_RETRY_DELAYS)})"
            )
            await asyncio.sleep(wait)


# ── Photo download (upload bytes ourselves instead of letting Telegram fetch) ─

PHOTO_DOWNLOAD_TIMEOUT = 20
MAX_PHOTO_BYTES = 10 * 1024 * 1024


async def _download_photos(urls: List[str]) -> List[BufferedInputFile]:
    """
    Download each photo ourselves and hand Telegram the bytes, instead of
    passing the URL for Telegram's server to fetch. VK's CDN intermittently
    refuses Telegram's own fetcher for a given edge node (WEBPAGE_CURL_FAILED)
    even though the same URL is reliably reachable from here — downloading
    ourselves sidesteps that entirely. Photos that fail to download are
    skipped rather than failing the whole post.
    """
    async def fetch(session: aiohttp.ClientSession, index: int, url: str) -> Optional[BufferedInputFile]:
        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    logger.warning("Photo %s download rejected with HTTP %s",index,resp.status)
                    return None
                if resp.content_length and resp.content_length > MAX_PHOTO_BYTES:
                    logger.warning("Photo %s exceeds Telegram upload limit",index)
                    return None
                data = bytearray()
                async for chunk in resp.content.iter_chunked(64*1024):
                    data.extend(chunk)
                    if len(data)>MAX_PHOTO_BYTES:
                        logger.warning("Photo %s exceeds Telegram upload limit",index)
                        return None
                return BufferedInputFile(bytes(data), filename=f"photo{index}.jpg")
        except Exception as e:
            logger.warning("Could not download photo %s: %s",index,type(e).__name__)
            return None

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=PHOTO_DOWNLOAD_TIMEOUT)) as session:
        files = await asyncio.gather(*(fetch(session, i, url) for i, url in enumerate(urls)))
    return [f for f in files if f is not None]


# ── Caption builder ───────────────────────────────────────────────────────────

COMMENTS_NOTE = "💬 Продолжение описания — в комментариях"


def _build_attachments(content: dict) -> str:
    att = []
    for url in content.get("links", []):
        att.append(f"🔗 {html.escape(url)}")
    for doc in content.get("docs", []):
        att.append(f'📎 <a href="{html.escape(doc["url"])}">{html.escape(doc["title"])}</a>')
    for vid in content.get("videos", []):
        att.append(f'🎥 <a href="{html.escape(vid["url"])}">{html.escape(vid["title"])}</a>')
    return "\n".join(att)


def _join(*parts) -> str:
    return SEP.join(p for p in parts if p)


def _utf16_prefix_index(text: str, limit: int) -> int:
    """Largest Python slice index whose UTF-16 budget fits; never split emoji."""
    used = 0
    for index, character in enumerate(text):
        used += 2 if ord(character) > 0xFFFF else 1
        if used > limit:
            return index
    return len(text)


def _cut_at_word_boundary(text: str, limit: int) -> int:
    """Prefer a nearby word boundary, with a UTF-16-safe hard-cut fallback."""
    if limit <= 0:
        return 0
    index = _utf16_prefix_index(text,limit)
    space = text.rfind(" ",0,index)
    return space if space >= index - 40 and space > 0 else index


def build_caption(content: dict, limit: int = MAX_CAPTION, is_suggested: bool = False) -> str:
    """
    Build a Telegram HTML caption for a VK post.

    For suggested posts: footer shows a link to the author's VK page instead of 📌 Оригинал в VK.
    For regular (published) posts: footer shows 📌 Оригинал в VK, plus 👤 a link
    to the author when they're an identifiable person (not just the community
    itself) — so readers know who to contact.
    If text fits:   text + attachments + footer + brand
    If truncated:   text… + 🔍 Полный пост... + attachments + brand
                    (footer link omitted — 🔍 already links to the post)

    The 🔍 "see more" link for suggested posts points at the author's profile
    rather than post_link: post_link is the post's URL in VK's suggestion
    queue, which stops resolving as soon as the post leaves that queue
    (approved or withdrawn) — often within minutes.
    """
    post_link = content.get("post_link", "")
    author_link = content.get("author_link", "")
    # get_author_link() falls back to the community's own page when the post
    # has no identifiable individual author — only a "vk.com/id..." link is a
    # real person worth surfacing separately from the community/post link.
    author_is_person = author_link.startswith("https://vk.com/id")

    brand = f'<a href="{html.escape(BRAND_LINK)}">{html.escape(BRAND_TEXT)}</a>'

    # footer_full: for suggested posts — link to author's profile; otherwise — link to original post
    if is_suggested and author_link:
        footer_full = f'👤 <a href="{html.escape(author_link)}">Ссылка на автора поста в VK</a>\n\n{brand}'
    elif post_link:
        author_line = (
            f'👤 <a href="{html.escape(author_link)}">Автор поста в VK</a>\n'
            if author_is_person
            else ""
        )
        footer_full = f'{author_line}📌 <a href="{html.escape(post_link)}">Оригинал в VK</a>\n\n{brand}'
    else:
        footer_full = brand

    # footer_short omits the link when 🔍 already links there (used when text is truncated)
    footer_short = brand

    att_str = _build_attachments(content)

    plain_text = adapt_vk_service_hashtags(content.get("text") or "").strip()
    raw_text = html.escape(plain_text)
    see_more_link = author_link if (is_suggested and author_link) else post_link
    see_more = (
        f'🔍 <a href="{html.escape(see_more_link)}">Полный пост смотрите на стене в VK</a>'
        if see_more_link
        else "🔍 Полный пост смотрите на стене в VK"
    )

    # Try full text first (no truncation).
    # Use rendered length (Telegram counts after HTML parsing, not raw bytes).
    full = _join(raw_text, att_str, footer_full)
    if _html_len(full) <= limit:
        return full

    # Text is truncated — use footer_short (no 📌, since 🔍 already has the link)
    overhead = _html_len(_join(see_more, att_str, footer_short))
    available = limit - overhead - len(SEP) if raw_text else 0

    if overhead > limit:
        raise ValueError("Attachment metadata exceeds Telegram text limit")
    if available > 30:
        # Truncate unescaped text so slicing doesn't break HTML entities
        cut = _cut_at_word_boundary(plain_text, available - 1)
        truncated = html.escape(plain_text[:cut].rstrip()) + "…"
        return _join(truncated, see_more, att_str, footer_short)

    # No room for text at all — just show see_more
    return _join(see_more, att_str, footer_short)


def build_channel_caption(
    content: dict, limit: int, is_suggested: bool
) -> tuple[str, Optional[str]]:
    """
    Caption for the public channel post. For suggested posts whose text
    doesn't fit `limit`, drops the VK "see more" link — post_link (the
    suggestion-queue URL) is dead by the time this is published — but keeps
    the author-contact footer (people need a way to reach the author about
    the listing), and returns the untruncated remainder so the caller can
    post it as a channel comment instead. Everything else behaves exactly
    like build_caption().
    """
    if not is_suggested:
        return build_caption(content, limit=limit, is_suggested=is_suggested), None

    brand = f'<a href="{html.escape(BRAND_LINK)}">{html.escape(BRAND_TEXT)}</a>'
    author_link = content.get("author_link", "")
    footer_full = (
        f'👤 <a href="{html.escape(author_link)}">Ссылка на автора поста в VK</a>\n\n{brand}'
        if author_link
        else brand
    )
    att_str = _build_attachments(content)

    plain_text = adapt_vk_service_hashtags(content.get("text") or "").strip()
    raw_text = html.escape(plain_text)

    full = _join(raw_text, att_str, footer_full)
    if _html_len(full) <= limit:
        return full, None

    overhead = _html_len(_join(COMMENTS_NOTE, att_str, footer_full))
    available = limit - overhead - len(SEP) if raw_text else 0

    if overhead > limit:
        raise ValueError("Attachment metadata exceeds Telegram text limit")
    if available > 30:
        cut = _cut_at_word_boundary(plain_text, available - 1)
        truncated = html.escape(plain_text[:cut].rstrip()) + "…"
        caption = _join(truncated, COMMENTS_NOTE, att_str, footer_full)
        remainder = plain_text[cut:].strip()
    else:
        caption = _join(COMMENTS_NOTE, att_str, footer_full)
        remainder = plain_text

    return caption, (remainder or None)


def build_continuation_messages(remainder_text: str, limit: int = MAX_TEXT) -> List[str]:
    """
    Split the untruncated remainder of a post into <=`limit`-char HTML
    messages for posting as channel comments. The brand link is appended to
    the last chunk (its own message if it doesn't fit alongside the text).
    """
    text = remainder_text.strip()
    brand = f'<a href="{html.escape(BRAND_LINK)}">{html.escape(BRAND_TEXT)}</a>'
    if not text:
        return [brand]

    raw_chunks: List[str] = []
    while _telegram_units(text) > limit:
        hard_cut = _utf16_prefix_index(text, limit)
        cut = text.rfind(" ", 0, hard_cut)
        if cut < hard_cut // 2:
            cut = hard_cut
        raw_chunks.append(text[:cut].strip())
        text = text[cut:].strip()
    raw_chunks.append(text)

    messages = [html.escape(c) for c in raw_chunks]
    if _html_len(messages[-1]) + _html_len(SEP + brand) <= limit:
        messages[-1] = _join(messages[-1], brand)
    else:
        messages.append(brand)
    return messages


# ── Send to group topic (preview + schedule buttons) ─────────────────────────

async def send_vk_post_to_topic(
    bot: Bot,
    chat_id: int,
    thread_id: int,
    content: dict,
    keyboard=None,
    is_suggested: bool = False,
    post_db_id: int = 0,
) -> List[int]:
    photos = content.get("photos", [])
    message_ids: List[int] = []

    # Detect if the full text doesn't fit in the photo caption limit (1024 chars).
    # If so, we send media as a separate album and the full text as a text message.
    is_oversized = False
    if photos:
        full_caption = build_caption(content, limit=999_999, is_suggested=is_suggested)
        is_oversized = _html_len(full_caption) > MAX_CAPTION

    try:
        if is_oversized:
            # ── Oversized post: album + full text + manual-posting warning ──

            # 1. Collect all media: photos + video thumbnails
            media_urls = list(photos[:10])
            for vid in content.get("videos", []):
                if vid.get("thumb") and len(media_urls) < 10:
                    media_urls.append(vid["thumb"])

            album_anchor_id: int | None = None
            if media_urls:
                files = await _download_photos(media_urls)
                if files:
                    try:
                        if len(files) == 1:
                            msg = await _retry(lambda: bot.send_photo(
                                chat_id=chat_id, photo=files[0], message_thread_id=thread_id,
                            ))
                            message_ids.append(msg.message_id)
                            album_anchor_id = msg.message_id
                        else:
                            media = [InputMediaPhoto(media=f) for f in files]
                            msgs = await _retry(lambda: bot.send_media_group(
                                chat_id=chat_id,
                                media=media,
                                message_thread_id=thread_id,
                            ))
                            message_ids.extend(m.message_id for m in msgs)
                            album_anchor_id = msgs[0].message_id
                    except SAFE_REJECTION as album_err:
                        if isinstance(album_err, TelegramBadRequest) and 'thread' in str(album_err).lower():
                            raise
                        # Don't lose the post over a failed album — still send the text below.
                        logger.warning(f"Could not send album for topic {thread_id}, skipping photos: {album_err}")
                else:
                    logger.warning(f"Could not download any photos for topic {thread_id}, skipping photos")

            # 2. Full text as separate message (up to 4096 chars, not truncated in caption)
            text_caption = build_caption(content, limit=MAX_TEXT, is_suggested=is_suggested)
            text_kwargs = dict(
                chat_id=chat_id,
                text=text_caption,
                parse_mode="HTML",
                message_thread_id=thread_id,
                disable_web_page_preview=True,
            )
            if album_anchor_id:
                text_kwargs["reply_to_message_id"] = album_anchor_id
            text_msg = await _retry(lambda: bot.send_message(**text_kwargs))
            message_ids.append(text_msg.message_id)

            # 3. Keyboard with manual-posting warning
            # For oversized posts use a dedicated keyboard that includes "Размещён вручную" button
            oversized_keyboard = get_manual_post_keyboard(post_db_id) if post_db_id else keyboard
            if oversized_keyboard:
                btn_msg = await _retry(lambda: bot.send_message(
                    chat_id=chat_id,
                    text=(
                        "⚠️ <b>Текст длиннее лимита подписи Telegram.</b>\n"
                        "При планировании через кнопки он будет автоматически "
                        "сокращён (со ссылкой на продолжение), либо разместите "
                        "вручную.\n\n"
                        "📋 Действия с постом:"
                    ),
                    parse_mode="HTML",
                    message_thread_id=thread_id,
                    reply_markup=oversized_keyboard,
                    reply_to_message_id=text_msg.message_id,
                ))
                message_ids.insert(0, btn_msg.message_id)

        elif photos:
            # ── Normal photo post ──
            caption = build_caption(content, limit=MAX_CAPTION, is_suggested=is_suggested)
            photos_sent = False
            files = await _download_photos(photos[:10])
            if files:
                try:
                    if len(files) == 1:
                        msg = await _retry(lambda: bot.send_photo(
                            chat_id=chat_id,
                            photo=files[0],
                            caption=caption,
                            parse_mode="HTML",
                            message_thread_id=thread_id,
                            reply_markup=keyboard,
                        ))
                        message_ids.append(msg.message_id)
                    else:
                        # Modern aiogram Telegram models are immutable; build
                        # the first photo with its caption in the constructor.
                        media = [InputMediaPhoto(media=f, caption=caption, parse_mode="HTML") if i==0
                                 else InputMediaPhoto(media=f) for i,f in enumerate(files)]
                        msgs = await _retry(lambda: bot.send_media_group(
                            chat_id=chat_id,
                            media=media,
                            message_thread_id=thread_id,
                        ))
                        message_ids.extend(m.message_id for m in msgs)
                        if keyboard:
                            btn_msg = await _retry(lambda: bot.send_message(
                                chat_id=chat_id,
                                text="📋 Действия с постом:",
                                message_thread_id=thread_id,
                                reply_markup=keyboard,
                                reply_to_message_id=msgs[0].message_id,
                            ))
                            message_ids.insert(0, btn_msg.message_id)
                    photos_sent = True
                except SAFE_REJECTION as photo_err:
                    if isinstance(photo_err, TelegramBadRequest) and 'thread' in str(photo_err).lower():
                        raise
                    if message_ids:
                        raise  # album already sent; do not fall back and duplicate it
                    # Fall back to text-only so the post (and a link back to VK for the
                    # photos) isn't lost entirely.
                    logger.warning(
                        f"Could not send photo(s) for topic {thread_id}, falling back to text-only: {photo_err}"
                    )
                    message_ids.clear()
            else:
                logger.warning(f"Could not download any photos for topic {thread_id}, falling back to text-only")

            if not photos_sent:
                text_caption = build_caption(content, limit=MAX_TEXT, is_suggested=is_suggested)
                text_msg = await _retry(lambda: bot.send_message(
                    chat_id=chat_id,
                    text=text_caption,
                    parse_mode="HTML",
                    message_thread_id=thread_id,
                    disable_web_page_preview=True,
                ))
                message_ids.append(text_msg.message_id)

                manual_keyboard = get_manual_post_keyboard(post_db_id) if post_db_id else keyboard
                if manual_keyboard:
                    btn_msg = await _retry(lambda: bot.send_message(
                        chat_id=chat_id,
                        text=(
                            "⚠️ <b>Не удалось загрузить фото поста.</b>\n"
                            "Проверьте оригинал в VK и разместите вручную при необходимости.\n\n"
                            "📋 Действия с постом:"
                        ),
                        parse_mode="HTML",
                        message_thread_id=thread_id,
                        reply_markup=manual_keyboard,
                        reply_to_message_id=text_msg.message_id,
                    ))
                    message_ids.insert(0, btn_msg.message_id)
        else:
            # ── Text-only post ──
            caption = build_caption(content, limit=MAX_TEXT, is_suggested=is_suggested)
            msg = await _retry(lambda: bot.send_message(
                chat_id=chat_id,
                text=caption,
                parse_mode="HTML",
                message_thread_id=thread_id,
                reply_markup=keyboard,
                disable_web_page_preview=True,
            ))
            message_ids.append(msg.message_id)
    except Exception as e:
        logger.error("Error sending post to topic %s: %s", thread_id, type(e).__name__)
        raise

    return message_ids


# ── One shared renderer/sender for channel publication and moderator preview ──

def _telegram_units(text: str) -> int:
    """Conservative Telegram character budget (UTF-16 units, no split surrogate)."""
    return len(text.encode("utf-16-le")) // 2


def _rendered_units(html_text: str) -> int:
    return _telegram_units(html.unescape(re.sub(r"<[^>]+>", "", html_text)))


async def _send_publication(
    bot: Bot,
    chat_id: int,
    content: dict,
    is_suggested: bool = False,
    *,
    message_thread_id: int | None = None,
    report_keyboard=None, subscriber_layout: dict | None = None, preview: bool = False,
) -> tuple[List[int], Optional[str], bool]:
    """Shared delivery path. Only the destination differs between real and preview.

    Returns the existing (IDs, legacy continuation, photo failures) tuple.
    Suggested-post overflow returns an untruncated remainder for the existing
    linked-discussion worker. Published-wall overflow keeps the original VK link.
    """
    destination = {"chat_id":chat_id}
    if message_thread_id not in (None,1):
        destination["message_thread_id"] = message_thread_id
    photos = content.get("photos",[]) or []
    message_ids: List[int] = []
    photos_failed = False
    photos_sent = False
    album_anchor_id: Optional[int] = None
    album_multiple = False

    # Render before sending any media; a formatting error cannot leave a
    # partially sent album. The same layout is used by both destinations.
    full_html, _ = build_channel_caption(content,999_999,is_suggested)
    body, body_remainder = build_channel_caption(content,MAX_TEXT,is_suggested)
    fits_as_caption = _rendered_units(full_html) <= MAX_CAPTION
    caption = full_html if fits_as_caption else None
    continuation = None
    try:
        if photos:
            files = await _download_photos(photos[:10])
            if files:
                try:
                    if len(files)==1:
                        msg=await _retry(lambda: bot.send_photo(
                            **destination,photo=files[0],caption=caption,
                            parse_mode="HTML" if caption else None,
                            **({"reply_markup":report_keyboard} if caption and report_keyboard else {}),
                        ))
                        message_ids.append(msg.message_id)
                        album_anchor_id=msg.message_id
                        if caption and report_keyboard and subscriber_layout is not None and not preview:
                            subscriber_layout["report_anchor_id"]=msg.message_id
                    else:
                        media=[InputMediaPhoto(media=f,caption=caption,parse_mode="HTML") if i==0 and caption
                               else InputMediaPhoto(media=f) for i,f in enumerate(files)]
                        msgs=await _retry(lambda: bot.send_media_group(**destination,media=media))
                        message_ids.extend(m.message_id for m in msgs)
                        album_anchor_id=msgs[0].message_id
                        album_multiple=True
                    photos_sent=True
                    photos_failed=len(files)<min(len(photos),10)
                except SAFE_REJECTION as exc:
                    if message_ids:
                        raise
                    # Definitive rejection before any successful receipt:
                    # retain full text rather than silently dropping the ad.
                    logger.warning("Photo publication rejected; falling back to text: %s",type(exc).__name__)
                    photos_failed=True
            else:
                photos_failed=True
        if not photos_sent or not fits_as_caption:
            # Exactly the historical policy: bare album + a single expandable
            # body. Suggestions use linked comments for any remaining text;
            # published VK posts retain the link to their full wall original.
            rendered=f"<blockquote expandable>{body}</blockquote>" if photos_sent else body
            msg=await _retry(lambda: bot.send_message(
                **destination,text=rendered,parse_mode="HTML",
                disable_web_page_preview=True,reply_to_message_id=album_anchor_id,
                **({"reply_markup":report_keyboard} if report_keyboard else {}),
            ))
            message_ids.append(msg.message_id)
            if report_keyboard and subscriber_layout is not None and not preview:
                subscriber_layout["report_anchor_id"]=msg.message_id
            continuation=body_remainder
        elif album_multiple and report_keyboard:
            if preview:
                msg=await bot.send_message(**destination,text="Обратная связь по объявлению",
                    reply_to_message_id=album_anchor_id,disable_notification=True,reply_markup=report_keyboard)
                message_ids.append(msg.message_id)
            elif subscriber_layout is not None:
                subscriber_layout["companion_needed"]=True
    except Exception as exc:
        # Do not log full request objects, tokens, or author content.
        logger.error("Publication payload failed in destination %s: %s",chat_id,type(exc).__name__)
        raise
    return message_ids,continuation,photos_failed


async def send_post_to_channel(
    bot: Bot,channel_id: int,content: dict,is_suggested: bool=False,
    *, report_keyboard=None, subscriber_layout: dict | None=None,
) -> tuple[List[int],Optional[str],bool]:
    """Production channel sender; scheduler contract unchanged."""
    return await _send_publication(bot,channel_id,content,is_suggested,
        report_keyboard=report_keyboard,subscriber_layout=subscriber_layout)


async def send_channel_preview(
    bot: Bot,moderation_group_id: int,content: dict,is_suggested: bool=False,
    *,message_thread_id: int | None=None,report_keyboard=None,
) -> tuple[List[int],Optional[str],bool]:
    """Render the identical channel payload in the configured moderation group.

    No scheduling, VK write, channel send, delivery tracking or publication
    history update is performed here. The caller must pass the configured group
    ID, never a publication channel ID.
    """
    return await _send_publication(
        bot,moderation_group_id,content,is_suggested,message_thread_id=message_thread_id,
        report_keyboard=report_keyboard,preview=True,
    )
