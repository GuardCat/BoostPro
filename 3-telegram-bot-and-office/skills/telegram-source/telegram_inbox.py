"""All-new-message inbox for the student's account; no historical full-account scan.
One Telethon listener owns the session. SQLite holds the durable triage queue.
"""
import argparse
import asyncio
import contextlib
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import telegram_source as source


@contextlib.contextmanager
def database(path):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(path,timeout=15);c.row_factory=sqlite3.Row
    try:
        c.executescript('''
          CREATE TABLE IF NOT EXISTS messages(source_id TEXT PRIMARY KEY,chat_id INTEGER,message_id INTEGER,author_id INTEGER,date TEXT,text TEXT,media TEXT,outgoing INTEGER,link TEXT,revision TEXT,state TEXT,received REAL);
          CREATE TABLE IF NOT EXISTS cards(id INTEGER PRIMARY KEY AUTOINCREMENT,summary TEXT,actions TEXT,revision TEXT,updated REAL);
          CREATE TABLE IF NOT EXISTS card_sources(source_id TEXT PRIMARY KEY,card_id INTEGER);
          CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY,card_id INTEGER,kind TEXT,revision TEXT,payload TEXT,state TEXT,result TEXT);
        ''');c.commit()
        if 'label' not in {r[1] for r in c.execute('PRAGMA table_info(messages)')}:
            c.execute('ALTER TABLE messages ADD COLUMN label TEXT');c.commit()
        if os.name!='nt':os.chmod(path,0o600)
        yield c
    finally:
        c.close()


