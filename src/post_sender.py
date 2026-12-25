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


def _caption_parts(content: dict, is_suggested: bool):
    """Keep the source/contact footer and author text separate from layout."""
    post_link=content.get("post_link", "")
    author_link=content.get("author_link", "")
    brand=f'<a href="{html.escape(BRAND_LINK)}">{html.escape(BRAND_TEXT)}</a>'
    if is_suggested and author_link:
        footer=f'👤 <a href="{html.escape(author_link)}">Ссылка на автора поста в VK</a>\n\n{brand}'
    elif post_link:
        author_line=(f'👤 <a href="{html.escape(author_link)}">Автор поста в VK</a>\n'
                     if author_link.startswith("https://vk.com/id") else "")
        footer=f'{author_line}📌 <a href="{html.escape(post_link)}">Оригинал в VK</a>\n\n{brand}'
    else:
        footer=brand
    return adapt_vk_service_hashtags(content.get("text") or ""),_build_attachments(content),footer


def _split_caption(content,limit,is_suggested,note=COMMENTS_NOTE):
    text,attachments,footer=_caption_parts(content,is_suggested)
    full=_join(html.escape(text),attachments,footer)
    if _rendered_units(full)<=limit:
        return full,None
    tail=_join(note,attachments,footer)
    overhead=_rendered_units(tail)
    if overhead>limit:
        raise ValueError("Attachment metadata exceeds Telegram text limit")
    available=limit-overhead-_telegram_units(SEP+"…")
    cut=_cut_at_word_boundary(text,available) if available>0 else 0
    # Do NOT strip either side of the split: every character of the author's
    # adapted text belongs to precisely one part, including boundary whitespace.
    prefix=html.escape(text[:cut])+"…" if cut else ""
    return _join(prefix,tail),text[cut:] or None


def build_caption(content: dict, limit: int = MAX_CAPTION, is_suggested: bool = False) -> str:
    """Compatibility helper; complete moderation delivery uses _split_caption."""
    return _split_caption(content,limit,is_suggested)[0]


def build_channel_caption(content: dict, limit: int, is_suggested: bool) -> tuple[str, Optional[str]]:
    """Legacy split helper for existing moderation and lifecycle records."""
    return _split_caption(content,limit,is_suggested)


def _split_plain(text: str,limit: int) -> List[str]:
    chunks=[]
    while text:
        cut=_cut_at_word_boundary(text,limit) if _telegram_units(text)>limit else len(text)
        if cut<=0:
            raise ValueError("Invalid Telegram text budget")
        chunks.append(text[:cut]); text=text[cut:]
    return chunks


def build_continuation_messages(remainder_text: str, limit: int = MAX_TEXT) -> List[str]:
    """Lossless UTF-16-safe chunks for both lanes; author text never trimmed."""
    brand=f'<a href="{html.escape(BRAND_LINK)}">{html.escape(BRAND_TEXT)}</a>'
    messages=[html.escape(c) for c in _split_plain(remainder_text,limit)]
    if not messages:
        return [brand]
    if _rendered_units(messages[-1])+_rendered_units(SEP+brand)<=limit:
        messages[-1]=_join(messages[-1],brand)
    else:
        messages.append(brand)
    return messages


def build_legacy_continuation_messages(remainder_text: str, limit: int = MAX_TEXT) -> List[str]:
    """Keep chunk indexes stable for continuations persisted by old releases."""
    text=remainder_text.strip()
    brand=f'<a href="{html.escape(BRAND_LINK)}">{html.escape(BRAND_TEXT)}</a>'
    if not text:
        return [brand]
    chunks=[]
    while _telegram_units(text)>limit:
        hard_cut=_utf16_prefix_index(text,limit)
        cut=text.rfind(" ",0,hard_cut)
        if cut<hard_cut//2:
            cut=hard_cut
        chunks.append(text[:cut].strip()); text=text[cut:].strip()
    chunks.append(text)
    messages=[html.escape(c) for c in chunks]
    if _html_len(messages[-1])+_html_len(SEP+brand)<=limit:
        messages[-1]=_join(messages[-1],brand)
    else:
        messages.append(brand)
    return messages


