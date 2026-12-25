"""Private report dialogue. Only the delivery path reads a reporter's chat ID."""
import json
import time
import hashlib
import hmac

import aiosqlite
from public_subscriber import _row

PROMPT_TTL=86400
MAX_TEXT=1500
MAX_QUESTIONS=10


async def save_prompt(db,chat_id,message_id,user_id,kind,payload):
    async with aiosqlite.connect(db.db_path,timeout=10) as c:
        await c.execute('DELETE FROM subscriber_report_prompts WHERE created_at<?',(int(time.time())-PROMPT_TTL,))
        await c.execute('INSERT OR IGNORE INTO subscriber_report_prompts VALUES(?,?,?,?,?,?)',
                        (chat_id,message_id,user_id,kind,json.dumps(payload),int(time.time())))
        await c.commit()


async def get_prompt(db,chat_id,message_id,user_id):
    async with aiosqlite.connect(db.db_path,timeout=10) as c:
        c.row_factory=aiosqlite.Row
        row=await _row(c,'SELECT kind,payload FROM subscriber_report_prompts WHERE chat_id=? AND message_id=? AND user_id=? AND created_at>=?',
                       (chat_id,message_id,user_id,int(time.time())-PROMPT_TTL))
    if row:
        row['payload']=json.loads(row['payload'])
    return row


async def clear_prompt(db,chat_id,message_id,user_id):
    async with aiosqlite.connect(db.db_path,timeout=10) as c:
        await c.execute('DELETE FROM subscriber_report_prompts WHERE chat_id=? AND message_id=? AND user_id=?',(chat_id,message_id,user_id))
        await c.commit()


_EVENT='''SELECT e.id,e.case_id,e.reason,e.created_at,COALESCE(d.description,'') AS description,
    (d.reporter_id IS NOT NULL AND c.status='open') AS can_contact,c.status,
    s.channel_id,s.channel_message_id,p.community_id,p.tg_topic_id,p.tg_message_id
    FROM subscriber_report_events e JOIN subscriber_report_cases c ON c.id=e.case_id
    JOIN scheduled_channel_posts s ON s.id=c.id JOIN posts p ON p.id=s.post_id
    LEFT JOIN subscriber_report_details d ON d.event_id=e.id'''


async def list_events(db,case_id,limit=10,offset=0):
    async with aiosqlite.connect(db.db_path,timeout=10) as c:
        c.row_factory=aiosqlite.Row
        async with c.execute(_EVENT+' WHERE e.case_id=? ORDER BY e.id LIMIT ? OFFSET ?',
                             (case_id,max(1,min(30,limit)),max(0,offset))) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_event(db,event_id):
    async with aiosqlite.connect(db.db_path,timeout=10) as c:
        c.row_factory=aiosqlite.Row
        return await _row(c,_EVENT+' WHERE e.id=?',(event_id,))


async def find_event_for_reporter(db,case_id,reporter_id):
    async with aiosqlite.connect(db.db_path,timeout=10) as c:
        c.row_factory=aiosqlite.Row
        key=await _row(c,"SELECT value FROM subscriber_secrets WHERE key='reporter_hmac'")
        if not key:
            return None
        reporter_key=hmac.new(bytes.fromhex(key['value']),str(reporter_id).encode(),hashlib.sha256).hexdigest()
        return await _row(c,_EVENT+' WHERE e.case_id=? AND e.reporter_key=?',(case_id,reporter_key))


async def create_question(db,event_id,moderator_id,chat_id,prompt_id,question):
    if moderator_id<=0 or not question.strip() or len(question)>MAX_TEXT:
        return None
    async with aiosqlite.connect(db.db_path,timeout=10) as c:
        c.row_factory=aiosqlite.Row
        await c.execute('BEGIN IMMEDIATE')
        row=await _row(c,'''SELECT d.reporter_id,e.case_id FROM subscriber_report_details d
            JOIN subscriber_report_events e ON e.id=d.event_id JOIN subscriber_report_cases r ON r.id=e.case_id
            WHERE d.event_id=? AND d.reporter_id IS NOT NULL AND r.status='open' ''',(event_id,))
        if not row:
            return None
        count=await _row(c,"SELECT COUNT(*) AS n FROM subscriber_report_questions WHERE event_id=?",(event_id,))
        if count['n']>=MAX_QUESTIONS:
            return None
        async with c.execute('''INSERT OR IGNORE INTO subscriber_report_questions(event_id,moderator_id,prompt_chat_id,prompt_message_id,question,status,created_at)
            VALUES(?,?,?,?,?,'sending',?)''',(event_id,moderator_id,chat_id,prompt_id,question,int(time.time()))) as cur:
            if not cur.rowcount:
                return None
            qid=cur.lastrowid
        await c.commit()
        return {'id':qid,**row}


async def finish_question(db,qid,status,question_message_id=None):
    if status not in ('sent','failed','uncertain') or (status=='sent' and not question_message_id):
        raise ValueError('invalid question receipt')
    async with aiosqlite.connect(db.db_path,timeout=10) as c:
        await c.execute("UPDATE subscriber_report_questions SET status=?,question_message_id=? WHERE id=? AND status='sending'",(status,question_message_id,qid))
        await c.commit()


async def answer_question(db,reporter_id,message_id,answer):
    if not answer.strip() or len(answer)>MAX_TEXT:
        return None
    async with aiosqlite.connect(db.db_path,timeout=10) as c:
        c.row_factory=aiosqlite.Row
        await c.execute('BEGIN IMMEDIATE')
        q=await _row(c,'''SELECT q.id,q.event_id FROM subscriber_report_questions q
            JOIN subscriber_report_details d ON d.event_id=q.event_id JOIN subscriber_report_events e ON e.id=q.event_id
            JOIN subscriber_report_cases r ON r.id=e.case_id WHERE d.reporter_id=? AND q.question_message_id=?
            AND q.status='sent' AND r.status='open' ''',(reporter_id,message_id))
        if not q:
            return None
        await c.execute("UPDATE subscriber_report_questions SET status='answered',answer=?,answered_at=? WHERE id=?",(answer,int(time.time()),q['id']))
        await c.commit()
        return q


async def get_questions(db,event_id,limit=10,offset=0):
    async with aiosqlite.connect(db.db_path,timeout=10) as c:
        c.row_factory=aiosqlite.Row
        async with c.execute('''SELECT id,question,status,answer,created_at,answered_at FROM subscriber_report_questions
            WHERE event_id=? ORDER BY id DESC LIMIT ? OFFSET ?''',(event_id,max(1,min(10,limit)),max(0,offset))) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def find_reply_question(db,reporter_id,message_id):
    async with aiosqlite.connect(db.db_path,timeout=10) as c:
        c.row_factory=aiosqlite.Row
        return await _row(c,'''SELECT q.id,q.event_id FROM subscriber_report_questions q
            JOIN subscriber_report_details d ON d.event_id=q.event_id JOIN subscriber_report_events e ON e.id=q.event_id
            JOIN subscriber_report_cases r ON r.id=e.case_id WHERE d.reporter_id=? AND q.question_message_id=?
            AND q.status='sent' AND r.status='open' ''',(reporter_id,message_id))
