"""In-process health timestamps for each configured VK community."""
import time

_STATE = {}


def note(group_id: int, stream: str, ok: bool, state: str | None = None):
    entry = _STATE.setdefault(group_id, {})
    entry[f"{stream}_{'ok' if ok else 'error'}_at"] = int(time.time())
    if stream == "long_poll":
        entry["long_poll_state"] = state or ("connected" if ok else "reconnecting")


def get_status(group_id: int) -> dict:
    return dict(_STATE.get(group_id, {}))
