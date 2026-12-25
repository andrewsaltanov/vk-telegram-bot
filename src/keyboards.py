from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

from callbacks import (
    CalendarCallback,
    ModerationCallback,
    EditDraftCallback,
    PreviewCallback,
    ResetDraftCallback,
    CancelCustomTimeCallback,
    CancelSchedCallback,
    DelChannelCallback,
    ManualDoneCallback,
    ManualInfoCallback,
    RescheduleCallback,
    RetryPublishCallback,
    ScheduleCallback,
    SchedInfoCallback,
    UndoManualCallback,
)

# Schedule options: (label, minutes)
SCHEDULE_OPTIONS = [
    ("30 мин",     30),
    ("1 ч",        60),
    ("1.5 ч",      90),
    ("2 ч",        120),
    ("2.5 ч",      150),
    ("3 ч",        180),
    ("3.5 ч",      210),
    ("4 ч",        240),
    ("4.5 ч",      270),
    ("5 ч",        300),
]


def _schedule_rows(builder: InlineKeyboardBuilder, post_db_id: int) -> None:
    """Low-clutter moderation actions; old callback values remain accepted."""
    for row in (
        (
            ("✅ В очередь", ScheduleCallback(post_db_id=post_db_id, option="next")),
            ("⚡ Сейчас", ScheduleCallback(post_db_id=post_db_id, option="0")),
        ),
        (
            ("📅 Выбрать время", CalendarCallback(post_db_id=post_db_id)),
            ("✏️ Редактировать", PreviewCallback(post_db_id=post_db_id)),
        ),
        (
            ("⏭ Пропустить", ModerationCallback(post_db_id=post_db_id, action="skip")),
            ("❌ Отклонить", ModerationCallback(post_db_id=post_db_id, action="reject")),
        ),
    ):
        builder.row(*(InlineKeyboardButton(text=label, callback_data=data.pack()) for label, data in row))


def get_moderation_badge(post_db_id: int, status: str) -> InlineKeyboardMarkup:
    labels = {"skip": "⏭ Пропущен", "reject": "❌ Отклонён", "defer": "⏳ Отложен"}
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=labels.get(status, "Статус") + " • История",
            callback_data=ModerationCallback(post_db_id=post_db_id, action="history").pack(),
        ),
        InlineKeyboardButton(
            text="↩️ Вернуть",
            callback_data=ModerationCallback(post_db_id=post_db_id, action="restore").pack(),
        ),
    )
    return builder.as_markup()

