
"""Deterministic, previewable scheduling plans (pure calculations, no APIs)."""
from datetime import datetime, timedelta, time as wall_time
import hashlib
import json
import time
from database import ScheduleConflict

PLAN_TTL=180
MAX_CHANGES=60
HORIZON_DAYS=60
ACTIVE=("pending","processing","sending","uncertain")
ELIGIBLE=("pending","approved")


def defaults(config):
    return {"start_min":getattr(config,"PUBLISH_START_MIN",480),
            "end_min":getattr(config,"PUBLISH_END_MIN",1380),
            "interval_min":getattr(config,"PUBLISH_INTERVAL_MIN",60)}


def validate_policy(policy):
    start,end,interval=(policy[k] for k in ("start_min","end_min","interval_min"))
    if not all(type(v) is int for v in (start,end,interval)) or not (0<=start<end<=1439 and 15<=interval<=1440):
        raise ScheduleConflict("Некорректное окно публикаций или интервал (15–1440 минут).")
    return dict(policy)


def inside_window(timestamp,policy,tz):
    dt=datetime.fromtimestamp(timestamp,tz)
    minute=dt.hour*60+dt.minute
    return policy["start_min"]<=minute<=policy["end_min"] and (
        minute<policy["end_min"] or dt.second==0
    )


def conflicts(timestamp,occupied,policy):
    gap=policy["interval_min"]*60
    return any(abs(timestamp-other)<gap for other in occupied)


