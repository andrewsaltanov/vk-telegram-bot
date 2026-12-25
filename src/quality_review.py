"""Moderator-only, local heuristic analysis of rental advertisements.

Read original saved VK content; never mutate it, publish, auto-reject, or call
external services. All similarities, price comparisons and advertising signs
are review hints, not decisions.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
import json
import logging
from pathlib import Path
import re
import time
import unicodedata
from urllib.parse import urlsplit

import aiosqlite

logger = logging.getLogger(__name__)
LOOKBACK_DAYS = 90
MAX_CANDIDATES = 400
MAX_MATCHES = 4
MAX_TEXT = 6000

# Cross-community comparison is allowed only with matching explicit locality
# AND explicit niche, or compatible manually supplied metadata. Same Telegram
# channel or generic brand name alone is not proof of compatibility.
CITY_PATTERNS = {
    "spb": r"санкт[ -]?петербург\w*|с[ -]?петербург\w*|петербург\w*|спб|питер\w*|saint[ -]?petersburg|st[ .-]?petersburg",
    "moscow": r"москв(?:а|е|ы|у|ой|ою)|мск|moscow",
    "kazan": r"казан(?:ь|и|ью)|kazan",
    "ekaterinburg": r"екатеринбург\w*|екб|yekaterinburg|ekaterinburg",
    "novosibirsk": r"новосибирск\w*|новосиб\w*|novosibirsk",
    "nizhny_novgorod": r"нижн(?:ий|его|ем) новгород\w*|нижегородск\w*|nizhny novgorod",
    "krasnodar": r"краснодар\w*|krasnodar",
    "sochi": r"сочи|sochi",
    "rostov": r"ростов[ -]на[ -]дону|rostov[ -]on[ -]don",
    "samara": r"самар(?:а|е|ы|у|ой)|samara",
    "ufa": r"уф(?:а|е|ы|у|ой)|ufa",
    "perm": r"перм(?:ь|и|ью)|perm",
    "chelyabinsk": r"челябинск\w*|chelyabinsk",
    "omsk": r"омск\w*|omsk",
    "voronezh": r"воронеж\w*|voronezh",
    "kaliningrad": r"калининград\w*|kaliningrad",
    "minsk": r"минск\w*|minsk",
}


def _normalized(text) -> str:
    return unicodedata.normalize("NFKC", text if isinstance(text,str) else "").casefold().replace("ё","е")


def _cities(text) -> set[str]:
    value = _normalized(text)
    return {city for city,pattern in CITY_PATTERNS.items()
            if re.search(r"(?<!\w)(?:" + pattern + r")(?!\w)",value)}


def _niche(text) -> str | None:
    value = _normalized(text)
    sale = bool(re.search(r"\b(?:продаж\w*|продам|купл\w*|покупк\w*|купить|sale)\b",value))
    rent = bool(re.search(r"\b(?:аренд\w*|сдам|снять|съем\w*|сдач\w*|rent(?:al)?)\b",value))
    rooms = bool(re.search(r"\b(?:подселен\w*|сосед\w*|roommate\w*|комнат\w*)\b",value))
    commercial = bool(re.search(r"\b(?:коммерческ\w*|офис\w*|склад\w*|помещен\w*)\b",value))
    if sale and rent:
        return None
    if commercial:
        return "commercial_sale" if sale else "commercial_rent" if rent else None
    if rooms and not sale:
        return "room_rent" if rent else "roommate"
    return "residential_sale" if sale else "residential_rent" if rent else None


def compatible_communities(config, community_id: int) -> set[int]:
    """Conservative explicit name/metadata compatibility; no channel inference."""
    entries = {getattr(c,"group_id",None): c for c in getattr(config,"COMMUNITIES",[])}
    current = entries.get(community_id)
    result = {community_id}
    if current is None:
        return result

    def metadata(entry):
        name = getattr(entry,"name","")
        city_value = getattr(entry,"quality_city",None)
        niche_value = getattr(entry,"quality_niche",None)
        city = {_normalized(city_value).strip()} if city_value else _cities(name)
        niche = _normalized(niche_value).strip() if niche_value else _niche(name)
        explicit_group = _normalized(getattr(entry,"quality_group","")).strip()
        return city,niche,explicit_group
    city,niche,group = metadata(current)
    for cid, other in entries.items():
        if type(cid) is not int or cid == community_id:
            continue
        other_city,other_niche,other_group = metadata(other)
        if city and other_city and city != other_city:
            continue
        if niche and other_niche and niche != other_niche:
            continue
        if group and group == other_group:
            result.add(cid)
        elif len(city)==1 and city==other_city and niche and niche==other_niche:
            result.add(cid)
    return result


# Only an amount with an explicit currency and an explicit rental/monthly
# label is considered. Never infer from phone numbers, area or a naked "40k".
_AMOUNT = r"(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d{1,8})(?:[,.]\d{1,2})?"
_SCALE = r"(?:тыс(?:\.|яч(?:а|и)?)?|[кk])"
_CURRENCY = r"(?:₽|руб(?:\.|лей|ля)?|р\.|rub|eur|usd|€|\$)"
_MONEY = re.compile(
    r"(?<![\w\d.,])(?:(?P<pre>[₽€$])\s*(?P<num1>" + _AMOUNT + r")(?:\s*(?P<scale1>" + _SCALE + r"))?"
    r"|(?P<num2>" + _AMOUNT + r")(?:\s*(?P<scale2>" + _SCALE + r"))?\s*(?P<post>" + _CURRENCY + r"))(?!\w)",
    re.IGNORECASE,
)
_MONTH_AFTER = re.compile(r"^\s*(?:[/\\]\s*(?:мес(?:яц)?\.?|month)(?!\w)|(?:в|за)\s+месяц(?!\w)|ежемесячно\b|per\s+month\b|monthly\b)",re.I)
_MONTH_BEFORE = re.compile(r"(?:ежемесячно|в месяц|per month|monthly)\s*[:=—–-]?\s*$",re.I)
_RENT_LABEL = re.compile(
    r"(?:арендная\s+плата|плата\s+за\s+месяц|ежемесячная\s+плата|"
    r"(?:цена|стоимость)\s+аренды|аренда|аренду\s+за|rent(?:al\s+price)?)"
    r"\s*(?:[:=—–-]|составляет|—)*\s*$",re.I)
_NON_RENT_LABEL = re.compile(
    r"(?:залог\w*|депозит\w*|комисси\w*(?:\s+(?:агент\w*|ри[еэ]лтор\w*))?|агентск\w*|коммунальн\w*(?:\s+(?:платеж\w*|услуг\w*))?|"
    r"к\.?\s*у\.?|счетчик\w*|интернет\w*|предоплат\w*|аванс\w*|"
    r"страхов\w*|услуг\w*|сервис\w*|абонентск\w*\s+плат\w*|подписк\w*|тариф\w*|доступ\w*|deposit|commission|utilities|fee)"
    r"(?:\s+(?:в\s+месяц|за\s+месяц|в\s+размере|от|до|составляет|включая|около))*\s*[:=—–-]?\s*$",re.I)
_RANGE_BEFORE = re.compile(r"(?:(?:\bот|\bдо|\bоколо|\bприблизительно|\bпримерно|\bпорядка|\bfrom|\bup\s+to|~)|\d\s*[-–—/])\s*$",re.I)
_RANGE_AFTER = re.compile(r"^\s*(?:[-–—/]\s*\d|(?:или|or)\s+\d)",re.I)
_DAILY_AFTER = re.compile(r"^\s*(?:/\s*(?:сут|день|day)\b|(?:в|за)\s+(?:сутки|день|неделю)\b|per\s+day\b|посуточно\b)",re.I)


def _currency(value):
    value = value.casefold()
    if value in ("€","eur"):
        return "EUR"
    if value in ("$","usd"):
        return "USD"
    return "RUB"


def _price_display(amount: Decimal, currency: str, unit: str) -> str:
    symbol = {"RUB":"₽","EUR":"€","USD":"$"}[currency]
    formatted = f"{amount:,.2f}".replace(",", " ").replace(".", ",")
    formatted = formatted.removesuffix(",00")
    return f"{formatted} {symbol}/мес" if unit=="month" else f"{formatted} {symbol} (аренда; период не указан)"


def _explicit_price(text):
    """Return one unique explicit rental amount and original spans; ambiguous -> None."""
    if not isinstance(text,str):
        return None
    # Normalize exactly the spaces accepted by the regex without changing
    # offsets. Case-insensitive regex handles case and the Cyrillic scale.
    text = text[:MAX_TEXT]
    items = []
    for m in _MONEY.finditer(text):
        begin,end = m.span()
        prefix = text[max(0,begin-100):begin].casefold().replace("ё","е")
        # A nearby separate clause is not the price label.
        prefix = re.split(r"[\n;,+]",prefix)[-1]
        suffix = text[end:min(len(text),end+45)]
        if (_NON_RENT_LABEL.search(prefix) or _RANGE_BEFORE.search(prefix)
                or _RANGE_AFTER.search(suffix) or _DAILY_AFTER.search(suffix)):
            continue
        monthly = bool(_MONTH_AFTER.match(suffix) or _MONTH_BEFORE.search(prefix) or
                       re.search(r"(?:ежемесячная\s+плата|плата\s+за\s+месяц)\s*[:=—–-]?\s*$",prefix))
        if not (monthly or _RENT_LABEL.search(prefix)):
            continue
        # Bare rent labels never imply a period. If the ad explicitly offers
        # a daily/weekly rate, only a separately labelled monthly amount is
        # safe to interpret.
        if not monthly and re.search(r"\b(?:посуточн\w*|суточн\w*|daily|еженедельн\w*)\b",_normalized(text)):
            continue
        unit = "month" if monthly else "rent"
        number = m.group("num1") or m.group("num2")
        scale = m.group("scale1") or m.group("scale2")
        curr = _currency(m.group("pre") or m.group("post"))
        try:
            amount = Decimal(re.sub(r"[ \u00a0\u202f]","",number).replace(",","."))
        except InvalidOperation:
            continue
        if scale:
            amount *= 1000
        # Prevent phone-like and obviously implausible amounts.
        if not Decimal(0) < amount <= Decimal(100_000_000):
            continue
        items.append((amount,curr,unit,(begin,end)))

    unique = {(amount,curr,unit) for amount,curr,unit,_ in items}
    if len(unique) != 1:
        return None
    amount,curr,unit = next(iter(unique))
    return {"amount":int(amount) if amount==amount.to_integral_value() else str(amount.normalize()),
            "currency":curr,"unit":unit,"display":_price_display(amount,curr,unit),
            "spans":[span for a,c,u,span in items if (a,c,u)==(amount,curr,unit)]}


def extract_explicit_rent(text):
    result = _explicit_price(text)
    return {k:v for k,v in result.items() if k != "spans"} if result else None


_PHONE = re.compile(r"(?<!\d)(?:(?:\+7|8)\s*[- (]*\d{3}[- )]*\s*\d{3}[- ]*\d{2}[- ]*\d{2})(?!\d)")
_URL = re.compile(r"https?://[^\s<>]+|(?:\b(?:t\.me|wa\.me|vk\.com|vk\.ru)/[^\s<>]+)",re.I)
_HANDLE = re.compile(r"(?<![\w@])@[a-zA-Z][a-zA-Z0-9_]{3,30}(?!\w)")
_ADDRESS = re.compile(
    r"\b(?:ул(?:ица|\.)?|проспект|пр-т|переулок|пер\.|шоссе|наб(?:ережная|\.)?)\s+"
    r"([a-zа-я0-9-]+(?:\s+[a-zа-я-]+){0,2})\s*(?:,\s*|\s+)?(?:дом\s*|д\.\s*)?(\d+[a-zа-я]?(?:[/-]\d+)?)\b",re.I)
_ROOMS = re.compile(r"\b([1-9])\s*[- ]?\s*(?:комнатн\w*|к\.?кв\b|room\w*)|\bстуди[яию]\b",re.I)


def _address(text):
    result=set()
    for m in _ADDRESS.finditer(_normalized(text)):
        words=m.group(1).split()
        if words and words[-1] in ("дом","д"):
            words.pop()
        if words:
            result.add(f"{' '.join(words)} {m.group(2)}")
    return result


def _rooms(text):
    return {m.group(1) or "studio" for m in _ROOMS.finditer(_normalized(text))}


def _canonical_text(text: str, spans=()) -> tuple[str,list[str]]:
    text = text[:MAX_TEXT]
    for begin,end in sorted(spans,reverse=True):
        text = text[:begin] + " rentalpriceplaceholder " + text[end:]
    text = _normalized(text)
    text = _URL.sub(" ",text)
    text = _PHONE.sub(" ",text)
    text = _HANDLE.sub(" ",text)
    tokens = re.findall(r"[\w]+",text)[:400]
    return " ".join(tokens),tokens


def _content(post):
    try:
        value = json.loads(post.get("content_json") or "{}")
        return value if isinstance(value,dict) else {}
    except (ValueError,TypeError):
        return {}


def _photo_keys(content):
    result = set()
    values = content.get("photos") or []
    if not isinstance(values,list):
        return result
    for url in values[:30]:
        if not isinstance(url,str):
            continue
        try:
            part = urlsplit(url)
            host = part.hostname
        except ValueError:
            continue
        if part.scheme not in ("https","http") or not host or not part.path or part.path=="/":
            continue
        # Exact identity of stored media URL, ignoring expiring query params.
        # For VK CDN hosts with a sufficiently unique media path, tolerate
        # edge-server host changes. This is not a perceptual image match.
        if (host == "userapi.com" or host.endswith(".userapi.com") or host.endswith(".vkuser.net")) and re.search(r"[a-zA-Z0-9_-]{16,}",part.path):
            host = "vk-cdn"
        result.add((host,part.path))
    return result


def _jaccard(a,b):
    return len(a&b)/len(a|b) if a and b else 0.0


def _profile(post):
    content=_content(post)
    raw=content.get("text")
    raw=raw[:MAX_TEXT] if isinstance(raw,str) else ""
    price=_explicit_price(raw)
    canon,tokens=_canonical_text(raw)
    neutral,neutral_tokens=_canonical_text(raw,price["spans"] if price else ())
    return {
        "post":post,"content":content,"raw":raw,"canon":canon,"tokens":tokens,
        "neutral":neutral,"neutral_tokens":neutral_tokens,"price":price,
        "photos":_photo_keys(content),"cities":_cities(raw),"address":_address(raw),"rooms":_rooms(raw),
    }


def _similarity(left,right):
    a,b=left["tokens"],right["tokens"]
    overlap=_jaccard(set(a),set(b))
    if not a or not b:
        return 0.0, overlap
    if left["canon"]==right["canon"]:
        return 1.0, overlap
    if overlap < .35:
        return 0.0,overlap
    ordered=SequenceMatcher(None,a,b,autojunk=True).ratio()
    return max(ordered, min(.94,overlap)),overlap


def _meaningful(profile):
    tokens=profile["tokens"]
    return len(profile["canon"])>=45 and len(tokens)>=8 and len(set(tokens))>=6


def _public_price(price):
    return {k:v for k,v in price.items() if k!="spans"} if price else None


def _publication(post):
    try:
        count=max(0,int(post.get("sent_count") or 0))
    except (TypeError,ValueError):
        count=0
    def n(key):
        try:
            return max(0,int(post.get(key) or 0))
        except (ValueError,TypeError):
            return 0
    return {"sent_count":count,"last_sent_at":post.get("last_sent_at"),
            "manual_marked":bool(post.get("moderation_status")=="sent" and not count),
            "pending_count":n("pending_count"),"next_pending_at":post.get("next_pending_at"),
            "uncertain_count":n("uncertain_count"),"in_progress_count":n("in_progress_count")}


def _match(left,right):
    a,b=left["post"],right["post"]
    same_source=(a.get("community_id")==b.get("community_id") and
                 a.get("vk_post_id") is not None and a.get("vk_post_id")==b.get("vk_post_id"))
    # The same exact source ID moving between VK suggested/wall lanes is a
    # normal transition, not an independent duplicate listing.
    if same_source:
        return None
    if len(left["cities"])==len(right["cities"])==1 and left["cities"]!=right["cities"]:
        return None
    common=len(left["photos"]&right["photos"])
    photo_overlap=_jaccard(left["photos"],right["photos"])
    text_score,overlap=_similarity(left,right)
    meaningful=_meaningful(left) and _meaningful(right)
    different_address=bool(left["address"] and right["address"] and left["address"].isdisjoint(right["address"]))
    different_rooms=bool(left["rooms"] and right["rooms"] and left["rooms"].isdisjoint(right["rooms"]))
    contradiction=different_address or different_rooms
    neutral_equal=bool(left["neutral"] and left["neutral"]==right["neutral"])
    exact_raw=bool(left["raw"] and left["raw"]==right["raw"])
    reasons=[]
    strength=0.0

    if meaningful and not contradiction and neutral_equal and left["price"] and right["price"]:
        reasons.append("Совпадает текст без однозначно указанной цены аренды")
        strength=.98
    elif meaningful and not contradiction and exact_raw:
        reasons.append("Точное совпадение исходного текста")
        strength=1.0
    elif meaningful and not contradiction and text_score>=.88 and overlap>=.75:
        reasons.append("Очень похожий исходный текст")
        strength=text_score

    if common>=2 and photo_overlap>=.5:
        reasons.append(f"Совпадают сохранённые URL фотографий: {common}")
        strength=max(strength,.86 if text_score>=.70 else .74)
    elif common>=1 and (meaningful and text_score>=.70 and overlap>=.55 and not contradiction):
        reasons.append("Совпадает URL фотографии и похожий текст")
        strength=max(strength,.80)
    elif common>=1 and photo_overlap==1 and not (left["canon"] and right["canon"]):
        reasons.append("Совпадают URL фотографий; текста недостаточно для уверенной проверки")
        strength=max(strength,.62)

    if not reasons:
        return None
    if contradiction:
        reasons.append("В тексте различаются явные адреса или число комнат; обязательно проверьте")
    price_change=None
    lp,rp=left["price"],right["price"]
    # Only compare prices where the rental unit/currency is explicit AND text
    # strongly supports the same listing. Shared stock photos alone are not
    # evidence of a changed price for one property.
    if (lp and rp and lp["currency"]==rp["currency"] and lp["unit"]==rp["unit"] and lp["amount"]!=rp["amount"]
            and not contradiction and meaningful and (neutral_equal or (text_score>=.9 and overlap>=.80))):
        # Direction follows actual VK source date when both are available;
        # discovery timestamps are weaker and equal/missing dates are unordered.
        a_date,b_date=a.get("source_date"),b.get("source_date")
        basis="source_date"
        if not (type(a_date) is int and a_date>0 and type(b_date) is int and b_date>0):
            a_date,b_date=a.get("created_at"),b.get("created_at")
            basis="received_at"
        ordered=(type(a_date) is int and a_date>0 and type(b_date) is int and b_date>0 and a_date!=b_date)
        old,new=(lp,rp) if ordered and a_date<b_date else (rp,lp)
        price_change={"old":_public_price(old),"new":_public_price(new),
                      "order_known":ordered,"basis":basis if ordered else "unknown"}
        reasons.append("Возможное изменение явно указанной цены аренды" if ordered else
                       "Явные цены аренды различаются; порядок изменения не установлен")

    previous=_publication(b)
    if previous["sent_count"]:
        reasons.append("У похожего объявления уже есть подтверждённая публикация в канале")
    elif previous["manual_marked"]:
        reasons.append("Похожее объявление отмечено вручную; подтверждения отправки ботом нет")
    if previous["pending_count"] or previous["in_progress_count"]:
        reasons.append("Похожее объявление уже есть в очереди; это ещё не публикация")
    if previous["uncertain_count"]:
        reasons.append("Есть запись с неопределённым результатом отправки")

    return {
        "post_id":b.get("id"),"vk_post_id":b.get("vk_post_id"),"community_id":b.get("community_id"),
        "community_name":b.get("community_name") or str(b.get("community_id")),
        "post_type":b.get("post_type"),"tg_message_id":b.get("tg_message_id"),"tg_topic_id":b.get("tg_topic_id"),
        "source_date":b.get("source_date"),"created_at":b.get("created_at"),
        "text_excerpt":right["raw"][:180],"excerpt_truncated":len(right["raw"])>180,
        "text_score":round(text_score,3),"photo_overlap":round(photo_overlap,3),"photo_count":common,
        "score":round(strength,3),"reasons":reasons,"reason":"; ".join(reasons),
        "prior_publication":previous,"price_change":price_change,
    }


def _contact_keys(content,raw):
    result=set()
    for match in _PHONE.finditer(raw):
        digits=re.sub(r"\D","",match.group())
        if len(digits)==11:
            result.add(("phone","7"+digits[1:]))
    for match in _HANDLE.finditer(raw):
        result.add(("handle",match.group()[1:].casefold()))
    links=content.get("links") or []
    candidates=[m.group() for m in _URL.finditer(raw)]
    if isinstance(links,list):
        candidates.extend(x for x in links[:30] if isinstance(x,str))
    for url in candidates:
        try:
            url=url.strip().rstrip(".,!?)")
            parsed=urlsplit(url if "://" in url else "https://"+url)
            host=parsed.hostname
            path=parsed.path.rstrip("/")
        except ValueError:
            continue
        if not host or not path:
            continue
        if host in ("vk.com","m.vk.com","vk.ru") and (
                path.startswith("/wall") or path.startswith("/id")):
            continue
        if host in ("ugnest.com","www.ugnest.com") and path=="/links":
            continue
        if host in ("t.me","telegram.me") and re.fullmatch(r"/[A-Za-z][A-Za-z0-9_]{3,30}",path):
            result.add(("handle",path[1:].casefold()))
        elif host=="wa.me":
            digits=re.sub(r"\D","",path)
            if len(digits)==11 and digits[0] in "78":
                result.add(("phone","7"+digits[1:]))
        else:
            result.add(("link",host.casefold()+path))
    return result


def _advertising(left, right_profiles):
    raw=left["raw"]
    text=_normalized(raw)
    hints=[]
    # Explicit promotion of services, not simply a normal rental contact,
    # disclosed commission, agency mention, or "no agents" clause.
    paid = re.search(
        r"\b(?:купите|купить|оплатите|оплатить|платный\s+доступ|платная\s+подписка|"
        r"платн\w+\s+услуг\w*|стоимость\s+услуг)\b.{0,70}"
        r"\b(?:баз\w*|подписк\w*|доступ\w*|подбор\w*|сервис\w*|объявлен\w*|консультац\w*|услуг\w*)\b",
        text,re.S)
    business = re.search(
        r"\b(?:наш(?:е|а|и)?\s+агентств\w*|наш\s+сервис|наша\s+компания|"
        r"предлагаем\s+услуги|оказываем\s+услуги|профессиональн\w*\s+подбор\w*|"
        r"поможем\s+(?:подобрать|найти)\s+(?:жилье|квартир\w*|комнат\w*))\b", text)
    promotion = re.search(
        r"\b(?:подписывайтесь|подпишитесь|подписывайся|вступайте|вступите|"
        r"переходите|переходи|присоединяйтесь)\b.{0,90}"
        r"\b(?:наш\w*\s+(?:канал|групп\w*|сайт|сервис)|канал|групп\w*|сайт|ссылк\w*)\b",
        text,re.S)
    contacts=_contact_keys(left["content"],raw)
    if paid:
        hints.append("Возможная реклама: предложение платного сервиса, доступа или услуг")
    if business:
        hints.append("Возможная реклама: продвижение агентства, компании или услуги подбора")
    if promotion and contacts:
        hints.append("Возможная реклама: призыв подписаться или перейти во внешний ресурс")
    # Repeated contacts across clearly different original texts may also be
    # an owner with several properties. Flag only multiple distinct examples,
    # without exposing contact values or claiming proof of advertising.
    if contacts and _meaningful(left):
        examples=defaultdict(set)
        for right in right_profiles:
            if not _meaningful(right) or right["canon"]==left["canon"]:
                continue
            score,overlap=_similarity(left,right)
            if score>=.75 or overlap>=.70:
                continue
            for key in contacts & _contact_keys(right["content"],right["raw"]):
                examples[key].add(right["canon"])
        count=max((len(v) for v in examples.values()),default=0)
        if count>=2:
            hints.append(f"Возможная реклама: один контакт или ссылка встречается ещё в {count} разных объявлениях; это также может быть владелец нескольких объектов")
    return hints


def analyze_quality_rows(post: dict, candidates, *, limit=MAX_MATCHES) -> dict:
    """Pure analysis; caller supplies only already-compatible recent rows."""
    current=_profile(post)
    right=[
        _profile(c) for c in candidates if c.get("id") != post.get("id")
        and not (c.get("community_id")==post.get("community_id") and
                 post.get("vk_post_id") is not None and c.get("vk_post_id")==post.get("vk_post_id"))
    ][:MAX_CANDIDATES]
    matches=[]
    for profile in right:
        match=_match(current,profile)
        if match:
            matches.append(match)
    matches.sort(key=lambda m:(m["score"],bool(m["prior_publication"]["sent_count"]),
                               m["created_at"] or 0),reverse=True)
    return {"matches":matches[:max(0,limit)],"advertising":_advertising(current,right),
            "current_price":_public_price(current["price"]),"prior_publication":_publication(post),
            "error":None}


async def analyze_post_quality(db, config, post: dict, *, now=None) -> dict:
    """Bounded, coherent read-only SQLite snapshot + offloaded pure analysis."""
    # Do not let a report query or malformed historic content prevent the
    # moderator from reviewing the original source itself.
    current=dict(post)
    try:
        now_ts=int(time.time() if now is None else now.timestamp() if hasattr(now,"timestamp") else now)
        compatible=sorted(compatible_communities(config,post["community_id"]))
        path=Path(db.db_path).resolve(strict=True)
        async with aiosqlite.connect(path.as_uri()+"?mode=ro",uri=True,timeout=5) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN")
            async with conn.execute("""
                SELECT SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END) AS sent_count,
                       MAX(CASE WHEN status='sent' THEN sent_at END) AS last_sent_at,
                       SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending_count,
                       MIN(CASE WHEN status='pending' THEN schedule_time END) AS next_pending_at,
                       SUM(CASE WHEN status='uncertain' THEN 1 ELSE 0 END) AS uncertain_count,
                       SUM(CASE WHEN status IN ('processing','sending') THEN 1 ELSE 0 END) AS in_progress_count
                FROM scheduled_channel_posts WHERE post_id=?
            """,(post["id"],)) as cur:
                current.update(dict(await cur.fetchone()))
            marks=",".join("?" for _ in compatible)
            async with conn.execute(f"""
                WITH recent AS (
                    SELECT p.id,p.community_id,p.vk_post_id,p.post_type,p.content_json,
                           p.tg_message_id,p.tg_topic_id,p.source_date,p.created_at,p.moderation_status,
                           p.source_deleted,c.name AS community_name
                    FROM posts p LEFT JOIN communities c ON c.vk_id=p.community_id
                    WHERE p.community_id IN ({marks}) AND p.id<>?
                      AND COALESCE(p.source_date,p.created_at) BETWEEN ? AND ?
                    ORDER BY COALESCE(p.source_date,p.created_at) DESC,p.id DESC
                    LIMIT ?
                )
                SELECT recent.*,
                       SUM(CASE WHEN s.status='sent' THEN 1 ELSE 0 END) AS sent_count,
                       MAX(CASE WHEN s.status='sent' THEN s.sent_at END) AS last_sent_at,
                       SUM(CASE WHEN s.status='pending' THEN 1 ELSE 0 END) AS pending_count,
                       MIN(CASE WHEN s.status='pending' THEN s.schedule_time END) AS next_pending_at,
                       SUM(CASE WHEN s.status='uncertain' THEN 1 ELSE 0 END) AS uncertain_count,
                       SUM(CASE WHEN s.status IN ('processing','sending') THEN 1 ELSE 0 END) AS in_progress_count
                FROM recent LEFT JOIN scheduled_channel_posts s ON s.post_id=recent.id
                GROUP BY recent.id
            """,(*compatible,post["id"],now_ts-LOOKBACK_DAYS*86400,now_ts+300,MAX_CANDIDATES)) as cur:
                rows=[dict(r) for r in await cur.fetchall()]
            await conn.rollback()
        # This computation is pure and can be more expensive for 400 long
        # ads; keep the Telegram event loop responsive.
        return await asyncio.to_thread(analyze_quality_rows,current,rows)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Quality analysis unavailable (%s)",type(exc).__name__)
        result=analyze_quality_rows(current,[])
        result["error"]="Не удалось проверить сохранённые похожие объявления; выполните ручную проверку."
        return result


# Lightweight adapter for delivery/scheduling: these callers use the same
# evidence, but display a compact plain-text hint instead of raw excerpts.
review_post = analyze_post_quality


def format_review_warning(result: dict) -> str:
    lines=[]
    previous=result.get("prior_publication") or {}
    if previous.get("sent_count"):
        lines.append(f"Эта исходная запись уже была опубликована ботом ({previous['sent_count']}).")
    elif previous.get("manual_marked"):
        lines.append("Эта запись отмечена вручную, без подтверждения отправки ботом.")
    if previous.get("pending_count") or previous.get("in_progress_count"):
        lines.append("Запись уже есть в очереди; это не подтверждение публикации.")
    if previous.get("uncertain_count"):
        lines.append("Есть не подтверждённая отправка этой записи: проверьте канал.")
    for match in (result.get("matches") or [])[:3]:
        previous=match.get("prior_publication") or {}
        evidence=[]
        if previous.get("sent_count"):
            evidence.append("уже публиковалось")
        elif previous.get("manual_marked"):
            evidence.append("отмечено вручную")
        elif previous.get("pending_count") or previous.get("in_progress_count"):
            evidence.append("в очереди")
        if match.get("price_change"):
            change=match["price_change"]
            arrow="→" if change.get("order_known",True) else "↔"
            label="возможное изменение цены" if change.get("order_known",True) else "цены различаются, порядок неизвестен"
            evidence.append(f"{label}: {change['old']['display']} {arrow} {change['new']['display']}")
        cid,vid=match.get("community_id"),match.get("vk_post_id")
        if type(cid) is int and cid > 0 and type(vid) is int and vid > 0 and match.get("post_type")=="published":
            ref=f"https://vk.com/wall-{cid}_{vid}"
        else:
            ref=f"VK {cid}/{vid}"
        label=f"Похожее {ref} ({match.get('score',0):.0%})"
        lines.append(label + (": " + "; ".join(evidence) if evidence else ": проверьте вручную."))
    lines.extend((result.get("advertising") or [])[:4])
    if not lines:
        return ""
    return "⚠️ Подсказки модератору — не автоматическое решение:\n" + "\n".join("• "+line for line in lines)
