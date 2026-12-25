"""Offline-only quality review tests. Moderation hints are never decisions."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest

import aiosqlite

from database import Database
from quality_review import (
    analyze_post_quality, analyze_quality_rows, compatible_communities,
    extract_explicit_rent, format_review_warning,
)


BASE = ("Сдам светлую однокомнатную квартиру рядом с метро. Большая кухня, балкон, "
        "мебель и бытовая техника. Срок длительный, аккуратным жильцам. Аренда: {price} ₽/мес")


def post(pid, text, *, cid=1, vid=None, lane="published", photos=(), stamp=1000, **extra):
    return {"id":pid,"community_id":cid,"community_name":f"Community {cid}",
            "vk_post_id":vid if vid is not None else pid,"post_type":lane,
            "tg_message_id":1000+pid,"tg_topic_id":10+cid,"source_date":stamp,
            "created_at":stamp,"content_json":json.dumps({"text":text,"photos":list(photos)},
                                                       ensure_ascii=False),**extra}


class PriceTests(unittest.TestCase):
    def test_explicit_units_and_thousands(self):
        for text, amount in (
            ("40 000 руб./мес",40000),("40 тыс. ₽/мес",40000),
            ("Ежемесячная плата: 42 000 руб.",42000),("40,5 тыс ₽ в месяц",40500),
            ("Сдам квартиру, аренда 35000 рублей в месяц; залог 10000 рублей",35000),
            ("Сдам квартиру. 40000 ₽/мес; коммунальные платежи 5000 ₽/мес",40000),
        ):
            with self.subTest(text=text):
                p=extract_explicit_rent(text)
                self.assertIsNotNone(p)
                self.assertEqual(p["amount"],amount)
                self.assertEqual(p["currency"],"RUB")
                self.assertEqual(p["unit"],"month")
        p=extract_explicit_rent("Цена аренды 40 000 ₽")
        self.assertEqual(p["unit"],"rent")
        self.assertIn("период не указан",p["display"])
        self.assertEqual(extract_explicit_rent("Rent $900/month")["currency"],"USD")

    def test_never_infer_from_contacts_ranges_deposits_or_paid_service(self):
        for text in (
            "Залог 40 000 ₽; комиссия 20 000 ₽",
            "Цена: 45 000", "40к/мес", "Телефон +7 999 123 45 67; площадь 45 м2",
            "От 40 000 ₽ в месяц", "40–45 тыс. ₽/мес",
            "40 000 ₽/мес или 45 000 ₽/мес", "Сдается посуточно. Аренда: 5000 ₽",
            "Подписка 300 ₽/мес", "Коммунальные платежи 5000 ₽/мес",
            "Комиссия агентства 10 000 ₽/мес", "Депозит 20 000 ₽/мес",
            "Оплата сервиса 5000 ₽/мес",
        ):
            with self.subTest(text=text):
                self.assertIsNone(extract_explicit_rent(text))


class PureQualityTests(unittest.TestCase):
    def test_suspicious_same_listing_changed_price_and_previous_publication(self):
        current=post(10,BASE.format(price="35000"),stamp=2000,override_text="Отредактированный текст 999 ₽/мес")
        historic=post(5,BASE.format(price="30000"),lane="suggested",stamp=1000,
                      sent_count=1,last_sent_at=1500)
        original=deepcopy([current,historic])
        result=analyze_quality_rows(current,[historic])
        self.assertEqual([current,historic],original)
        self.assertEqual(result["current_price"]["amount"],35000)
        match=result["matches"][0]
        self.assertEqual(match["post_id"],5)
        self.assertEqual(match["text_excerpt"],BASE.format(price="30000")[:180])
        self.assertEqual(match["price_change"]["old"]["amount"],30000)
        self.assertEqual(match["price_change"]["new"]["amount"],35000)
        self.assertTrue(match["price_change"]["order_known"])
        self.assertEqual(match["prior_publication"]["sent_count"],1)
        warning=format_review_warning(result)
        self.assertIn("VK 1/5",warning)  # suggested: no fake public wall URL
        self.assertIn("30 000",warning)
        self.assertIn("35 000",warning)
        self.assertIn("уже публиковалось",warning)
        self.assertNotIn("Отредактированный",warning)

    def test_no_self_or_normal_same_source_cross_lane_false_match(self):
        current=post(10,BASE.format(price="35000"),vid=777)
        old_lane=post(5,BASE.format(price="35000"),vid=777,lane="suggested",sent_count=1)
        result=analyze_quality_rows(current,[current,old_lane])
        self.assertEqual(result["matches"],[])
        self.assertFalse(format_review_warning(result))

    def test_same_photo_url_and_low_text_similarity_flag_only_potential(self):
        a="https://sun9-1.userapi.com/impf/ABCDEFGHijklmnop123.jpg?quality=80"
        b="https://sun9-2.userapi.com/impf/ABCDEFGHijklmnop123.jpg?quality=95"
        current=post(10,"",photos=[a])
        other=post(5,"",photos=[b])
        result=analyze_quality_rows(current,[other])
        m=result["matches"][0]
        self.assertEqual(m["photo_count"],1)
        self.assertIsNone(m["price_change"])
        self.assertIn("текста недостаточно"," ".join(m["reasons"]))

    def test_incompatible_addresses_room_count_and_city_skip_text_only(self):
        base="Сдам квартиру в Москве, ул. Ленина, дом 5. Светлая 1-комнатная квартира с мебелью, балконом и техникой."
        current=post(10,base)
        others=[
            post(5,base.replace("дом 5","дом 8")),
            post(6,base.replace("1-комнатная","2-комнатная")),
            post(7,base.replace("в Москве","в Санкт-Петербурге")),
        ]
        self.assertEqual(analyze_quality_rows(current,others)["matches"],[])

    def test_price_never_compares_different_currency_period_or_range(self):
        current=post(10,BASE.format(price="35000"),stamp=2000)
        variants=[
            post(5,BASE.format(price="30000").replace("₽","EUR")),
            post(6,BASE.format(price="30000").replace("/мес","")),
            post(7,BASE.format(price="30–35 тыс.")),
        ]
        self.assertTrue(all(m["price_change"] is None for m in analyze_quality_rows(current,variants)["matches"]))

    def test_unordered_price_difference_not_claimed_chronological(self):
        current=post(10,BASE.format(price="35000"),stamp=1000)
        other=post(5,BASE.format(price="30000"),stamp=1000)
        result=analyze_quality_rows(current,[other])
        self.assertFalse(result["matches"][0]["price_change"]["order_known"])
        self.assertIn("↔",format_review_warning(result))
        self.assertIn("порядок неизвестен",format_review_warning(result))

    def test_advertising_is_hint_not_rejection_or_raw_contact_leak(self):
        legitimate=post(1,"Сдам квартиру. Без посредников и комиссии. Агентам не звонить. Пишите в ЛС.")
        self.assertEqual(analyze_quality_rows(legitimate,[])["advertising"],[])
        ad=post(2,"Наше агентство недвижимости предлагает услуги подбора. Подписывайтесь на наш канал https://t.me/examplechan")
        result=analyze_quality_rows(ad,[])
        self.assertGreaterEqual(len(result["advertising"]),2)
        warning=format_review_warning(result)
        self.assertIn("не автоматическое решение",warning)
        self.assertNotIn("examplechan",warning)
        paid=post(3,"Купите доступ к базе объявлений. Оплатите услуги подбора.")
        self.assertTrue(analyze_quality_rows(paid,[])["advertising"])

    def test_repeat_contact_only_after_distinct_ads_not_same_reposts(self):
        phone="+7 999 123 45 67"
        current=post(10,BASE.format(price="35000")+" Телефон "+phone)
        duplicate=post(5,BASE.format(price="35000")+" Телефон "+phone)
        other1=post(6,"Сдается отдельная комната в коммунальной квартире возле вокзала, только женщине, без животных. "+phone)
        other2=post(7,"Большой коттедж у леса, баня, участок, парковка для двух автомобилей, свежий ремонт. "+phone)
        self.assertEqual(analyze_quality_rows(current,[duplicate])["advertising"],[])
        hints=analyze_quality_rows(current,[duplicate,other1,other2])["advertising"]
        self.assertEqual(len(hints),1)
        self.assertIn("ещё в 2",hints[0])
        self.assertNotIn(phone,hints[0])

    def test_compatibility_requires_same_explicit_city_and_niche(self):
        entries=[
            SimpleNamespace(group_id=1,name="СПб — аренда квартир",channel_id=-1001),
            SimpleNamespace(group_id=2,name="Санкт-Петербург — снять жилье",channel_id=-1002),
            SimpleNamespace(group_id=3,name="Москва — аренда квартир",channel_id=-1001),
            SimpleNamespace(group_id=4,name="СПб — продажа квартир",channel_id=-1001),
            SimpleNamespace(group_id=5,name="Уютное жилье",channel_id=-1001),
        ]
        self.assertEqual(compatible_communities(SimpleNamespace(COMMUNITIES=entries),1),{1,2})


class DatabaseQualityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=Database(str(Path(self.temp.name)/"test.db"))
        await self.db.connect()
        self.now=int(time.time())
        self.cfg=SimpleNamespace(COMMUNITIES=[
            SimpleNamespace(group_id=1,name="СПб аренда квартир"),
            SimpleNamespace(group_id=2,name="Санкт-Петербург снять жилье"),
            SimpleNamespace(group_id=3,name="Москва аренда квартир"),
        ])
        for c in self.cfg.COMMUNITIES:
            await self.db.upsert_community(c.group_id,c.name,"",-(1000+c.group_id),
                                           c.group_id*10+1,c.group_id*10+2)

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def add(self, cid, vid, text, age=0, lane="published"):
        async with aiosqlite.connect(self.db.db_path) as c:
            stamp=self.now-age
            cur=await c.execute("""
                INSERT INTO posts(community_id,vk_post_id,post_type,tg_message_id,tg_topic_id,
                    source_date,created_at,content_json,delivery_status)
                VALUES(?,?,?,?,?,?,?,?, 'sent')
            """,(cid,vid,lane,1000+vid,cid*10+1,stamp,stamp,json.dumps({"text":text},ensure_ascii=False)))
            await c.commit()
            return cur.lastrowid

    async def queue(self,pid,status,at=None):
        async with aiosqlite.connect(self.db.db_path) as c:
            await c.execute("""
                INSERT INTO scheduled_channel_posts(post_id,channel_id,content_json,schedule_time,sent_at,status)
                VALUES(?,-1001,'{}',?,?,?)
            """,(pid,self.now+3600,at,status))
            await c.commit()

    async def test_recent_readonly_compatible_matches_and_statuses(self):
        current=await self.add(1,11,BASE.format(price="35000"))
        old=await self.add(2,12,BASE.format(price="30000"),age=3600)
        old_incompatible=await self.add(3,13,BASE.format(price="30000"),age=3600)
        old_outside=await self.add(1,14,BASE.format(price="30000"),age=91*86400)
        await self.queue(old,"sent",self.now-1200)
        await self.queue(old,"pending")
        await self.queue(old,"uncertain")
        await self.queue(current,"pending")
        row=await self.db.get_post_by_id(current)
        before=deepcopy(row)
        result=await analyze_post_quality(self.db,self.cfg,row,now=self.now)
        self.assertIsNone(result["error"])
        self.assertEqual([m["post_id"] for m in result["matches"]],[old])
        m=result["matches"][0]
        self.assertEqual(m["prior_publication"]["sent_count"],1)
        self.assertEqual(m["prior_publication"]["last_sent_at"],self.now-1200)
        self.assertEqual(m["prior_publication"]["pending_count"],1)
        self.assertEqual(m["prior_publication"]["uncertain_count"],1)
        self.assertEqual(result["prior_publication"]["pending_count"],1)
        self.assertEqual((await self.db.get_post_by_id(current)),before)
        self.assertEqual(row,before)
        self.assertNotIn(old_incompatible,[m["post_id"] for m in result["matches"]])
        self.assertNotIn(old_outside,[m["post_id"] for m in result["matches"]])
        self.assertIn("https://vk.com/wall-2_12",format_review_warning(result))


if __name__ == "__main__":
    unittest.main()