async def send_vk_post_to_topic(bot: Bot,chat_id: int,thread_id: int,content: dict,
                                keyboard=None,is_suggested: bool=False,post_db_id: int=0) -> List[int]:
    """Complete source preview, with the original moderation controls."""
    destination=dict(chat_id=chat_id,message_thread_id=thread_id)
    photos=content.get("photos",[]) or []
    full,_=build_channel_caption(content,999999,is_suggested)
    short=_rendered_units(full)<=MAX_CAPTION
    body,remainder=_split_caption(content,MAX_TEXT,is_suggested,note="💬 Продолжение ниже")
    ids=[]; anchor=None; controls=None; photos_sent=False; photos_failed=False
    try:
        if photos:
            files=await _download_photos(photos[:10])
            photos_failed=len(files)<min(len(photos),10)
            if photos_failed and keyboard and post_db_id:
                keyboard=get_manual_post_keyboard(post_db_id)
            if files:
                try:
                    if len(files)==1:
                        msg=await _retry(lambda:bot.send_photo(**destination,photo=files[0],
                            caption=full if short else None,parse_mode="HTML" if short else None,
                            **({"reply_markup":keyboard} if short and keyboard else {})))
                        ids.append(msg.message_id); anchor=msg.message_id
                        if short and keyboard: controls=anchor
                    else:
                        media=[InputMediaPhoto(media=f,caption=full,parse_mode="HTML") if i==0 and short
                               else InputMediaPhoto(media=f) for i,f in enumerate(files)]
                        msgs=await _retry(lambda:bot.send_media_group(**destination,media=media))
                        ids.extend(m.message_id for m in msgs); anchor=msgs[0].message_id
                    photos_sent=True
                except SAFE_REJECTION as exc:
                    if ids or isinstance(exc,TelegramBadRequest) and "thread" in str(exc).lower():
                        raise
                    photos_failed=True
                    if keyboard and post_db_id:
                        keyboard=get_manual_post_keyboard(post_db_id)
                    logger.warning("Topic media rejected; retaining full text: %s",type(exc).__name__)
        if not photos_sent or not short:
            msg=await _retry(lambda:bot.send_message(**destination,text=body,parse_mode="HTML",
                disable_web_page_preview=True,reply_to_message_id=anchor,
                **({"reply_markup":keyboard} if keyboard else {})))
            ids.append(msg.message_id); controls=msg.message_id if keyboard else None
            reply_anchor=anchor or msg.message_id
            for chunk in _split_plain(remainder or "",MAX_TEXT):
                reply=await _retry(lambda:bot.send_message(**destination,text=html.escape(chunk),parse_mode="HTML",
                    disable_web_page_preview=True,reply_to_message_id=reply_anchor))
                ids.append(reply.message_id)
        elif keyboard and controls is None:
            msg=await _retry(lambda:bot.send_message(**destination,text="📋 Действия с постом:",
                reply_markup=keyboard,reply_to_message_id=anchor))
            ids.append(msg.message_id); controls=msg.message_id
        if photos_failed:
            warning=await _retry(lambda:bot.send_message(**destination,
                text="⚠️ Не удалось загрузить часть или все фото поста. Проверьте оригинал в VK; при необходимости разместите вручную.",
                reply_to_message_id=anchor or (ids[0] if ids else None)))
            ids.append(warning.message_id)
        if controls is not None:
            ids.remove(controls); ids.insert(0,controls)
        return ids
    except Exception as exc:
        logger.error("Error sending post to topic %s: %s",thread_id,type(exc).__name__)
        raise


# ── One shared renderer/sender for channel publication and moderator preview ──

def _telegram_units(text: str) -> int:
    """Conservative Telegram character budget (UTF-16 units, no split surrogate)."""
    return len(text.encode("utf-16-le")) // 2


def _rendered_units(html_text: str) -> int:
    return _telegram_units(html.unescape(re.sub(r"<[^>]+>", "", html_text)))


