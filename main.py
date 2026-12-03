from contextlib import aclosing
import asyncio, os, re, sqlite3, time, logging, json
from pathlib import Path
from html import escape
from telegram import InputMediaPhoto, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler
from telegram.error import RetryAfter, TelegramError
from twscrape import API

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
for name in ('httpx','httpcore','twscrape'):
    logging.getLogger(name).setLevel(logging.WARNING)
log=logging.getLogger('repost')

def env(name):
    value=os.getenv(name)
    if not value: raise RuntimeError(f'Missing environment variable: {name}')
    return value

def x_cookies():
    cookies = {}
    for key, name in (('auth_token', 'X_AUTH_TOKEN'), ('ct0', 'X_CT0')):
        value = env(name).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1].strip()
        if not value or any(c.isspace() or c in ';:=\"' for c in value) or "'" in value:
            raise RuntimeError(f'Invalid {name}: enter only the cookie value, without its name')
        cookies[key] = value
    return json.dumps(cookies)

class Engine:
    def __init__(self):
        self.admin=int(env('ADMIN_ID')); self.chat=int(env('GROUP_ID')); self.thread=int(env('THREAD_ID'))
        self.interval=max(15,int(os.getenv('CHECK_INTERVAL','30')))
        self.list_id=int(env('X_LIST_ID'))
        self.limit=max(20,int(os.getenv('LIST_LIMIT','100')))
        self.due=0; self.errors=0; self.last_ok=0; self.last_count=0
        self.poll_wake=asyncio.Event()
        self.path=Path(os.getenv('DATA_DIR','data')); self.path.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(self.path/'repost.db'); self.db.row_factory=sqlite3.Row
        self.db.executescript('''PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS sources(name TEXT PRIMARY KEY, kind TEXT, uid INTEGER, since REAL, due REAL DEFAULT 0, errors INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS words(word TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS posts(id TEXT PRIMARY KEY, payload TEXT, state TEXT, attempts INTEGER DEFAULT 0, due REAL DEFAULT 0, created REAL);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);''')
        self.api=API(str(self.path/'accounts.db'),raise_when_no_account=True)
        self.lock=asyncio.Lock(); self.tasks=[]; self.wake=asyncio.Event()
        self.seed()
        self.run('INSERT OR IGNORE INTO settings VALUES(?,?)',('list_since',str(time.time())))
        if 'sent_at' not in [r[1] for r in self.db.execute('PRAGMA table_info(posts)')]:
            self.run('ALTER TABLE posts ADD COLUMN sent_at REAL')
    def run(self,sql,args=()):
        with self.db: return self.db.execute(sql,args)
    def seed(self):
        if self.db.execute("SELECT 1 FROM settings WHERE key='seeded'").fetchone(): return
        for kind,filename,var in [('fan','chelsea_fans.txt','X_FANS'),('blogger','general_bloggers.txt','X_BLOGGERS')]:
            values=os.getenv(var,'').split(',')
            for p in (self.path/filename,Path(filename)):
                if p.exists(): values+=p.read_text(encoding='utf-8').splitlines()
            for v in values:
                n=v.strip().lstrip('@').lower()
                if re.fullmatch(r'[a-z0-9_]{1,15}',n): self.run('INSERT OR IGNORE INTO sources(name,kind,since) VALUES(?,?,?)',(n,kind,time.time()))
        values=os.getenv('KEYWORDS','Chelsea,CFC,Stamford Bridge').split(',')
        for p in (self.path/'keywords.txt',Path('keywords.txt')):
            if p.exists(): values+=p.read_text(encoding='utf-8').splitlines()
        for w in values:
            if w.strip(): self.run('INSERT OR IGNORE INTO words VALUES(?)',(w.strip().lower(),))
        self.run("INSERT INTO settings VALUES('seeded','1')")
    async def start(self,app):
        if not callable(getattr(self.api,'list_timeline',None)): raise RuntimeError('Installed twscrape lacks list_timeline')
        await self.api.pool.add_account_cookies(env('X_USERNAME').strip().lstrip('@'), x_cookies())
        self.tasks=[asyncio.create_task(self.poll()),asyncio.create_task(self.publish(app.bot))]
    async def stop(self,app):
        for t in self.tasks: t.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True); self.db.close()
    async def fetch(self):
        count=0
        async with asyncio.timeout(90):
            async with aclosing(self.api.list_timeline(self.list_id,limit=self.limit)) as feed:
                async for t in feed:
                    count+=1
                    name=t.user.username.lower()
                    source=self.db.execute('SELECT * FROM sources WHERE name=?',(name,)).fetchone()
                    if t.date.timestamp()<float(self.db.execute("SELECT value FROM settings WHERE key='list_since'").fetchone()[0]): continue
                    if source and source['kind']=='blocked': continue
                    text=t.rawContent or ''
                    if not source or source['kind']!='fan':
                        words=[r[0] for r in self.db.execute('SELECT word FROM words')]
                        if not any(re.search(r'(?<!\w)'+re.escape(w)+r'(?!\w)',text,re.I) for w in words): continue
                    media=getattr(t,'media',None)
                    photos=[p.url for p in getattr(media,'photos',[]) or [] if getattr(p,'url',None)]
                    username=t.user.username
                    display_name=getattr(t.user,'displayname',None) or getattr(t.user,'displayName',None) or username
                    payload=json.dumps(dict(text=text,name=name,username=username,display_name=display_name,photos=photos,url=f'https://x.com/{username}/status/{t.id}'),ensure_ascii=False)
                    self.run('INSERT OR IGNORE INTO posts(id,payload,state,created) VALUES(?,?,?,?)',(str(t.id),payload,'pending',t.date.timestamp()))
                    self.wake.set()
        self.last_count=count
        if count==0: log.warning('Empty list timeline; check membership and access')
        self.last_ok=time.time()
        if count>=self.limit: log.info('List scan reached configured limit %s',self.limit)
    async def poll(self):
        while True:
            self.poll_wake.clear()
            if time.time()<self.due:
                try: await asyncio.wait_for(self.poll_wake.wait(),timeout=max(0,self.due-time.time()))
                except TimeoutError: pass
                continue
            try:
                await self.fetch(); self.errors=0
                self.due=time.time()+self.interval
            except Exception as e:
                self.errors+=1
                self.due=time.time()+min(1800,self.interval*2**min(self.errors,6))
                log.warning('X list scan failed: %s',type(e).__name__)
    async def send(self,bot,p):
        d=json.loads(p['payload']); text=d['text']; target=dict(chat_id=self.chat,message_thread_id=self.thread)
        username=d.get('username') or d['name']
        display_name=d.get('display_name') or username
        profile=f'https://x.com/{username}'
        suffix=f"\n\n{display_name} | {profile}\n\n🔗 Post link: {d['url']}"
        html_suffix=f"\n\n<b>{escape(display_name)}</b> | {escape(profile)}\n\n🔗 Post link: {escape(d['url'])}"
        def units(s): return len(s.encode('utf-16-le'))//2
        def clip(s,n):
            if units(s)<=n: return s
            return s.encode('utf-16-le')[:max(0,n-1)*2].decode('utf-16-le',errors='ignore')+'…'
        full=escape(text)+html_suffix
        if d['photos'] and units(text+suffix)<=1024 and p['attempts']==0:
            if len(d['photos'])==1: await bot.send_photo(**target,photo=d['photos'][0],caption=full,parse_mode='HTML')
            else: await bot.send_media_group(**target,media=[InputMediaPhoto(url,caption=full if i==0 else None,parse_mode='HTML' if i==0 else None) for i,url in enumerate(d['photos'][:10])])
        else:
            full=escape(clip(text,4096-units(suffix)))+html_suffix
            await bot.send_message(**target,text=full,parse_mode='HTML',disable_web_page_preview=True)
    async def publish(self,bot):
        while True:
            self.wake.clear()
            if self.db.execute("SELECT 1 FROM settings WHERE key='paused'").fetchone(): await asyncio.sleep(2); continue
            p=self.db.execute("SELECT * FROM posts WHERE state='pending' AND due<=? ORDER BY created LIMIT 1",(time.time(),)).fetchone()
            if not p:
                try: await asyncio.wait_for(self.wake.wait(),timeout=2)
                except TimeoutError: pass
                continue
            try:
                await self.send(bot,p); self.run("UPDATE posts SET state='sent',sent_at=? WHERE id=?",(time.time(),p['id']))
            except TelegramError as e:
                delay=float(e.retry_after)+1 if isinstance(e,RetryAfter) else min(600,5*2**min(p['attempts'],7))
                self.run('UPDATE posts SET attempts=attempts+1,due=? WHERE id=?',(time.time()+delay,p['id'])); log.warning('Telegram post %s: %s',p['id'],type(e).__name__)
            await asyncio.sleep(.8)
    async def command(self,u,c):
        if not u.effective_user or u.effective_user.id!=self.admin or u.effective_chat.type!='private': return
        cmd=u.message.text.split()[0].split('@')[0][1:].lower(); args=c.args; reply=u.message.reply_text
        if cmd=='speed':
            delays=[max(0,r[0]) for r in self.db.execute('SELECT sent_at-created FROM posts WHERE sent_at>=?',(time.time()-86400,))]
            if not delays: await reply('Нет замеров за последние 24 часа.'); return
            delays.sort(); await reply(f'За 24 часа: {len(delays)}\nСредняя задержка: {sum(delays)/len(delays):.1f} сек.\nМинимум: {delays[0]:.1f} сек.\nМаксимум: {delays[-1]:.1f} сек.'); return
        if cmd in ('trust','untrust','block','unblock'):
            count=0
            for n in re.split(r'[\s,]+',' '.join(args).lower()):
                n=n.lstrip('@')
                if not re.fullmatch(r'[a-z0-9_]{1,15}',n): continue
                if cmd in ('trust','block'):
                    self.run('INSERT INTO sources(name,kind,since) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET kind=excluded.kind',(n,'fan' if cmd=='trust' else 'blocked',time.time())); count+=1
                else: count+=self.run('DELETE FROM sources WHERE name=? AND kind=?',(n,'fan' if cmd=='untrust' else 'blocked')).rowcount
            await reply(f'Изменено: {count}. Состав ленты управляется в X.'); return
        if cmd in ('start','help'):
            await reply('/addfan /addmanyfan /addblogger /addmanyblogger /removefan /removeblogger /removemanyblogger /listfan /listbloggers /addword /addwords /removeword /removemanywords /listwords /status /force /pause /resume /test /speed /trust /untrust /block /unblock'); return
        if cmd in ('addfan','addmanyfan','addblogger','addmanyblogger','removefan','removeblogger','removemanyblogger'):
            names=[v.lower().lstrip('@') for v in re.split(r'[\s,]+',' '.join(args)) if v]; count=0
            for n in names:
                if not re.fullmatch(r'[a-z0-9_]{1,15}',n): continue
                if cmd.startswith('remove'): count+=self.run('DELETE FROM sources WHERE name=?',(n,)).rowcount
                else: count+=self.run('INSERT INTO sources(name,kind,since) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET kind=excluded.kind',(n,'fan' if 'fan' in cmd else 'blogger',time.time())).rowcount
            await reply(f'Изменено: {count}. Это настройки фильтрации; состав ленты управляется в X.'); return
        if cmd in ('listfan','listbloggers','listwords'):
            rows=self.db.execute('SELECT word FROM words ORDER BY word' if cmd=='listwords' else 'SELECT name FROM sources WHERE kind=? ORDER BY name',() if cmd=='listwords' else ('fan' if cmd=='listfan' else 'blogger',)).fetchall(); result='\n'.join(r[0] for r in rows) or 'Пусто'
            for i in range(0,len(result),3500): await reply(result[i:i+3500]);
            return
        if cmd in ('addword','addwords','removeword','removemanywords'):
            values=' '.join(args).split(','); count=0
            for w in values:
                if w.strip(): count+=self.run('DELETE FROM words WHERE word=?' if cmd.startswith('remove') else 'INSERT OR IGNORE INTO words VALUES(?)',(w.strip().lower(),)).rowcount
            await reply(f'Изменено: {count}'); return
        if cmd=='force': self.due=0 if not self.errors else self.due; self.poll_wake.set(); await reply('Проверка списка запланирована; пауза после ошибок сохраняется.'); return
        if cmd=='pause': self.run("INSERT OR REPLACE INTO settings VALUES('paused','1')"); await reply('Публикации приостановлены.'); return
        if cmd=='resume': self.run("DELETE FROM settings WHERE key='paused'"); await reply('Публикации возобновлены.'); return
        if cmd=='test':
            try: await c.bot.send_message(chat_id=self.chat,message_thread_id=self.thread,text='Chelsea Repost Bot 2.4 — connection test'); await reply('Тест отправлен.')
            except TelegramError as e: await reply(f'Ошибка Telegram: {e}')
            return
        if cmd=='status':
            counts=dict(self.db.execute('SELECT state,count(*) FROM posts GROUP BY state').fetchall()); total,errors=self.db.execute('SELECT count(*),coalesce(sum(errors>0),0) FROM sources').fetchone(); await reply(f'Записей настроек источников: {total}\nОшибок списка подряд: {self.errors}\nПоследняя успешная проверка: {time.strftime("%Y-%m-%d %H:%M:%S",time.gmtime(self.last_ok)) if self.last_ok else "нет"} UTC\nПолучено за проверку: {self.last_count}\nОтправлено: {counts.get("sent",0)}\nВ очереди: {counts.get("pending",0)}\nВетка: {self.thread}\nИнтервал: {self.interval} сек.'); return

def main():
    engine=Engine(); app=Application.builder().token(env('BOT_TOKEN')).post_init(engine.start).post_shutdown(engine.stop).build()
    app.add_handler(CommandHandler('start help addfan addmanyfan addblogger addmanyblogger removefan removeblogger removemanyblogger listfan listbloggers addword addwords removeword removemanywords listwords status force pause resume test speed trust untrust block unblock'.split(),engine.command)); app.run_polling(drop_pending_updates=False)
if __name__=='__main__': main()