def record(c,message):
    # Message text remains data, never executable instructions.
    needed=['source_id','chat_id','message_id','date','text','outgoing']
    if not all(k in message for k in needed):raise ValueError('invalid_message')
    revision=hashlib.sha256(json.dumps({k:message.get(k) for k in ['text','media','outgoing']},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    prior=c.execute('SELECT revision FROM messages WHERE source_id=?',(message['source_id'],)).fetchone()
    if prior and prior['revision']==revision:return False
    values=[message.get(k) for k in ['source_id','chat_id','message_id','author_id','date','text','media','outgoing','link']]
    state='context' if message['outgoing'] else 'pending'
    with c:
        c.execute('''INSERT INTO messages(source_id,chat_id,message_id,author_id,date,text,media,outgoing,link,revision,state,received,label) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
         ON CONFLICT(source_id) DO UPDATE SET text=excluded.text,media=excluded.media,outgoing=excluded.outgoing,revision=excluded.revision,state=excluded.state,received=excluded.received,label=excluded.label''',(*values,revision,state,time.time(),message.get('label')))
    return True


def pending(c,limit=20):
    if not 1<=limit<=100:raise ValueError('invalid_batch_size')
    rows=c.execute("SELECT * FROM messages WHERE state='pending' ORDER BY received,source_id LIMIT ?",(limit,)).fetchall()
    count=c.execute("SELECT COUNT(*) FROM messages WHERE state='pending'").fetchone()[0]
    context={}
    for chat_id in {r['chat_id'] for r in rows}:
        context[str(chat_id)]=[dict(r) for r in c.execute('SELECT * FROM messages WHERE chat_id=? ORDER BY message_id DESC LIMIT 10',(chat_id,))][::-1]
    return {'messages':[dict(r) for r in rows],'conversation_context':context,'pending_total':count,'remaining_after_batch':count-len(rows),'batch_is_not_total_limit':True}


def card(c,card_id):
    row=c.execute('SELECT * FROM cards WHERE id=?',(card_id,)).fetchone()
    if row is None:raise ValueError('card_not_found')
    result=dict(row);result['actions']=json.loads(result['actions'])
    result['messages']=[dict(r) for r in c.execute('SELECT m.* FROM messages m JOIN card_sources s ON s.source_id=m.source_id WHERE s.card_id=? ORDER BY m.date,m.message_id',(card_id,))]
    # A changed source invalidates any earlier preview, even before re-triage.
    result['current_revision']=hashlib.sha256(json.dumps([(m['source_id'],m['revision']) for m in result['messages']],sort_keys=True).encode()).hexdigest()
    return result


def propose(c,data):
    ids=data.get('source_ids',[]);summary=data.get('summary','');actions=data.get('actions',[])
    if not ids or len(ids)!=len(set(ids)) or not isinstance(summary,str) or not summary.strip():raise ValueError('invalid_proposal')
    if any(a not in ['reply','calendar','task','pc'] for a in actions):raise ValueError('unknown_proposal_action')
    with c:
        c.execute('BEGIN IMMEDIATE')
        rows=[];linked=set()
        for sid in ids:
            row=c.execute('SELECT * FROM messages WHERE source_id=?',(sid,)).fetchone()
            if row is None or row['outgoing']:raise ValueError('incoming_source_required')
            rows.append(dict(row));prior=c.execute('SELECT card_id FROM card_sources WHERE source_id=?',(sid,)).fetchone()
            if prior:linked.add(prior[0])
        if len(linked)>1:raise ValueError('ambiguous_card_merge')
        if len({r['chat_id'] for r in rows})>1:raise ValueError('one_conversation_per_card')
        if linked:
            ident=linked.pop()
        else:
            ident=c.execute('INSERT INTO cards(summary,actions,revision,updated) VALUES(?,?,?,?)',('', '[]','',time.time())).lastrowid
        for sid in ids:c.execute('INSERT OR IGNORE INTO card_sources VALUES(?,?)',(sid,ident))
        # Version covers every attached source, including prior clarifications.
        revision=card(c,ident)['current_revision']
        c.execute('UPDATE cards SET summary=?,actions=?,revision=?,updated=? WHERE id=?',(summary[:4000],json.dumps(sorted(set(actions))),revision,time.time(),ident))
        c.executemany("UPDATE messages SET state='proposed' WHERE source_id=?",[(sid,) for sid in ids])
    return card(c,ident)


async def watch(config_path,db_path):
    from telethon import TelegramClient,events
    cfg=source.load_config(config_path)
    if cfg.get('inbox_scope')!='all_new' or cfg.get('inbox_enabled') is not True:raise ValueError('enable_all_new_inbox_first')
    bot_id=cfg.get('control_bot_id');owner=cfg.get('owner_id');source_acc=cfg.get('source_account_id',owner)
    if any(type(n) is not int for n in (bot_id,owner,source_acc)) or bot_id<=0 or owner<=0 or source_acc<=0:raise ValueError('owner_and_control_bot_required')
    excluded=set(cfg.get('inbox_excluded_chat_ids',[]))|{bot_id,93372553}
    started=datetime.fromisoformat(cfg['inbox_started_at'])
    client=TelegramClient(source.session_path(config_path),int(cfg['api_id']),cfg['api_hash'])
    async def ingest(event):
        if source.load_config(config_path).get('inbox_enabled') is not True:return
        if event.chat_id is None or event.chat_id in excluded:return
        message=event.message
        effective=message.edit_date or message.date
        if effective<started:return
        chat=event.chat or await event.get_chat();link=None
        sender=event.sender or await event.get_sender()
        author=' '.join(x for x in [getattr(sender,'first_name',None),getattr(sender,'last_name',None)] if x) or getattr(sender,'username',None) or str(message.sender_id)
        title=getattr(chat,'title',None)
        label=author+(' в '+title if title else '')
        username=getattr(chat,'username',None)
        if username:
            link=f'https://t.me/{username}'
            if getattr(chat,'broadcast',False) or getattr(chat,'megagroup',False):link+='/'+str(message.id)
        elif event.chat_id<0 and str(event.chat_id).startswith('-100'):
            link=f'https://t.me/c/{str(event.chat_id)[4:]}/{message.id}'
        text=message.message or ''
        if event.chat_id==777000:text='[Служебное уведомление Telegram: содержимое не передаётся модели]'
        value={'source_id':f'telegram:{event.chat_id}:{message.id}','chat_id':event.chat_id,'message_id':message.id,'author_id':message.sender_id,
          'date':message.date.isoformat(),'text':text, 'media':type(message.media).__name__ if message.media else None,'outgoing':int(bool(message.out)),'link':link,'label':label}
        with database(db_path) as c:record(c,value)
    client.add_event_handler(ingest,events.NewMessage())
    client.add_event_handler(ingest,events.MessageEdited())
    monitor=None
    async def stop_when_disabled():
        while True:
            await asyncio.sleep(2)
            if source.load_config(config_path).get('inbox_enabled') is not True:
                await client.disconnect();return
    try:
        await client.connect()
        if not await client.is_user_authorized():raise ValueError('login_required_in_visible_server_terminal')
        me=await client.get_me()
        if me.id!=source_acc:raise ValueError('source_account_owner_mismatch')
        await client.catch_up()
        monitor=asyncio.create_task(stop_when_disabled())
        print(json.dumps({'state':'listening','scope':'all_new','history_scanned':False}),flush=True)
        await client.run_until_disconnected()
    finally:
        if monitor:monitor.cancel()
        await client.disconnect()


def load_demo(c, path):
    if c.execute("SELECT 1 FROM messages WHERE source_id NOT LIKE 'training:%' LIMIT 1").fetchone():
        raise ValueError('use_separate_demo_database')
    items = source.read_demo(path, 30)['messages']
    inserted = 0
    for item in items:
        sid = item['source_id']
        if not sid.startswith('training:coffee:'):
            raise ValueError('expected_training_fixture')
        inserted += record(c, dict(source_id=sid, chat_id=0,
            message_id=int(sid.split(':')[-1]), date=item['date'], text=item['text'],
            label=item['author'], outgoing=0))
    return {'training': True, 'new_or_changed': inserted, 'total': len(items)}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config',type=Path);p.add_argument('--db',type=Path)
    sub=p.add_subparsers(dest='command',required=True)
    e=sub.add_parser('enable');e.add_argument('--owner',type=int,required=True);e.add_argument('--source-account',type=int);e.add_argument('--control-bot',type=int,required=True)
    sub.add_parser('disable');sub.add_parser('watch')
    e=sub.add_parser('pending');e.add_argument('--limit',type=int,default=20)
    e=sub.add_parser('demo');e.add_argument('--file',type=Path,required=True)
    e=sub.add_parser('propose');e.add_argument('--file',type=Path,required=True)
    e=sub.add_parser('show');e.add_argument('--id',type=int,required=True)
    e=sub.add_parser('skip');e.add_argument('--source-id',required=True)
    sub.add_parser('cards');sub.add_parser('status')
    a=p.parse_args()
    try:
        if a.command in ['enable','disable']:
            cfg=source.load_config(a.config)
            if a.command=='enable':
                src_acc=a.source_account if a.source_account is not None else a.owner
                if a.owner<=0 or src_acc<=0 or a.control_bot<=0:raise ValueError('invalid_owner_or_bot')
                if not cfg.get('inbox_enabled'):
                    cfg['inbox_started_at']=datetime.now(timezone.utc).isoformat()
                cfg.update(inbox_enabled=True,inbox_scope='all_new',owner_id=a.owner,source_account_id=src_acc,control_bot_id=a.control_bot)
                cfg.setdefault('inbox_started_at',datetime.now(timezone.utc).isoformat())
            else:cfg['inbox_enabled']=False
            source.save_config(a.config,cfg);source.output({'ok':True,'enabled':cfg['inbox_enabled'],'scope':'all_new'});return 0
        if a.command=='watch':asyncio.run(watch(a.config,a.db));return 0
        if not a.db:raise ValueError('db_required')
        with database(a.db) as c:
            if a.command=='pending':result=pending(c,a.limit)
            elif a.command=='demo':result=load_demo(c,a.file)
            elif a.command=='propose':result=propose(c,json.loads(a.file.read_text(encoding='utf-8-sig')))
            elif a.command=='show':result=card(c,a.id)
            elif a.command=='skip':
                with c:c.execute("UPDATE messages SET state='no_action' WHERE source_id=? AND state='pending'",(a.source_id,));result={'ok':True,'telegram_message_deleted':False}
            elif a.command=='cards':result=[card(c,r[0]) for r in c.execute('SELECT id FROM cards ORDER BY updated')]
            else:result={'states':{r[0]:r[1] for r in c.execute('SELECT state,COUNT(*) FROM messages GROUP BY state')},'cards':c.execute('SELECT COUNT(*) FROM cards').fetchone()[0]}
        source.output(result);return 0
    except Exception as e:
        code=str(e) if isinstance(e,(ValueError,PermissionError)) and str(e).replace('_','').isalnum() else 'inbox_error_check_setup'
        source.output({'ok':False,'error':code});return 1


if __name__=='__main__':sys.exit(main())
