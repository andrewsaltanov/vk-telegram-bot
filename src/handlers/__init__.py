"""
Telegram bot handlers, split by responsibility:
schedule.py — scheduling FSM, reschedule, cancel, autoqueue
manual.py    — manual-placement badges, channel-message deletion
admin.py     — status/queue/mute/help commands
comments.py  — completes pending channel-comment continuations for long suggested posts

Aggregated here into a single `router` for main.py.
"""
from aiogram import Router

from . import admin, bootstrap, comments, editor, manual, moderator, panel, review_hub, schedule, subscriber_reports

router = Router()
router.include_router(panel.router)
router.include_router(review_hub.router)
router.include_router(subscriber_reports.router)
router.include_router(bootstrap.router)
router.include_router(editor.router)
router.include_router(moderator.router)
router.include_router(schedule.router)
router.include_router(manual.router)
router.include_router(admin.router)
router.include_router(comments.router)