def next_slot(earliest,occupied,policy,tz):
    """Grid anchored to each local day's start, endpoints inclusive."""
    first_date=datetime.fromtimestamp(earliest,tz).date()
    for day in range(HORIZON_DAYS):
        date=first_date+timedelta(days=day)
        for minute in range(policy["start_min"],policy["end_min"]+1,policy["interval_min"]):
            dt=datetime.combine(date,wall_time(minute//60,minute%60),tzinfo=tz)
            stamp=int(dt.timestamp())
            # Reject nonexistent local times during DST changes.
            if datetime.fromtimestamp(stamp,tz).replace(tzinfo=None)!=dt.replace(tzinfo=None):
                continue
            if stamp>=earliest and not conflicts(stamp,occupied,policy):
                return stamp
    raise ScheduleConflict("В ближайшие 60 дней нет свободного слота.")


def state_hash(state):
    normalized={"policy":state["policy"],"records":[
        {k:r.get(k) for k in ("id","post_id","channel_id","schedule_time","status","content_json","source_deleted","is_suggested")}
        for r in state["records"]
    ],"posts":[{k:p.get(k) for k in
       ("id","channel_id","source_deleted","delivery_status","moderation_status","moderation_until","moderated_at","moderator_id","content_json","override_text","schedule_statuses")}
       for p in state["posts"]]}
    return hashlib.sha256(json.dumps(normalized,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def build_plan(state,config,channel_id,action,*,post_ids=None,record_ids=None,target_time=None,earliest=None,override=False,created_at=None):
    if action not in ("next","bulk","manual","urgent","move","swap","compact"):
        raise ScheduleConflict("Неизвестное действие.")
    now=int(time.time()) if created_at is None else int(created_at)
    post_ids=list(dict.fromkeys(post_ids or []))
    record_ids=list(dict.fromkeys(record_ids or []))
    target_time=int(target_time) if target_time is not None else None
    earliest=max(now+1,int(earliest)) if earliest is not None else now+1
    policy=validate_policy(state["policy"])
    tz=config.tz
    records={r["id"]:r for r in state["records"]}
    posts={p["id"]:p for p in state["posts"]}
    changes=[]
    # Pending records that are past due, currently sending, or uncertain must
    # never be moved. Recently sent records also reserve their actual slot.
    mutable={r["id"]:r for r in records.values()
             if r["status"]=="pending" and r["schedule_time"]>now and not r.get("source_deleted")}
    fixed=[r["schedule_time"] for r in records.values() if r["id"] not in mutable]

    def get_existing(record_id):
        r=mutable.get(record_id)
        if not r:
            raise ScheduleConflict("Запись уже выполняется, удалена или недоступна для перемещения.")
        return r

    def get_new(post_id,allow_existing=False):
        p=posts.get(post_id)
        if not p or p.get("channel_id")!=channel_id or p.get("source_deleted") or p.get("delivery_status")!="sent":
            raise ScheduleConflict("Объявление удалено, недоставлено или не относится к каналу.")
        statuses=set((p.get("schedule_statuses") or "").split(","))
        if statuses.intersection({"processing","sending","uncertain","sent","failed"}):
            raise ScheduleConflict("Объявление уже публиковалось, отправляется или требует ручной проверки.")
        old=[r for r in records.values() if r["post_id"]==post_id and r["status"]=="pending"]
        if old:
            if len(old)!=1 or not allow_existing:
                raise ScheduleConflict("Объявление уже находится в очереди.")
            return get_existing(old[0]["id"])
        if p.get("moderation_status") not in ELIGIBLE:
            raise ScheduleConflict("Объявление не подходит для планирования; сначала измените статус модерации.")
        return None

    def add(post_id,old,new_time):
        if old and old["schedule_time"]==new_time:
            return
        changes.append({"post_id":post_id,"old_record_id":old["id"] if old else None,
                        "old_time":old["schedule_time"] if old else None,"new_time":new_time})
        if len(changes)>MAX_CHANGES:
            raise ScheduleConflict("Слишком большая операция; сократите выборку.")

    if action in ("next","bulk"):
        if not post_ids or (action=="next" and len(post_ids)!=1):
            raise ScheduleConflict("Выберите объявления для очереди.")
        occupied=[r["schedule_time"] for r in records.values()]
        cursor=earliest
        for pid in post_ids:
            get_new(pid)
            slot=next_slot(cursor,occupied,policy,tz)
            add(pid,None,slot)
            occupied.append(slot)
            cursor=slot+policy["interval_min"]*60
    elif action in ("manual","move","urgent"):
        if target_time is None or target_time<=now:
            raise ScheduleConflict("Время уже прошло.")
        if not override and not inside_window(target_time,policy,tz):
            raise ScheduleConflict("Время вне окна публикаций. Нужна явная подтверждённая ручная вставка.")
        if action=="move":
            if len(record_ids)!=1:
                raise ScheduleConflict("Выберите одну публикацию для перемещения.")
            old=get_existing(record_ids[0]);pid=old["post_id"]
        else:
            if len(post_ids)!=1:
                raise ScheduleConflict("Выберите одно объявление.")
            pid=post_ids[0];old=get_new(pid,allow_existing=True)
        other=[r for r in records.values() if not old or r["id"]!=old["id"]]
        if action!="urgent":
            if conflicts(target_time,[r["schedule_time"] for r in other],policy):
                raise ScheduleConflict("Интервал публикации занят; выберите свободное время.")
            add(pid,old,target_time)
        else:
            if conflicts(target_time,fixed,policy):
                raise ScheduleConflict("Слот занят выполняющейся, недавней или неопределённой отправкой; перемещать её нельзя.")
            add(pid,old,target_time)
            occupied=fixed+[target_time]
            changed_times=[target_time]
            for r in sorted(other,key=lambda x:(x["schedule_time"],x["id"])):
                if r["id"] not in mutable:
                    continue
                stamp=r["schedule_time"]
                if conflicts(stamp,changed_times,policy):
                    stamp=next_slot(max(stamp,target_time+policy["interval_min"]*60),occupied,policy,tz)
                    add(r["post_id"],r,stamp)
                    changed_times.append(stamp)
                occupied.append(stamp)
    elif action=="swap":
        if len(record_ids)!=2:
            raise ScheduleConflict("Выберите две публикации для обмена.")
        a,b=map(get_existing,record_ids)
        if a["post_id"]==b["post_id"] or a["schedule_time"]==b["schedule_time"]:
            raise ScheduleConflict("Выбранные публикации не имеют разных слотов.")
        add(a["post_id"],a,b["schedule_time"])
        add(b["post_id"],b,a["schedule_time"])
    elif action=="compact":
        occupied=fixed+[r["schedule_time"] for r in mutable.values() if r["schedule_time"]<earliest]
        for r in sorted(mutable.values(),key=lambda x:(x["schedule_time"],x["id"])):
            if r["schedule_time"]<earliest:
                continue
            candidate=next_slot(earliest,occupied,policy,tz)
            stamp=min(candidate,r["schedule_time"])
            add(r["post_id"],r,stamp)
            occupied.append(stamp)

    if not changes:
        raise ScheduleConflict("Нет изменений для подтверждения.")
    # Validate all changed times against retained reservations, including
    # legacy records outside the current grid. Existing conflicting slots are
    # left unchanged; swapping their payloads does not introduce new conflicts.
    if action!="swap":
        changed_old={x["old_record_id"] for x in changes if x["old_record_id"]}
        occupied=[r["schedule_time"] for r in records.values() if r["id"] not in changed_old]
        for x in changes:
            if conflicts(x["new_time"],occupied,policy):
                raise ScheduleConflict("Подтверждённое расписание создало бы пересечение интервалов.")
            occupied.append(x["new_time"])
    return {"channel_id":channel_id,"action":action,"post_ids":post_ids,"record_ids":record_ids,
            "target_time":target_time,"earliest":earliest,"override":bool(override),
            "created_at":now,"expires_at":min(now+PLAN_TTL,min(c["new_time"] for c in changes)-1),"fingerprint":state_hash(state),
            "changes":changes,"policy":policy}
