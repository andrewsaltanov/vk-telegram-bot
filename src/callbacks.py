"""
Typed CallbackData classes for all inline keyboard callbacks.
Centralises callback data structure so keyboards and handlers share the same types.
"""
from aiogram.filters.callback_data import CallbackData


class ScheduleCallback(CallbackData, prefix="sched"):
    post_db_id: int
    option: str  # minutes as string (e.g. "0", "30") or "custom"


class ManualDoneCallback(CallbackData, prefix="manual_done"):
    post_db_id: int


class ManualInfoCallback(CallbackData, prefix="manual_info"):
    post_db_id: int
    unix_ts: int


class SchedInfoCallback(CallbackData, prefix="sched_info"):
    post_db_id: int
    unix_ts: int


class CancelSchedCallback(CallbackData, prefix="cancel_sched"):
    record_id: int


class DelChannelCallback(CallbackData, prefix="del_channel"):
    record_id: int


class RescheduleCallback(CallbackData, prefix="reschedule"):
    post_db_id: int
    record_id: int


class RetryPublishCallback(CallbackData, prefix="retry_pub"):
    record_id: int


class CancelCustomTimeCallback(CallbackData, prefix="cancel_custom"):
    post_db_id: int


class UndoManualCallback(CallbackData, prefix="undo_manual"):
    post_db_id: int


class PreviewCallback(CallbackData, prefix="ad_preview"):
    post_db_id: int


class EditDraftCallback(CallbackData, prefix="ad_edit"):
    post_db_id: int


class ResetDraftCallback(CallbackData, prefix="ad_reset"):
    post_db_id: int


class CalendarCallback(CallbackData, prefix="ad_calendar"):
    post_db_id: int


class ModerationCallback(CallbackData, prefix="mod"):
    post_db_id: int
    action: str


class BoardViewCallback(CallbackData, prefix="board"):
    community_id: int
    day: int
    page: int


class BoardActionCallback(CallbackData, prefix="ba"):
    community_id: int
    action: str


class QueueActionCallback(CallbackData, prefix="qa"):
    record_id: int
    action: str


class SwapCallback(CallbackData, prefix="swap"):
    first_record_id: int
    second_record_id: int


class PlanCallback(CallbackData, prefix="plan"):
    token: str
    action: str


class ModerationListCallback(CallbackData, prefix="ml"):
    community_id: int
    status: str
    page: int


class BatchToggleCallback(CallbackData, prefix="bt"):
    community_id: int
    post_db_id: int
    page: int
    status: str = "pending"


class BatchActionCallback(CallbackData, prefix="batch"):
    community_id: int
    action: str


class ChannelPolicyCallback(CallbackData, prefix="policy"):
    community_id: int
    action: str


class PanelActionCallback(CallbackData, prefix="panel"):
    action: str


class PanelSelectCallback(CallbackData, prefix="psel"):
    action: str
    page: int


class PanelCommunityCallback(CallbackData, prefix="pcom"):
    action: str
    community_id: int


class BootstrapListCallback(CallbackData,prefix="boot_list"):
    status: str
    page: int


class BootstrapCandidateCallback(CallbackData,prefix="boot_post"):
    post_db_id: int
    action: str


class BootstrapConfirmCallback(CallbackData,prefix="boot_confirm"):
    token: str
    action: str


class ReviewHubCallback(CallbackData, prefix="hub"):
    section: str
    action: str
    record_id: int = 0
    page: int = 0


class DeleteConfirmCallback(CallbackData, prefix="del_confirm"):
    record_id: int
    alert_id: int
