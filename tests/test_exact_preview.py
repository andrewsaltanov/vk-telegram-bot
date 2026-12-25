"""Offline publication/preview parity; no network, real channels or DB writes."""
import html
import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

from aiogram.types import BufferedInputFile

with patch("dotenv.load_dotenv"):
    from handlers import editor
    from callbacks import PreviewCallback

from post_sender import (
    BRAND_TEXT,MAX_TEXT,_rendered_units,build_channel_caption,build_continuation_messages,
    send_channel_preview,send_post_to_channel,send_vk_post_to_topic,
)


GROUP=-1001234567890
CHANNEL=-1009876543210


class Recorder:
    def __init__(self):
        self.calls=[]
        self.next_id=1
    def _id(self):
        item=SimpleNamespace(message_id=self.next_id)
        self.next_id+=1
        return item
    async def send_message(self,**kw):
        self.calls.append(("message",kw.copy()))
        return self._id()
    async def send_photo(self,**kw):
        kw=kw.copy()
        p=kw.pop("photo")
        kw["photo"]=(p.filename,p.data)
        self.calls.append(("photo",kw))
        return self._id()
    async def send_media_group(self,**kw):
        kw=kw.copy()
        media=kw.pop("media")
        kw["media"]=[(m.media.filename,m.media.data,m.caption,m.parse_mode) for m in media]
        self.calls.append(("album",kw))
        return [self._id() for _ in media]


def normalized_calls(recorder):
    result=[]
    for method,kwargs in recorder.calls:
        kw=kwargs.copy()
        kw.pop("chat_id",None)
        kw.pop("message_thread_id",None)
        result.append((method,kw))
    return result


def rendered_text(text):
    return html.unescape(re.sub(r"<[^>]+>","",text))


def fake_config():
    from datetime import timezone
    return SimpleNamespace(GROUP_ID=GROUP,ADMIN_IDS=[42],TIMEZONE="UTC",tz=timezone.utc)


def fake_post(content,**kw):
    row={"id":21,"vk_post_id":321,"community_id":11,"post_type":"suggested","tg_topic_id":101,
         "content_json":json.dumps(content,ensure_ascii=False),"override_text":None}
    row.update(kw)
    return row


class TextTests(unittest.TestCase):
    def test_unicode_suggested_remainder_and_published_link(self):
        raw=("Сдаётся <студия> & Квартира 😀. Цена 35 000 рублей в месяц! " * 180)+"КОНЕЦ"
        content={"text":raw,"author_link":"https://vk.com/id123","post_link":"https://vk.com/wall-11_321"}
        caption,remainder=build_channel_caption(content,MAX_TEXT,True)
        self.assertIn("Продолжение описания",caption)
        prefix=rendered_text(caption).split("…",1)[0]
        self.assertEqual(raw[:len(prefix)],prefix)
        self.assertEqual(raw[len(prefix):],remainder)
        comments=build_continuation_messages(remainder)
        self.assertIn("КОНЕЦ",comments[-1])
        self.assertTrue(all(_rendered_units(c)<=MAX_TEXT for c in [caption,*comments]))
        wall,remaining=build_channel_caption(content,MAX_TEXT,False)
        self.assertIsNotNone(remaining)
        self.assertIn("Продолжение описания",wall)
        wall_prefix=rendered_text(wall).split("…",1)[0]
        self.assertEqual(wall_prefix+remaining,raw)
        self.assertIn(content["post_link"],wall)
        self.assertLessEqual(_rendered_units(wall),MAX_TEXT)

    def test_short_text_retains_historical_original_and_links(self):
        text="  Автор <без> исправлений!\nЦена 35 000 ₽  "
        body,remaining=build_channel_caption(
            {"text":text,"author_link":"https://vk.com/id42","post_link":"https://vk.com/wall-11_321",
             "links":["https://example.test/abc"]},MAX_TEXT,False)
        self.assertIsNone(remaining)
        self.assertTrue(rendered_text(body).startswith(text))
        self.assertIn("https://vk.com/wall-11_321",body)
        self.assertIn("https://example.test/abc",body)


