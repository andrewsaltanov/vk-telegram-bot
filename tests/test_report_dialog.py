import unittest
import test_subscriber_features as fixture
from public_subscriber import submit_report, get_report_case, resolve_report_case, init_subscriber_features
from report_dialog import (save_prompt, get_prompt, list_events, get_event, create_question,
                           finish_question, answer_question, get_questions)


class ReportDialogTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixture.SubscriberTests.asyncSetUp
    asyncTearDown=fixture.SubscriberTests.asyncTearDown
    record=fixture.SubscriberTests.record
    async def test_descriptions_are_individual_and_contacts_not_exposed(self):
        token=await self.record()
        self.assertEqual(await submit_report(self.db,self.config,token,101,'other',description='Неверный адрес',contact=True),('new',1))
        self.assertEqual(await submit_report(self.db,self.config,token,102,'suspicious',description='Просит предоплату',contact=True),('aggregated',1))
        events=await list_events(self.db,1)
        self.assertEqual({e['description'] for e in events},{'Неверный адрес','Просит предоплату'})
        self.assertTrue(all(e['can_contact'] and 'reporter_id' not in e and 'reporter_key' not in e for e in events))
        self.assertEqual(await submit_report(self.db,self.config,token,101,'other',description='дубль',contact=True),('duplicate',1))
        self.assertEqual(len(await list_events(self.db,1)),2)

    async def test_question_and_answer_exact_routing_and_restart(self):
        token=await self.record()
        await submit_report(self.db,self.config,token,101,'other',description='Проблема',contact=True)
        event=(await list_events(self.db,1))[0]
        e=event['id']
        q=await create_question(self.db,e,999,-10055,77,'Какие детали?')
        self.assertEqual(q['reporter_id'],101)
        self.assertIsNone(await create_question(self.db,e,999,-10055,77,'Дубль'))
        await finish_question(self.db,q['id'],'sent',555)
        await init_subscriber_features(self.db)
        self.assertIsNone(await answer_question(self.db,102,555,'чужой ответ'))
        self.assertIsNone(await answer_question(self.db,101,556,'не тот вопрос'))
        self.assertEqual((await answer_question(self.db,101,555,'Уточнение'))['event_id'],e)
        self.assertIsNone(await answer_question(self.db,101,555,'дубль'))
        questions=await get_questions(self.db,e)
        self.assertEqual(questions[0]['answer'],'Уточнение')
        self.assertNotIn('reporter_id',questions[0])
        await resolve_report_case(self.db,1,'reviewed',999)
        self.assertFalse((await get_event(self.db,e))['can_contact'])
        self.assertIsNone(await create_question(self.db,e,999,-10055,78,'После закрытия'))

    async def test_anonymous_legacy_reports_not_contactable(self):
        token=await self.record()
        await submit_report(self.db,self.config,token,101,'outdated')
        event=(await list_events(self.db,1))[0]
        self.assertFalse(event['can_contact'])
        self.assertIsNone(await create_question(self.db,event['id'],999,-10055,77,'Вопрос'))

    async def test_prompt_bound_to_chat_user_and_message(self):
        await save_prompt(self.db,101,55,101,'description',{'token':'token','reason':'other'})
        self.assertIsNone(await get_prompt(self.db,101,55,102))
        self.assertIsNone(await get_prompt(self.db,101,56,101))
        self.assertIsNone(await get_prompt(self.db,102,55,101))
        self.assertEqual((await get_prompt(self.db,101,55,101))['kind'],'description')

    async def test_complete_handler_dialogue_and_privacy(self):
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock
        from handlers.subscriber_reports import (subscriber_report_callback,report_reply,ReportReply,report_dialog_callback)
        token=await self.record()
        self.config.GROUP_ID=-10055
        self.config.ADMIN_IDS=[999]
        self.db.get_community=AsyncMock(return_value={'channel_id':fixture.CID,'published_topic_id':22,'suggested_topic_id':23})
        reporter=NS(id=101)
        admin=NS(id=999)
        def msg(chat_id,uid,text=None,reply=None,thread=None):
            return NS(chat=NS(id=chat_id,type='private' if chat_id>0 else 'supergroup'),from_user=uid,
                      message_id=100,reply_to_message=NS(message_id=reply) if reply else None,text=text,message_thread_id=thread,
                      answer=AsyncMock(return_value=NS(message_id=55)),reply=AsyncMock(return_value=NS(message_id=77)),edit_reply_markup=AsyncMock())
        start=msg(101,reporter)
        cb=NS(message=start,from_user=reporter,data=f'subrep:{token}:suspicious',answer=AsyncMock())
        await subscriber_report_callback(cb,self.bot,self.db,self.config)
        self.assertIsNone(await get_report_case(self.db,1))
        self.assertIn('Опишите',start.answer.await_args.args[0])
        description=msg(101,reporter,'Требует предоплату <script>',55)
        match=await ReportReply()(description,self.db,self.config)
        self.assertTrue(match)
        await report_reply(description,self.bot,self.db,self.config,**match)
        event=(await list_events(self.db,1))[0]
        alert=self.bot.send_message.await_args.kwargs
        self.assertEqual(alert['chat_id'],-10055)
        self.assertEqual(alert['message_thread_id'],22)
        self.assertIn('Требует предоплату <script>',alert['text'])
        self.assertIsNone(alert['parse_mode'])
        self.assertNotIn('101',alert['text'])
        bad=NS(message=msg(-10055,NS(id=555),thread=22),from_user=NS(id=555),data=f"subdlg:ask:{event['id']}:0",answer=AsyncMock())
        await report_dialog_callback(bad,self.db,self.config)
        bad.message.reply.assert_not_awaited()
        good=NS(message=msg(-10055,admin,thread=22),from_user=admin,data=f"subdlg:ask:{event['id']}:0",answer=AsyncMock())
        await report_dialog_callback(good,self.db,self.config)
        question=msg(-10055,admin,'Куда просят отправить деньги?',77,22)
        match=await ReportReply()(question,self.db,self.config)
        self.assertTrue(match)
        self.bot.send_message.return_value=NS(message_id=500)
        await report_reply(question,self.bot,self.db,self.config,**match)
        self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'],101)
        response=msg(101,reporter,'На личный счёт',500)
        wrong=msg(102,NS(id=102),'Чужой ответ',500)
        self.assertFalse(await ReportReply()(wrong,self.db,self.config))
        match=await ReportReply()(response,self.db,self.config)
        await report_reply(response,self.bot,self.db,self.config,**match)
        self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'],-10055)
        self.assertEqual(self.bot.send_message.await_args.kwargs['message_thread_id'],22)
        self.assertIn('На личный счёт',self.bot.send_message.await_args.kwargs['text'])
        self.assertFalse(await ReportReply()(response,self.db,self.config))
        history=NS(message=msg(-10055,admin,thread=22),from_user=admin,data=f"subdlg:view:{event['id']}:1",answer=AsyncMock())
        await report_dialog_callback(history,self.db,self.config)
        self.assertIn('Куда просят',history.message.reply.await_args_list[0].args[0])
        self.assertIn('На личный счёт',history.message.reply.await_args_list[1].args[0])