def get_schedule_keyboard(post_db_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    _schedule_rows(builder, post_db_id)
    return builder.as_markup()


def get_manual_post_keyboard(post_db_id: int) -> InlineKeyboardMarkup:
    """Клавиатура расписания + кнопка 'Размещён вручную' для oversized-постов."""
    builder = InlineKeyboardBuilder()
    _schedule_rows(builder, post_db_id)
    builder.row(
        InlineKeyboardButton(
            text="🔲 Размещён вручную",
            callback_data=ManualDoneCallback(post_db_id=post_db_id).pack(),
        )
    )
    return builder.as_markup()


def get_manually_placed_badge(
    post_db_id: int, unix_ts: int, timezone: str = "Europe/Moscow"
) -> InlineKeyboardMarkup:
    """Бейдж ручного размещения; при нажатии показывает алерт с датой. Кнопка
    отмены на случай случайного нажатия «Размещён вручную»."""
    dt = datetime.fromtimestamp(unix_ts, tz=ZoneInfo(timezone))
    time_str = dt.strftime("%d.%m %H:%M")
    builder = InlineKeyboardBuilder()
    builder.button(
        text=f"✅ Размещён вручную {time_str}",
        callback_data=ManualInfoCallback(post_db_id=post_db_id, unix_ts=unix_ts).pack(),
    )
    builder.button(
        text="↩️ Отменить",
        callback_data=UndoManualCallback(post_db_id=post_db_id).pack(),
    )
    builder.adjust(1)
    return builder.as_markup()


def get_scheduled_badge(
    post_db_id: int,
    unix_ts: int,
    timezone: str = "Europe/Moscow",
    record_id: int | None = None,
) -> InlineKeyboardMarkup:
    """Бейдж запланированной публикации; опционально — кнопка отмены."""
    dt = datetime.fromtimestamp(unix_ts, tz=ZoneInfo(timezone))
    time_str = dt.strftime("%d.%m %H:%M")
    builder = InlineKeyboardBuilder()
    builder.button(
        text=f"✅ Запланировано на {time_str}",
        callback_data=SchedInfoCallback(post_db_id=post_db_id, unix_ts=unix_ts).pack(),
    )
    if record_id is not None:
        builder.button(
            text="❌ Отменить публикацию",
            callback_data=CancelSchedCallback(record_id=record_id).pack(),
        )
        builder.button(
            text="✏️ Редактировать",
            callback_data=PreviewCallback(post_db_id=post_db_id).pack(),
        )
        builder.button(
            text="⚡ Сейчас",
            callback_data=ScheduleCallback(post_db_id=post_db_id, option="0").pack(),
        )
        builder.button(
            text="📅 Перенести",
            callback_data=RescheduleCallback(
                post_db_id=post_db_id, record_id=record_id
            ).pack(),
        )
        builder.adjust(1)
    return builder.as_markup()


def get_failed_publish_keyboard(record_id: int) -> InlineKeyboardMarkup:
    """Клавиатура для неудачной публикации по расписанию — кнопка повтора."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🔁 Повторить",
        callback_data=RetryPublishCallback(record_id=record_id).pack(),
    )
    return builder.as_markup()


def get_custom_time_cancel_keyboard(post_db_id: int) -> InlineKeyboardMarkup:
    """Кнопка отмены под промптом ввода кастомного времени."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text="❌ Отмена",
        callback_data=CancelCustomTimeCallback(post_db_id=post_db_id).pack(),
    )
    return builder.as_markup()


def get_published_notification_keyboard(record_id: int) -> InlineKeyboardMarkup:
    """Клавиатура уведомления о публикации с кнопкой удаления из канала."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🗑 Удалить из канала",
        callback_data=DelChannelCallback(record_id=record_id).pack(),
    )
    return builder.as_markup()


def get_preview_keyboard(post_db_id: int, edited: bool) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="✏️ Редактировать текст",
            callback_data=EditDraftCallback(post_db_id=post_db_id).pack(),
        ),
    )
    if edited:
        builder.row(
            InlineKeyboardButton(
                text="↩️ Восстановить оригинал VK",
                callback_data=ResetDraftCallback(post_db_id=post_db_id).pack(),
            ),
        )
    builder.row(
        InlineKeyboardButton(
            text="📅 Выбрать свободный слот",
            callback_data=CalendarCallback(post_db_id=post_db_id).pack(),
        ),
    )
    return builder.as_markup()


def get_calendar_keyboard(
    post_db_id: int, slots: list[datetime], *, token: str | None = None
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for slot in slots:
        builder.button(
            text=slot.strftime("%d.%m %H:%M"),
            callback_data=ScheduleCallback(
                post_db_id=post_db_id, option=f"p{token}_{int(slot.timestamp())}" if token else f"at{int(slot.timestamp())}"
            ).pack(),
        )
    builder.adjust(2)
    builder.row(
        InlineKeyboardButton(
            text="🕐 Своё время",
            callback_data=ScheduleCallback(post_db_id=post_db_id, option=f"p{token}_custom" if token else "custom").pack(),
        )
    )
    if token:
        builder.row(InlineKeyboardButton(text="❌ Закрыть", callback_data=ScheduleCallback(post_db_id=post_db_id,option=f"p{token}_cancel").pack()))
    return builder.as_markup()
