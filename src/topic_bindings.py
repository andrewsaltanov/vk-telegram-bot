
"""Read-only preflight and explicit, fail-closed existing-forum binding rules."""
import sqlite3
from contextlib import closing
from pathlib import Path


class TopicBindingError(RuntimeError):
    """Startup must halt before Telegram polling/schedule delivery."""


TOPIC_FIELDS=("published_topic_id","suggested_topic_id")
WATERMARK_FIELDS=("last_post_id","last_suggest_id")
ACTIVE_SCHEDULE=("pending","processing","sending","uncertain")


def _positive_id(value):
    return type(value) is int and value>1


def _negative_id(value):
    return type(value) is int and value<0


def plan_bindings(config,rows,stored_group_id,active_counts=None,pending_posts=None):
    """Calculate changes without mutating mappings, watermarks or Telegram."""
    active_counts=active_counts or {}
    pending_posts=pending_posts or []
    errors=[]
    group_id=config.GROUP_ID
    allow_new=bool(getattr(config,"ALLOW_NEW_TOPIC_BINDINGS",False))
    allow_rebind=bool(getattr(config,"ALLOW_CHANNEL_REBIND",False))
    asserted=getattr(config,"LEGACY_FORUM_GROUP_ID",None)
    if not _negative_id(group_id):
        errors.append("GROUP_ID должен быть ID существующей Telegram-супергруппы.")
    current={r["vk_id"]:dict(r) for r in rows}
    configured={}
    seen_topics={}
    proposed=[]
    if not config.COMMUNITIES:
        errors.append("В communities.json нет сообществ; запуск остановлен.")
    if stored_group_id is not None and stored_group_id!=group_id:
        errors.append(f"База привязана к GROUP_ID={stored_group_id}, конфиг задаёт {group_id}. Восстановите правильную базу/группу; автоматическая смена запрещена.")
    if asserted is not None and asserted!=group_id:
        errors.append("LEGACY_FORUM_GROUP_ID не совпадает с GROUP_ID.")
    if stored_group_id is None and current and asserted!=group_id:
        errors.append("В старой БД нет подтверждённого GROUP_ID. Проверьте происхождение базы и все topic ID в Telegram, затем явно задайте LEGACY_FORUM_GROUP_ID равным GROUP_ID. Не угадывайте ID.")
    for comm in config.COMMUNITIES:
        cid=comm.group_id
        if not _positive_id(cid) or cid in configured:
            errors.append(f"Повторный или некорректный VK group_id={cid}.")
            continue
        configured[cid]=comm
        old=current.get(cid)
        candidate={"vk_id":cid,"channel_id":comm.channel_id}
        if not _negative_id(comm.channel_id):
            errors.append(f"VK {cid}: некорректный Telegram channel_id.")
        if old is None and not allow_new:
            errors.append(f"VK {cid}: отсутствует строка сообщества в БД. Восстановите актуальную БД; создание топиков запрещено.")
        for field in TOPIC_FIELDS:
            old_value=old.get(field) if old else None
            supplied=getattr(comm,field,None)
            if _positive_id(old_value):
                if supplied is not None and supplied!=old_value:
                    errors.append(f"VK {cid}: {field}={old_value} в БД, в конфиге {supplied}; существующую привязку менять запрещено.")
                value=old_value
            elif allow_new and _positive_id(supplied):
                value=supplied
            else:
                value=None
                errors.append(f"VK {cid}: отсутствует корректный {field}. Восстановите БД или явно укажите существующий ID в communities.json и ALLOW_NEW_TOPIC_BINDINGS=true.")
            candidate[field]=value
            if value is not None:
                if value in seen_topics:
                    errors.append(f"Topic ID {value} повторяется у VK {cid} и VK {seen_topics[value]}; привязки должны быть однозначны.")
                seen_topics[value]=cid
        if old and old.get("channel_id")!=comm.channel_id:
            if not allow_rebind:
                errors.append(f"VK {cid}: channel_id БД={old.get('channel_id')} != конфиг={comm.channel_id}. Проверьте каналы, используйте правильный конфиг или явно разрешите ALLOW_CHANNEL_REBIND=true.")
            elif active_counts.get(cid,0):
                errors.append(f"VK {cid}: смена канала запрещена, есть {active_counts[cid]} активных/неопределённых публикаций. Сначала разрешите их вручную.")
        if old and any(type(old.get(f)) is not int or old[f]<0 for f in WATERMARK_FIELDS):
            errors.append(f"VK {cid}: повреждены водяные отметки истории; восстановите актуальную БД.")
        candidate.update({f:old.get(f,0) if old else 0 for f in WATERMARK_FIELDS})
        candidate["name"]=old["name"] if old else comm.name
        candidate["screen_name"]=old.get("screen_name","") if old else str(cid)
        proposed.append(candidate)
    missing_config=sorted(set(current)-set(configured))
    if missing_config:
        errors.append(f"Лишние VK в БД без конфигурации: {missing_config}. Сверьте полный набор сообществ/активные очереди; запуск остановлен.")
    proposed_by_id={r["vk_id"]:r for r in proposed}
    for item in pending_posts:
        row=proposed_by_id.get(item["community_id"])
        if item.get("kind")=="schedule":
            if not row or item.get("channel_id")!=row["channel_id"]:
                errors.append(f"Активная публикация #{item['id']} назначена другому каналу (ID={item.get('channel_id')}). Автоматически переназначать или публиковать её запрещено.")
            continue
        field="published_topic_id" if item["post_type"]=="published" else "suggested_topic_id"
        if not row or item.get("tg_topic_id")!=row.get(field):
            errors.append(f"Входящая запись #{item['id']} ожидает иной topic ID. Нельзя автоматически перенести или повторить; разрешите вручную на исходном экземпляре.")
    if errors:
        raise TopicBindingError("\n".join(errors))
    return {"group_id":group_id,"stored_group_id":stored_group_id,"original":current,"proposed":proposed}