class PayloadParityTests(unittest.IsolatedAsyncioTestCase):
    async def test_service_hashtags_on_render_only_all_lanes(self):
        raw="Автор #Сдаю_гнездышко@yuytnoe_gnezdishko  @yuytnoe_gnezdishko #другой@yuytnoe_gnezdishko."
        content={"text":raw}
        expected="Автор #Сдаю_гнездышко  @yuytnoe_gnezdishko #другой@yuytnoe_gnezdishko."
        for suggested in (True,False):
            a,b,c=Recorder(),Recorder(),Recorder()
            await send_post_to_channel(a,CHANNEL,content,suggested)
            await send_channel_preview(b,GROUP,content,suggested,message_thread_id=101)
            await send_vk_post_to_topic(c,GROUP,101,content,is_suggested=suggested)
            for recorder in (a,b,c):
                self.assertTrue(rendered_text(recorder.calls[0][1]["text"]).startswith(expected))
            self.assertEqual(normalized_calls(a),normalized_calls(b))
            self.assertEqual(content["text"],raw)

    async def test_service_hashtag_in_suggested_channel_overflow(self):
        raw="Длинное объявление 😀. " * 350 + "#проверено@yuytnoe_gnezdishko #неизвестный@yuytnoe_gnezdishko"
        content={"text":raw}
        a,b=Recorder(),Recorder()
        pa=await send_post_to_channel(a,CHANNEL,content,True)
        pb=await send_channel_preview(b,GROUP,content,True,message_thread_id=101)
        self.assertEqual(pa,pb)
        self.assertIsNone(pa[1])
        joined="".join(rendered_text(kw["text"]) for method,kw in a.calls if method=="message")
        self.assertIn("#проверено #неизвестный@yuytnoe_gnezdishko",joined)
        self.assertNotIn("#проверено@yuytnoe_gnezdishko",joined)
        self.assertEqual(content["text"],raw)

    async def test_real_photo_caption_and_preview_have_identical_payload(self):
        content={"text":"Сдаётся комната! Цена 15 000 ₽.","photos":["https://example.test/p"],
                 "author_link":"https://vk.com/id42","post_link":"https://vk.com/wall-11_321"}
        a,b=Recorder(),Recorder()
        with patch("post_sender._download_photos",new=AsyncMock(side_effect=lambda urls:[BufferedInputFile(b"photo","p.jpg")])):
            pa=await send_post_to_channel(a,CHANNEL,content,True)
            pb=await send_channel_preview(b,GROUP,content,True,message_thread_id=101)
        self.assertEqual(pa,pb)
        self.assertEqual(normalized_calls(a),normalized_calls(b))
        self.assertEqual(a.calls[0][0],"photo")
        self.assertEqual(b.calls[0][1]["chat_id"],GROUP)
        self.assertEqual(b.calls[0][1]["message_thread_id"],101)
        self.assertNotIn("reply_markup",b.calls[0][1])
        self.assertIn("Сдаётся комната",b.calls[0][1]["caption"])

    async def test_album_long_suggested_and_published_parity(self):
        text=("Уютная квартира! Цена & условия: 35 000₽ 😀.\n" * 230)+"Последнее слово"
        content={"text":text,"photos":["a","b"],"post_link":"https://vk.com/wall-11_321"}
        for suggested in (True,False):
            a,b=Recorder(),Recorder()
            with patch("post_sender._download_photos",new=AsyncMock(side_effect=lambda urls:[BufferedInputFile(b"x","a.jpg"),BufferedInputFile(b"y","b.jpg")])):
                pa=await send_post_to_channel(a,CHANNEL,content,suggested)
                pb=await send_channel_preview(b,GROUP,content,suggested,message_thread_id=101)
            self.assertEqual(pa,pb)
            self.assertEqual(normalized_calls(a),normalized_calls(b))
            self.assertEqual(a.calls[0][0],"album")
            self.assertEqual(len(a.calls[0][1]["media"]),2)
            text_calls=[kw for method,kw in a.calls if method=="message"]
            self.assertGreater(len(text_calls),1)
            self.assertTrue(all(kw["reply_to_message_id"]==1 for kw in text_calls))
            self.assertFalse(any("blockquote" in kw["text"] for kw in text_calls))
            self.assertTrue(all(_rendered_units(kw["text"])<=MAX_TEXT for kw in text_calls))
            self.assertIsNone(pa[1])
            joined="".join(rendered_text(kw["text"]) for kw in text_calls)
            self.assertTrue(joined.startswith(text))
            self.assertEqual(joined.count(BRAND_TEXT),1)
            self.assertIn("https://vk.com/wall-11_321",text_calls[-1]["text"])
            self.assertEqual(len(pa[0]),2+len(text_calls))

    async def test_moderation_superlong_both_lanes_no_truncation_or_manual_warning(self):
        raw=("  Фраза <tag> & 😀\n\n"*600)+"КОНЕЦ"
        for suggested in (True,False):
            for photos in ([],["a"],["a","b"]):
                recorder=Recorder()
                with patch("post_sender._download_photos",new=AsyncMock(side_effect=lambda urls:[BufferedInputFile(b"x",f"{i}.jpg") for i,_ in enumerate(urls)])):
                    ids=await send_vk_post_to_topic(recorder,GROUP,101,{"text":raw,"photos":photos,"post_link":"https://vk.com/wall-11_321"},keyboard="keyboard",is_suggested=suggested,post_db_id=2)
                messages=[kw for method,kw in recorder.calls if method=="message"]
                prefix=rendered_text(messages[0]["text"]).split("…",1)[0]
                chunks=[rendered_text(kw["text"]) for kw in messages[1:]]
                self.assertEqual(prefix+"".join(chunks),raw)
                self.assertTrue(all(_rendered_units(kw["text"])<=MAX_TEXT for kw in messages))
                self.assertEqual(messages[0]["reply_markup"],"keyboard")
                self.assertNotIn("сокращён",messages[0]["text"])
                self.assertEqual(len(ids),len(set(ids)))

    async def test_moderation_partial_or_missing_photo_warns_and_one_manual_keyboard(self):
        raw=("Длинная квартира с фото 😀  "*400)+"КОНЕЦ"
        for files in ([],[BufferedInputFile(b"x","x.jpg")]):
            recorder=Recorder()
            with patch("post_sender._download_photos",new=AsyncMock(return_value=files)):
                ids=await send_vk_post_to_topic(recorder,GROUP,101,{"text":raw,"photos":["a","b"]},keyboard="keyboard",post_db_id=2)
            messages=[kw for method,kw in recorder.calls if method=="message"]
            controls=[kw for _,kw in recorder.calls if kw.get("reply_markup")]
            self.assertEqual(len(controls),1)
            self.assertIn("Не удалось загрузить",messages[-1]["text"])
            prefix=rendered_text(messages[0]["text"]).split("…",1)[0]
            self.assertEqual(prefix+"".join(rendered_text(kw["text"]) for kw in messages[1:-1]),raw)
            self.assertEqual(len(ids),len(set(ids)))

    async def test_superlong_text_always_in_channel_without_discussion_lookup(self):
        raw=("Квартира & 😀  \n"*1000)+"КОНЕЦ"
        for suggested in (True,False):
            for photos in ([],["a","b"]):
                content={"text":raw,"photos":photos}
                a,b=Recorder(),Recorder()
                for recorder in (a,b):recorder.get_chat=AsyncMock(side_effect=AssertionError("No discussion lookup is needed"))
                with patch("post_sender._download_photos",new=AsyncMock(side_effect=lambda urls:[BufferedInputFile(b"x",f"{i}.jpg") for i,_ in enumerate(urls)])):
                    pa=await send_post_to_channel(a,CHANNEL,content,suggested)
                    pb=await send_channel_preview(b,GROUP,content,suggested,message_thread_id=101,target_channel_id=CHANNEL)
                self.assertEqual(pa,pb); self.assertIsNone(pa[1])
                self.assertEqual(normalized_calls(a),normalized_calls(b))
                messages=[kw for method,kw in a.calls if method=="message"]
                joined="".join(rendered_text(kw["text"]) for kw in messages)
                self.assertEqual(joined.removesuffix("\n\n"+BRAND_TEXT),raw)
                self.assertTrue(all(kw["reply_to_message_id"]==1 for kw in messages[1:]))
                self.assertTrue(all(_rendered_units(kw["text"])<=MAX_TEXT for kw in messages))
                self.assertEqual(len(pa[0]),len(set(pa[0])))
                a.get_chat.assert_not_awaited();b.get_chat.assert_not_awaited()

    async def test_fit_text_with_album_keeps_exactly_one_expandable_reply(self):
        raw="Уютная квартира 😀. "*100+"КОНЕЦ"
        content={"text":raw,"photos":["a","b"],"post_link":"https://vk.com/wall-11_321"}
        a,b=Recorder(),Recorder()
        with patch("post_sender._download_photos",new=AsyncMock(side_effect=lambda urls:[BufferedInputFile(b"x",f"{i}.jpg") for i,_ in enumerate(urls)])):
            pa=await send_post_to_channel(a,CHANNEL,content)
            pb=await send_channel_preview(b,GROUP,content,message_thread_id=101)
        self.assertEqual(pa,pb);self.assertIsNone(pa[1]);self.assertEqual(normalized_calls(a),normalized_calls(b))
        self.assertEqual([method for method,_ in a.calls],["album","message"])
        body=a.calls[1][1]
        self.assertEqual(body["reply_to_message_id"],1);self.assertTrue(body["text"].startswith("<blockquote expandable>"))
        self.assertTrue(rendered_text(body["text"]).startswith(raw));self.assertLessEqual(_rendered_units(body["text"]),MAX_TEXT)

    async def test_author_text_at_limit_with_photos_keeps_one_expandable_reply(self):
        raw="а"*4096
        for photos in (["a"],["a","b"]):
            content={"text":raw,"photos":photos,"post_link":"https://vk.com/wall-11_321"}
            a,b=Recorder(),Recorder();layout={}
            with patch("post_sender._download_photos",new=AsyncMock(side_effect=lambda urls:[BufferedInputFile(b"x",f"{i}.jpg") for i,_ in enumerate(urls)])):
                pa=await send_post_to_channel(a,CHANNEL,content,report_keyboard="report",subscriber_layout=layout)
                pb=await send_channel_preview(b,GROUP,content,message_thread_id=101,report_keyboard="report")
            self.assertEqual(normalized_calls(a),normalized_calls(b));self.assertEqual(pa,pb)
            self.assertIsNone(pa[1]);self.assertEqual(len([m for m,_ in a.calls if m=="message"]),1)
            self.assertIn(content["post_link"],str(a.calls[0][1]));self.assertNotIn("reply_markup",a.calls[0][1])
            body=a.calls[-1][1];self.assertEqual(rendered_text(body["text"]),raw)
            self.assertTrue(body["text"].startswith("<blockquote expandable>"));self.assertEqual(layout["report_anchor_id"],pa[0][-1])

    async def test_superlong_report_buttons_only_at_end_and_source_footer_once(self):
        raw="Цена 35000 ₽ и условия. "*300+"КОНЕЦ"
        content={"text":raw,"author_link":"https://vk.com/id42","post_link":"https://vk.com/wall-11_321"}
        recorder=Recorder();layout={}
        ids,remainder,_=await send_post_to_channel(recorder,CHANNEL,content,report_keyboard="report",subscriber_layout=layout)
        self.assertIsNone(remainder);self.assertGreater(len(ids),1)
        messages=[kw for method,kw in recorder.calls if method=="message"]
        self.assertTrue(all("reply_markup" not in kw for kw in messages[:-1]))
        self.assertEqual(messages[-1]["reply_markup"],"report")
        self.assertEqual(layout["report_anchor_id"],ids[-1])
        self.assertEqual(sum(kw["text"].count(content["post_link"]) for kw in messages),1)
        self.assertTrue("".join(rendered_text(kw["text"]) for kw in messages).startswith(raw))

    async def test_photo_failure_uses_identical_full_text_fallback(self):
        text="Очень длинное объявление. " * 800 + "Последнее слово."
        content={"text":text,"photos":["a","b"],"author_link":"https://vk.com/id555"}
        a,b=Recorder(),Recorder()
        with patch("post_sender._download_photos",new=AsyncMock(return_value=[])):
            pa=await send_post_to_channel(a,CHANNEL,content,True)
            pb=await send_channel_preview(b,GROUP,content,True,message_thread_id=1)
        self.assertEqual(pa,pb)
        self.assertTrue(pa[2])
        self.assertEqual(normalized_calls(a),normalized_calls(b))
        self.assertTrue(all(call[0]=="message" for call in b.calls))
        self.assertTrue(all("message_thread_id" not in call[1] for call in b.calls))
        self.assertIsNone(pa[1])
        self.assertTrue("".join(rendered_text(kw["text"]) for _,kw in b.calls).startswith(text))
        self.assertIn("Последнее слово.",b.calls[-1][1]["text"])
        self.assertTrue(all(_rendered_units(kw["text"])<=MAX_TEXT for _,kw in b.calls))


class EditorPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_quality_evidence_separate_from_pending_exact_payload(self):
        post=fake_post({"text":"Авторский текст 35 000 ₽","photos":["old"]})
        queued={"text":"Снимок расписания 35 000 ₽","photos":["snapshot"]}
        db=SimpleNamespace(
            get_post_by_id=AsyncMock(return_value=post),
            get_pending_scheduled_for_post=AsyncMock(return_value=[{"content_json":json.dumps(queued),"is_suggested":True}]),
        )
        message=SimpleNamespace(chat=SimpleNamespace(id=GROUP),message_thread_id=101,reply=AsyncMock())
        callback=SimpleNamespace(message=message,from_user=SimpleNamespace(id=42),answer=AsyncMock())
        report={"matches":[{"post_id":8,"vk_post_id":88,"community_id":11,"community_name":"A < B",
                              "post_type":"published","tg_message_id":70,"tg_topic_id":101,
                              "reasons":["Очень похожий текст","Совпадает фото"],
                              "text_excerpt":"Авторский текст 30 000 ₽",
                              "prior_publication":{"sent_count":1},
                              "price_change":{"old":{"display":"30 000 ₽"},"new":{"display":"35 000 ₽"}}}],
                "advertising":["Рекламная формулировка"],"prior_publication":{},"current_price":None}
        transport=Recorder()
        with patch.object(editor,"analyze_post_quality",new=AsyncMock(return_value=report)), \
             patch.object(editor,"send_channel_preview",new=AsyncMock(return_value=([1,2],"Остаток оригинала 😀",False))) as preview:
            await editor.preview_ad(callback,PreviewCallback(post_db_id=21),db,fake_config(),transport)
        preview.assert_awaited_once_with(transport,GROUP,queued,True,message_thread_id=101)
        body="\n".join(call.args[0] for call in message.reply.await_args_list)
        self.assertIn("Подозрительные совпадения",body)
        self.assertIn("30 000 ₽ ↔ 35 000 ₽",body)
        self.assertIn("Предпросмотр продолжения в связанном обсуждении",body)
        for chunk in build_continuation_messages("Остаток оригинала 😀"):
            self.assertIn(chunk,body)
        self.assertIn("Возможная реклама",body)
        self.assertIn("A &lt; B",body)
        self.assertIn("В канал ничего не опубликовано",body)
        self.assertNotIn("Рекламная формулировка",queued["text"])

    async def test_group_scope_forbids_any_preview_send_outside_group(self):
        message=SimpleNamespace(chat=SimpleNamespace(id=CHANNEL),message_thread_id=None,reply=AsyncMock())
        with patch.object(editor,"send_channel_preview",new=AsyncMock()) as preview:
            await editor._send_preview(message,object(),fake_config(),fake_post({"text":"test"}),Recorder())
        preview.assert_not_awaited()


if __name__=="__main__":
    unittest.main()