def build_channel_text_messages(content, is_suggested=False, limit=MAX_TEXT):
    """All author text stays in channel messages; do not strip split boundaries.

    Source/contact and attachment links follow the last portion exactly once.
    Build and validate every part before sending the album or first text.
    """
    text,attachments,footer=_caption_parts(content,is_suggested)
    tail=_join(attachments,footer)
    full=_join(html.escape(text),tail)
    if _rendered_units(full)<=limit:
        return [full]
    plain=_split_plain(text,limit)
    chunks=[html.escape(part) for part in plain]
    if _rendered_units(tail)<=limit:
        if chunks and _rendered_units(_join(chunks[-1],tail))<=limit:
            chunks[-1]=_join(chunks[-1],tail)
        elif plain and (budget:=limit-_rendered_units(tail)-_telegram_units(SEP))>0:
            # Keep some author text with the footer rather than generating a
            # separate footer-only post when the last text chunk is full.
            last=plain[-1]
            count=_utf16_prefix_index(last[::-1],min(budget,max(512,_telegram_units(last)//4)))
            cut=len(last)-count
            if 0<cut<len(last):
                # Prefer the nearest following word boundary, without making
                # the final part exceed its available UTF-16 budget.
                space=last.find(" ",cut,min(len(last),cut+40))
                if space>0 and space<len(last)-1:cut=space
                chunks[-1]=html.escape(last[:cut])
                chunks.append(_join(html.escape(last[cut:]),tail))
            else:chunks.append(tail)
        else:chunks.append(tail)
    else:
        # Rare attachment-heavy posts: keep each HTML link intact instead of
        # truncating it or silently discarding author text/metadata.
        for block in [*attachments.split("\n"),footer]:
            if not block:continue
            if _rendered_units(block)>limit:
                raise ValueError("An attachment label exceeds Telegram text limit")
            if chunks and _rendered_units(_join(chunks[-1],block))<=limit:
                chunks[-1]=_join(chunks[-1],block)
            else:chunks.append(block)
    if not chunks or any(not part or _rendered_units(part)>limit for part in chunks):
        raise ValueError("Invalid channel text layout")
    return chunks


async def _send_publication(
    bot: Bot,
    chat_id: int,
    content: dict,
    is_suggested: bool = False,
    *,
    message_thread_id: int | None = None,
    report_keyboard=None, subscriber_layout: dict | None = None, preview: bool = False,
    target_channel_id: int | None = None,
) -> tuple[List[int], Optional[str], bool]:
    """Shared delivery path. Only the destination differs between real and preview.

    Returns the existing (IDs, legacy continuation, photo failures) tuple.
    New publications always return continuation=None: every text part is
    delivered directly in the channel and tracked by its confirmed ID.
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
    bodies=build_channel_text_messages(content,is_suggested)
    fits_as_caption=len(bodies)==1 and _rendered_units(bodies[0])<=MAX_CAPTION
    caption=bodies[0] if fits_as_caption else None
    author_body=None
    if photos and len(bodies)>1:
        raw,attachments,footer=_caption_parts(content,is_suggested)
        escaped=html.escape(raw)
        metadata=_join(attachments,footer)
        # If the author's entire text fits and only the service links push
        # it over 4096, place those links in the photo caption instead.
        if raw and _rendered_units(escaped)<=MAX_TEXT and _rendered_units(metadata)<=MAX_CAPTION:
            caption=metadata
            author_body=escaped
    try:
        if photos:
            files = await _download_photos(photos[:10])
            if files:
                try:
                    if len(files)==1:
                        msg=await _retry(lambda: bot.send_photo(
                            **destination,photo=files[0],caption=caption,
                            parse_mode="HTML" if caption else None,
                            **({"reply_markup":report_keyboard} if fits_as_caption and report_keyboard else {}),
                        ))
                        message_ids.append(msg.message_id)
                        album_anchor_id=msg.message_id
                        if fits_as_caption and report_keyboard and subscriber_layout is not None and not preview:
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
            if photos_sent and author_body is not None:bodies=[author_body]
            # A single long but fitting body is an expandable reply to the
            # photo/album. Superlong bodies are consecutive, ordinary channel
            # replies, all anchored to the same album (or first text message).
            anchor=album_anchor_id
            for i,body in enumerate(bodies):
                rendered=f"<blockquote expandable>{body}</blockquote>" if photos_sent and len(bodies)==1 else body
                markup=report_keyboard if i==len(bodies)-1 else None
                msg=await _retry(lambda: bot.send_message(
                    **destination,text=rendered,parse_mode="HTML",disable_web_page_preview=True,
                    reply_to_message_id=anchor,**({"reply_markup":markup} if markup else {}),
                ))
                message_ids.append(msg.message_id)
                if anchor is None:anchor=msg.message_id
                if markup and subscriber_layout is not None and not preview:
                    subscriber_layout["report_anchor_id"]=msg.message_id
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
    return message_ids,None,photos_failed


async def send_post_to_channel(
    bot: Bot,channel_id: int,content: dict,is_suggested: bool=False,
    *, report_keyboard=None, subscriber_layout: dict | None=None,
) -> tuple[List[int],Optional[str],bool]:
    """Production channel sender; scheduler contract unchanged."""
    return await _send_publication(bot,channel_id,content,is_suggested,
        report_keyboard=report_keyboard,subscriber_layout=subscriber_layout,target_channel_id=channel_id)


async def send_channel_preview(
    bot: Bot,moderation_group_id: int,content: dict,is_suggested: bool=False,
    *,message_thread_id: int | None=None,report_keyboard=None,target_channel_id: int | None=None,
) -> tuple[List[int],Optional[str],bool]:
    """Render the identical channel payload in the configured moderation group.

    No scheduling, VK write, channel send, delivery tracking or publication
    history update is performed here. The caller must pass the configured group
    ID, never a publication channel ID.
    """
    return await _send_publication(
        bot,moderation_group_id,content,is_suggested,message_thread_id=message_thread_id,
        report_keyboard=report_keyboard,preview=True,target_channel_id=target_channel_id,
    )
