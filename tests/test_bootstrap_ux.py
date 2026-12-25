"""Historical reconciliation UX regression tests: mocks only, no VK/Telegram APIs."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

with patch("dotenv.load_dotenv"):
    from handlers import bootstrap,panel
    from callbacks import BootstrapCandidateCallback,BootstrapConfirmCallback,PanelActionCallback

GROUP=-1001234567890
TOPIC=101
PID=1_000_000_001
COMM={"vk_id":11,"name":"A < B","channel_id":-100555,"published_topic_id":101,"suggested_topic_id":102}


def cfg():
    return SimpleNamespace(
        GROUP_ID=GROUP,ADMIN_IDS=[42,43],TIMEZONE="Europe/Moscow",
        COMMUNITIES=[SimpleNamespace(group_id=11,channel_id=-100555)],
    )


def candidate(**kw):
    row={"id":PID,"vk_post_id":321,"community_id":11,"post_type":"published",
         "tg_topic_id":TOPIC,"source_date":1798135200,"delivery_status":"bootstrap_review",
         "bootstrap_resolution":"historical_overlap","bootstrap_resolved_at":None,
         "content_json":json.dumps({"text":"Объявление <важно>","photos":["https://example.test/a"]})}
    row.update(kw)
    return row


def message(thread=None,user=42,group=GROUP,**kw):
    attrs={"chat":SimpleNamespace(id=group),"message_thread_id":thread,"message_id":51,
           "from_user":SimpleNamespace(id=user),"text":"","reply_to_message":None,
           "reply":AsyncMock(return_value=SimpleNamespace(message_id=500)),
           "edit_reply_markup":AsyncMock(),"edit_text":AsyncMock()}
    attrs.update(kw)
    return SimpleNamespace(**attrs)


def callback(thread=None,user=42,group=GROUP):
    return SimpleNamespace(message=message(thread,user,group),from_user=SimpleNamespace(id=user),answer=AsyncMock())


def db_fake(row=None):
    row=row or candidate()
    return SimpleNamespace(
        get_bootstrap_candidates=AsyncMock(return_value=[row]),
        get_bootstrap_status=AsyncMock(return_value={"enabled":True,"cutoff_ts":1798135200,"lanes":[]}),
        get_post_by_id=AsyncMock(return_value=row),
        get_community=AsyncMock(return_value=COMM),
        get_community_by_topic_id=AsyncMock(return_value=COMM),
        resolve_bootstrap_candidate=AsyncMock(return_value=True),
        get_pending_scheduled_for_post=AsyncMock(return_value=[]),
    )


def state_fake(**data):
    return SimpleNamespace(clear=AsyncMock(),set_state=AsyncMock(),set_data=AsyncMock(),get_data=AsyncMock(return_value=data))


class ParseTests(unittest.TestCase):
    def test_numeric_and_group_topic_links(self):
        self.assertEqual(bootstrap.parse_message_ids(
            "https://t.me/c/1234567890/101/500?single, 501 https://t.me/c/1234567890/502?thread=101",
            GROUP,TOPIC),[500,501,502])

    def test_wrong_group_topic_bad_or_duplicate_ids_rejected(self):
        for text in (
            "https://t.me/c/999/101/500","https://t.me/c/1234567890/102/500",
            "https://t.me/c/1234567890/500?thread=102","https://example.test/c/1234567890/101/500",
            "https://t.me.evil.test/c/1234567890/500","0","-1","500,500","",
        ):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    bootstrap.parse_message_ids(text,GROUP,TOPIC)


class BootstrapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bootstrap._confirmations.clear()
        self.cfg=cfg()

    async def test_list_general_and_related_topic_scope(self):
        db=db_fake()
        general=message()
        await bootstrap.send_bootstrap_list(general,db,self.cfg)
        db.get_bootstrap_candidates.assert_awaited_once_with(
            community_id=None,topic_id=None,status="bootstrap_review",limit=7,offset=0)
        text=general.reply.await_args.args[0]
        self.assertIn("A &lt; B",text)
        self.assertIn("МСК",text)
        db.get_bootstrap_candidates.reset_mock()
        await bootstrap.send_bootstrap_list(message(thread=TOPIC),db,self.cfg)
        db.get_bootstrap_candidates.assert_awaited_once_with(
            community_id=11,topic_id=TOPIC,status="bootstrap_review",limit=7,offset=0)

    async def test_candidate_detail_provides_exact_vk_and_target_links(self):
        db=db_fake(); cb=callback()
        await bootstrap.bootstrap_candidate(cb,BootstrapCandidateCallback(post_db_id=PID,action="open"),db,self.cfg,state_fake())
        body=cb.message.reply.await_args.args[0]
        self.assertIn("https://vk.com/wall-11_321",body)
        self.assertIn("https://t.me/c/1234567890/101",body)
        self.assertIn("Объявление &lt;важно&gt;",body)
        self.assertIn("не повторная публикация",body)
        db.resolve_bootstrap_candidate.assert_not_awaited()

    async def test_send_requires_operator_confirmation_and_is_one_time(self):
        db=db_fake(); cb=callback()
        await bootstrap.bootstrap_candidate(cb,BootstrapCandidateCallback(post_db_id=PID,action="send"),db,self.cfg,state_fake())
        db.resolve_bootstrap_candidate.assert_not_awaited()
        token=next(iter(bootstrap._confirmations))
        apply=BootstrapConfirmCallback(token=token,action="apply")
        await bootstrap.bootstrap_confirm(callback(user=43),apply,db,self.cfg)
        db.resolve_bootstrap_candidate.assert_not_awaited()
        await bootstrap.bootstrap_confirm(callback(thread=1),apply,db,self.cfg)
        db.resolve_bootstrap_candidate.assert_awaited_once()
        self.assertEqual(db.resolve_bootstrap_candidate.await_args.args[:3],(PID,"send",42))
        await bootstrap.bootstrap_confirm(callback(),apply,db,self.cfg)
        db.resolve_bootstrap_candidate.assert_awaited_once()

    async def test_stale_send_card_after_other_admin_skip_does_not_send(self):
        db=db_fake(); cb=callback()
        await bootstrap.bootstrap_candidate(cb,BootstrapCandidateCallback(post_db_id=PID,action="send"),db,self.cfg,state_fake())
        token=next(iter(bootstrap._confirmations))
        db.get_post_by_id.return_value=candidate(delivery_status="bootstrap_skipped",bootstrap_resolution="skip")
        await bootstrap.bootstrap_confirm(callback(),BootstrapConfirmCallback(token=token,action="apply"),db,self.cfg)
        db.resolve_bootstrap_candidate.assert_not_awaited()

    async def test_wrong_group_user_topic_rejected(self):
        for cb in (callback(group=-100999),callback(user=99),callback(thread=102)):
            db=db_fake()
            await bootstrap.bootstrap_candidate(cb,BootstrapCandidateCallback(post_db_id=PID,action="send"),db,self.cfg,state_fake())
            db.resolve_bootstrap_candidate.assert_not_awaited()
            cb.message.reply.assert_not_awaited()
        self.assertFalse(bootstrap._confirmations)

    async def test_present_link_first_then_explicit_confirmation(self):
        db=db_fake(); state=state_fake(post_id=PID,topic_key=1,prompt_id=500)
        response=message(thread=1,text="https://t.me/c/1234567890/101/500,501",
                         reply_to_message=SimpleNamespace(message_id=500))
        await bootstrap.capture_bootstrap_link(response,state,db,self.cfg)
        db.resolve_bootstrap_candidate.assert_not_awaited()
        token=next(iter(bootstrap._confirmations))
        await bootstrap.bootstrap_confirm(callback(thread=None),BootstrapConfirmCallback(token=token,action="apply"),db,self.cfg)
        self.assertEqual(db.resolve_bootstrap_candidate.await_args.args,(PID,"present",42))
        self.assertEqual(db.resolve_bootstrap_candidate.await_args.kwargs["msg_ids"],[500,501])

    async def test_present_unlinked_never_enqueues_send(self):
        db=db_fake()
        await bootstrap.bootstrap_candidate(callback(),BootstrapCandidateCallback(post_db_id=PID,action="present_unlinked"),db,self.cfg,state_fake())
        token=next(iter(bootstrap._confirmations))
        await bootstrap.bootstrap_confirm(callback(),BootstrapConfirmCallback(token=token,action="apply"),db,self.cfg)
        self.assertEqual(db.resolve_bootstrap_candidate.await_args.args,(PID,"present_unlinked",42))
        self.assertIsNone(db.resolve_bootstrap_candidate.await_args.kwargs["msg_ids"])

    async def test_unknown_date_cannot_open_send_confirmation(self):
        db=db_fake(candidate(source_date=None))
        await bootstrap.bootstrap_candidate(callback(),BootstrapCandidateCallback(post_db_id=PID,action="send"),db,self.cfg,state_fake())
        self.assertEqual(bootstrap._confirmations,{})
        db.resolve_bootstrap_candidate.assert_not_awaited()

    async def test_reply_binding_requires_target_topic_then_confirmation(self):
        db=db_fake(); state=state_fake()
        old=message(thread=TOPIC,user=987,text="Старое объявление")
        old.message_id=781
        incoming=message(thread=TOPIC,text=f"/bootstrap present {PID}",reply_to_message=old)
        await bootstrap.bootstrap_command(incoming,db,self.cfg,state,object())
        db.resolve_bootstrap_candidate.assert_not_awaited()
        token=next(iter(bootstrap._confirmations))
        self.assertEqual(bootstrap._confirmations[token]["ids"],[781])

    async def test_rebind_only_explicit_same_existing_anchor(self):
        db=db_fake(candidate(delivery_status="sent",bootstrap_resolution="present",tg_message_id=781))
        old=message(thread=TOPIC,user=987,text="Старое объявление")
        old.message_id=781
        incoming=message(thread=TOPIC,text=f"/bootstrap rebind {PID}",reply_to_message=old)
        bot=SimpleNamespace(id=987,edit_message_reply_markup=AsyncMock())
        await bootstrap.bootstrap_command(incoming,db,self.cfg,state_fake(),bot)
        bot.edit_message_reply_markup.assert_awaited_once()
        self.assertEqual(bot.edit_message_reply_markup.await_args.kwargs["message_id"],781)

    async def test_panel_button_routes_to_manual_list(self):
        db=db_fake()
        with patch.object(bootstrap,"send_bootstrap_list",new=AsyncMock()) as display:
            await panel.panel_action(callback(),PanelActionCallback(action="bootstrap"),db,self.cfg,object())
            display.assert_awaited_once()


if __name__=="__main__":
    unittest.main()
