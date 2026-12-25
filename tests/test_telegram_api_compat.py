"""Offline regression for modern Telegram channel metadata decoding."""
import json
import unittest

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import GetChat
from aiogram.types import ReactionTypePaid, ReactionTypeEmoji, ReactionTypeCustomEmoji


class TelegramMetadataCompatibility(unittest.IsolatedAsyncioTestCase):
    async def test_getchat_decodes_modern_channel_paid_reaction(self):
        # Full synthetic Bot API response, not from a live channel. aiogram
        # 3.7.0 rejects the `paid` variant in available_reactions, stopping
        # forum/channel preflight before any worker can launch.
        session=AiohttpSession()
        bot=Bot('123456:fake-test-token',session=session)
        try:
            raw=json.dumps({'ok':True,'result':{
                'id':-1001234567890,'type':'channel','title':'Example channel',
                'accent_color_id':1,'max_reaction_count':3,
                'accepted_gift_types':{
                    'unlimited_gifts':False,'limited_gifts':False,'unique_gifts':False,
                    'premium_subscription':False,'gifts_from_channels':False,
                },
                'available_reactions':[
                    {'type':'paid'}, {'type':'emoji','emoji':'👍'},
                    {'type':'custom_emoji','custom_emoji_id':'123456'},
                ],
            }})
            response=session.check_response(bot=bot,method=GetChat(chat_id=-1001234567890),status_code=200,content=raw)
            self.assertTrue(response.ok)
            channel=response.result
            self.assertEqual(channel.id,-1001234567890)
            self.assertEqual(channel.type,'channel')
            self.assertIsInstance(channel.available_reactions[0],ReactionTypePaid)
            self.assertIsInstance(channel.available_reactions[1],ReactionTypeEmoji)
            self.assertIsInstance(channel.available_reactions[2],ReactionTypeCustomEmoji)
        finally:
            await bot.session.close()


if __name__=='__main__':
    unittest.main()
