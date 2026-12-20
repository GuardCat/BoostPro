"""Owner-only inbox card controls. The installer supplies tool adapters.
Never start another getUpdates loop: wire these handlers into Hermes's gateway.
"""
import hashlib
import html
import json
from telegram_inbox import card,database

KINDS={'reply':'✍️ Ответить','calendar':'📅 В календарь','task':'✅ Создать задачу','pc':'💻 Выполнить на ПК'}


def render(item):
    messages=item['messages'];latest=messages[-1]
    label=latest.get('label') or f'Автор {latest["author_id"]} · диалог {latest["chat_id"]}'
    text='<b>'+html.escape(label)+'</b>\nВходящее #'+str(item['id'])+' · '+html.escape(latest['date'])+'\n\n'+html.escape(item['summary'])
    recommended=[KINDS[k] for k in item['actions'] if k in KINDS]
    if recommended:text+='\n\nПредлагаю: '+html.escape(', '.join(recommended))
    ident=item['id']
    buttons=[[{'text':KINDS[k],'callback_data':f'bi:{ident}:{k}'} for k in row] for row in [('reply','calendar'),('task','pc')]]
    extra=[{'text':'Читать целиком','callback_data':f'bi:{ident}:detail'}]
    if latest.get('link'):extra.append({'text':'Открыть чат ↗','url':latest['link']})
    buttons.append(extra)
    return text,{'inline_keyboard':buttons}


def require_owner(owner,user_id,chat_id):
    if str(user_id)!=str(owner) or str(chat_id)!=str(owner):raise PermissionError('owner_only_private_chat')


def prepare(c,owner,user_id,chat_id,ident,kind,payload):
    require_owner(owner,user_id,chat_id)
    if kind not in KINDS or not isinstance(payload,dict):raise ValueError('invalid_action_preview')
    item=card(c,ident)
    if item['revision']!=item['current_revision']:raise ValueError('source_changed_regenerate_preview')
    canonical=json.dumps(payload,sort_keys=True,ensure_ascii=False)
    key=hashlib.sha256(f'{ident}:{kind}:{item["current_revision"]}:{canonical}'.encode()).hexdigest()[:48]
    with c:
        prior=c.execute('SELECT state FROM actions WHERE id=?',(key,)).fetchone()
        if prior and prior['state'] in ['started','done','uncertain']:raise ValueError('action_already_started_check_result')
        c.execute('INSERT OR IGNORE INTO actions VALUES(?,?,?,?,?,?,?)',(key,ident,kind,item['current_revision'],canonical,'preview',None))
        c.execute("UPDATE actions SET state='preview' WHERE id=? AND state='cancelled'",(key,))
    return key


def claim(c,owner,user_id,chat_id,key):
    require_owner(owner,user_id,chat_id)
    with c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT * FROM actions WHERE id=?',(key,)).fetchone()
        if row is None or row['state']!='preview':raise ValueError('confirmation_not_available')
        if card(c,row['card_id'])['current_revision']!=row['revision']:raise ValueError('source_changed_regenerate_preview')
        c.execute("UPDATE actions SET state='started' WHERE id=?",(key,))
    return {'id':key,'kind':row['kind'],'card_id':row['card_id'],'payload':json.loads(row['payload'])}


def finish(c,key,result,uncertain=False):
    with c:c.execute("UPDATE actions SET state=?,result=? WHERE id=? AND state='started'",('uncertain' if uncertain else 'done',json.dumps(result,ensure_ascii=False),key))


def wire(application,owner,db_path,adapter):
    """adapter.preview(kind,item) -> {text,payload,ready}; adapter.execute(action,item) -> receipt.
    Both methods are async. Calendar/reply/task/PC providers remain in those adapters.
    """
    from telegram import InlineKeyboardButton,InlineKeyboardMarkup
    from telegram.ext import CallbackQueryHandler,ApplicationHandlerStop
    async def handle(update,context):
        query=update.callback_query
        if not query:return
        try:
            require_owner(owner,query.from_user.id,query.message.chat.id if query.message else None)
        except PermissionError:
            await query.answer('Недоступно',show_alert=True);raise ApplicationHandlerStop
        await query.answer()
        try:
            parts=query.data.split(':')
            with database(db_path) as c:
                if parts[0]=='bx':
                    with c:changed=c.execute("UPDATE actions SET state='cancelled' WHERE id=? AND state='preview'",(parts[1],)).rowcount
                    await context.bot.send_message(chat_id=owner,text='Предложение отменено. Действие не выполнялось.' if changed else 'Отмена не применена: проверь текущий статус карточки.')
                elif parts[0]=='bc':
                    action=claim(c,owner,query.from_user.id,query.message.chat.id,parts[1]);item=card(c,action['card_id'])
                    try:
                        receipt=await adapter.execute(action,item)
                        if not isinstance(receipt,dict) or receipt.get('verified') is not True:raise ValueError('unverified_side_effect')
                        finish(c,action['id'],receipt)
                    except Exception:
                        finish(c,action['id'],{'next':'check_actual_destination_before_retry'},uncertain=True)
                        await context.bot.send_message(chat_id=owner,text='Результат действия не подтверждён. Сначала проверим назначение; повтор автоматически не запускаю.')
                        raise ApplicationHandlerStop
                    await context.bot.send_message(chat_id=owner,text=str(receipt.get('summary','Действие проверено.')))
                else:
                    ident=int(parts[1]);kind=parts[2];item=card(c,ident)
                    if kind=='detail':
                        full='\n\n'.join(m['source_id']+'\n'+m['text']+(f'\n[Вложение: {m["media"]}]' if m['media'] else '') for m in item['messages'])
                        for i in range(0,len(full),3500):await context.bot.send_message(chat_id=owner,text=full[i:i+3500])
                    elif kind in KINDS:
                        proposal=await adapter.preview(kind,item)
                        if proposal.get('ready') is not True:
                            await context.bot.send_message(chat_id=owner,text=str(proposal.get('text','Нужно уточнение или подключение.')))
                        else:
                            key=prepare(c,owner,query.from_user.id,query.message.chat.id,ident,kind,proposal['payload'])
                            markup=InlineKeyboardMarkup([[InlineKeyboardButton('Подтвердить это действие',callback_data='bc:'+key),InlineKeyboardButton('Отмена',callback_data='bx:'+key)]])
                            await context.bot.send_message(chat_id=owner,text=proposal['text'],reply_markup=markup)
        except ApplicationHandlerStop:raise
        except Exception:
            await context.bot.send_message(chat_id=owner,text='Предложение нужно обновить или уточнить. Проверим карточку перед повтором.')
        raise ApplicationHandlerStop
    group=min([-1000,*application.handlers.keys()])-1
    application.add_handler(CallbackQueryHandler(handle,pattern=r'^(?:bi:|bc:|bx:)'),group=group)