def _table(conn,name):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def read_db_metadata(path,*,immutable=True):
    """Read only binding metadata; no payload text, tokens or Telegram API.

    For a live nonempty WAL, immutable mode is unsafe (it ignores the WAL), so
    the offline script explicitly refuses and asks for a clean snapshot.
    The startup preflight can read the WAL with ordinary SQLite read-only mode.
    """
    path=Path(path).resolve()
    if not path.exists():
        return [],None,{},[]
    wal=Path(str(path)+"-wal")
    if immutable and wal.exists() and wal.stat().st_size:
        raise TopicBindingError("У БД непустой WAL. Остановите старый экземпляр и сделайте согласованную SQLite-копию; не проверяйте только основной файл.")
    uri=path.as_uri()+"?mode=ro"+("&immutable=1" if immutable else "")
    with closing(sqlite3.connect(uri,uri=True)) as conn:
        conn.row_factory=sqlite3.Row
        if conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise TopicBindingError("SQLite quick_check не прошёл; восстановите корректную копию БД.")
        if not _table(conn,"communities"):
            raise TopicBindingError("В существующем файле БД нет таблицы communities; восстановите правильный файл.")
        rows=[dict(r) for r in conn.execute(
            "SELECT vk_id,name,screen_name,channel_id,published_topic_id,suggested_topic_id,last_post_id,last_suggest_id FROM communities ORDER BY vk_id"
        )]
        group=None
        if _table(conn,"forum_binding"):
            r=conn.execute("SELECT group_id FROM forum_binding WHERE id=1").fetchone()
            group=r[0] if r else None
        active={}
        pending=[]
        if _table(conn,"scheduled_channel_posts") and _table(conn,"posts"):
            active=dict(conn.execute(
                """SELECT p.community_id,COUNT(*) FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id
                   WHERE s.status IN ('pending','processing','sending','uncertain') GROUP BY p.community_id"""
            ))
            pending.extend(dict(r) for r in conn.execute(
                """SELECT 'schedule' AS kind,s.id,p.community_id,s.channel_id FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id
                   WHERE s.status IN ('pending','processing','sending','uncertain')"""
            ))
        if _table(conn,"posts"):
            columns={r["name"] for r in conn.execute("PRAGMA table_info(posts)")}
            if "delivery_status" in columns:
                query="SELECT id,community_id,post_type,tg_topic_id FROM posts WHERE delivery_status IN ('pending','sending')"
                if "source_deleted" in columns:
                    query+=" AND source_deleted=0"
                pending.extend(dict(r) for r in conn.execute(query))
    return rows,group,active,pending


def preflight_database(config,path,*,immutable=True):
    rows,group,active,pending=read_db_metadata(path,immutable=immutable)
    return plan_bindings(config,rows,group,active,pending)
