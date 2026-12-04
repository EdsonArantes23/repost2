import asyncio, json, hashlib, logging, re, time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urljoin
import httpx
from bs4 import BeautifulSoup
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter
BASE='https://www.chelseafc.com/'
CAL=BASE+'en/api/fixtures/upcoming?pageId=30EGwHPO9uwBCc75RQY6kg'
SOURCES=('Chelsea Official','FotMob','Flashscore')
def fixtures(data):
    out=[]
    for month in data['items']:
        for x in month['items']:
            m=x['matchUp']; home=m['home']['clubName']; away=m['away']['clubName']
            if 'Chelsea' not in (home,away): continue
            dt=None
            if not x.get('tbc') and not m.get('tbc'):
                try: dt=datetime.strptime(x['kickoffDate']+' '+x['kickoffTime'],'%a %d %b %Y %H:%M').replace(tzinfo=ZoneInfo('Europe/London')).timestamp()
                except (ValueError,KeyError): pass
            out.append(dict(id=x['id'],opta=x.get('optaId'),home=home,away=away,competition=x.get('competition',''),venue=x.get('venue',''),date=x.get('kickoffDate',''),clock=x.get('kickoffTime',''),ts=dt,status='Postponed' if x.get('postponed') or m.get('postponed') else x.get('status',m.get('status','')),url=urljoin(BASE,x.get('ctas',{}).get('matchCentreLink',{}).get('url',''))))
    return out

def official_events(d):
    out=[]
    for x in d['comments']:
        title=x.get('title') or x.get('icon') or 'Match update'
        body=BeautifulSoup(x.get('content') or '', 'html.parser').get_text(' ',strip=True)
        if x.get('subOnName'): body=f"ON: {x['subOnName']} | OFF: {x.get('subOffName','')}"
        out.append((str(x['id']),x.get('matchTime') or '',title,body))
    return out

def fot_events(d):
    return [(str(x['messageId']),str(x.get('time') or ''),x.get('type','Match update'),x.get('text') or '') for x in d['events']]

def flash_events(t):
    out=[]
    for r in t.split('~'):
        x=dict(v.split('÷',1) for v in r.split('¬') if '÷' in v)
        if not x.get('MD'): continue
        k=hashlib.sha256((x.get('MK','')+'|'+x.get('MC','')+'|'+x['MD']).encode()).hexdigest()[:24]
        out.append((k,x.get('MB',''),x.get('MC') or 'Match update',x['MD']))
    return out

def centre(html):
    node=BeautifulSoup(html,'html.parser').select_one('[data-component=MatchCentre]')
    p=json.loads(node['data-props']); m=p['matchHeader']['componentProps']['match']; ep=p['tabs']['matchStats']['commentary']['getInitialStateFromEndpoint']['url']; return m,urljoin(BASE+'en/',ep)

class LiveMatch:
    def __init__(self,engine):
        self.e=engine; self.lock=asyncio.Lock(); self.last='Нет проверок'; self.job=None; self.wake=asyncio.Event(); self.nextcal=0
        self.e.run('CREATE TABLE IF NOT EXISTS live_fixtures(id TEXT PRIMARY KEY,payload TEXT NOT NULL)')
        self.e.run('CREATE TABLE IF NOT EXISTS live_sent(match_id TEXT,source TEXT,event_id TEXT,revision TEXT,PRIMARY KEY(match_id,source,event_id))')
    def get(self,k,default=''):
        r=self.e.db.execute('SELECT value FROM settings WHERE key=?',('live_'+k,)).fetchone(); return r[0] if r else default
    def set(self,k,v): self.e.run('INSERT OR REPLACE INTO settings VALUES(?,?)',('live_'+k,str(v)))
    def rows(self): return [json.loads(r[0]) for r in self.e.db.execute('SELECT payload FROM live_fixtures')]
    def menu(self):
        pairs=[('Вкл/выкл LIVE','live_toggle'),('Тема LIVE','live_thread'),('Тема тестов','live_testthread'),('Обновить календарь','live_refresh'),('Ближайшие матчи','live_calendar'),('Тест архива 02.12','live_test'),('Остановить тест','live_stop'),('Интервал LIVE','live_interval')]+[(('🟢 ' if self.get('src'+str(i),'1')=='1' else '⚪ ')+s+(' (архив)' if i else ' (LIVE/архив)'),'live_src'+str(i)) for i,s in enumerate(SOURCES)]+[('Назад','home')]
        return InlineKeyboardMarkup([[InlineKeyboardButton(a,callback_data=b)] for a,b in pairs])
    def status(self): return f'⚽ BLUECORE Live Match Lab\nLIVE: {self.get("enabled","0")}\nТема LIVE: {self.get("thread","не задана")}\nТема тестов: {self.get("testthread","не задана")}\n{self.last}'
    async def send(self,bot,thread,text):
        if not thread: raise ValueError('Не назначена тема')
        while True:
            try: await bot.send_message(chat_id=self.e.chat,message_thread_id=int(thread),text=text[:3900]); return
            except RetryAfter as ex: await asyncio.sleep(float(ex.retry_after)+1)
    async def fetch(self,client,url):
        r=await client.get(url); r.raise_for_status(); return r
    async def sync(self,client,bot):
        data=(await self.fetch(client,CAL)).json(); rows=fixtures(data)
        if not rows: raise ValueError('Пустой календарь; сохранён предыдущий')
        old={x['id']:x for x in self.rows()}; first=not old
        for x in rows:
            prev=old.get(x['id']); fields=('date','clock','status','venue','home','away','competition')
            changes=[f'{k}: {prev[k]} → {x[k]}' for k in fields if prev and prev.get(k)!=x.get(k)]
            if not first and (not prev or changes) and self.get('enabled')=='1' and self.get('thread'):
                await self.send(bot,self.get('thread'),('📅 FIXTURE UPDATED' if prev else '📅 NEW FIXTURE')+'\n'+x['home']+' vs '+x['away']+'\n'+x['competition']+'\n'+x['date']+' '+x['clock']+' (UK)\n'+'\n'.join(changes)+'\nSource: Chelsea Official')
            self.e.run('INSERT OR REPLACE INTO live_fixtures VALUES(?,?)',(x['id'],json.dumps(x)))
        self.last=f'Календарь: {len(rows)} матчей; '+datetime.now(timezone.utc).strftime('%H:%M:%S UTC')
    async def live(self,client,bot,x):
        if self.get('src0','1')!='1' or x['url']==BASE: return
        m,ep=centre((await self.fetch(client,x['url'])).text)
        if not (m.get('isLive') or m.get('isResult') or m.get('matchUp',{}).get('isLive')): return
        d=(await self.fetch(client,ep)).json(); events=official_events(d)
        for k,minute,title,body in reversed(events):
            rev=hashlib.sha256((minute+title+body).encode()).hexdigest(); old=self.e.db.execute('SELECT revision FROM live_sent WHERE match_id=? AND source=? AND event_id=?',(x['id'],SOURCES[0],k)).fetchone()
            if old and old[0]==rev: continue
            # Publish factual heading, not wholesale third-party commentary.
            await self.send(bot,self.get('thread'),('🔄 CORRECTION\n' if old else '')+f'{minute} — {title}\n{x["home"]} vs {x["away"]}\n📡 Source: {SOURCES[0]}\n{x["url"]}')
            self.e.run('INSERT OR REPLACE INTO live_sent VALUES(?,?,?,?)',(x['id'],SOURCES[0],k,rev))
    async def loop(self,bot):
        async with httpx.AsyncClient(timeout=20,follow_redirects=True,headers={'User-Agent':'BLUECORE/1.0'}) as client:
            while True:
                try:
                    now=time.time(); active=[x for x in self.rows() if x['ts'] and -14400< x['ts']-now<7200 and x['status'].lower() not in ('postponed','cancelled','canceled','abandoned')]
                    if now>=self.nextcal:
                        await self.sync(client,bot); self.nextcal=now+(60 if active else 900)
                    if self.get('enabled')=='1' and self.get('thread'):
                        for x in active: await self.live(client,bot,x)
                except asyncio.CancelledError: raise
                except Exception as exc: self.last='Ошибка: '+type(exc).__name__; logging.exception('Live match check failed'); self.nextcal=max(self.nextcal,time.time()+60); await asyncio.sleep(30)
                try: await asyncio.wait_for(self.wake.wait(),timeout=int(self.get('interval','15')))
                except asyncio.TimeoutError: pass
                self.wake.clear()
    async def test(self,bot,reply):
        from pathlib import Path
        data=json.loads(Path(__file__).with_name('live_sample.json').read_text())
        counts=[]
        try:
            for i,s in enumerate(SOURCES):
                if self.get('src'+str(i),'1')!='1': continue
                events=data[s]; counts.append(f'{s}: {len(events)}')
                for minute,title in events:
                    await self.send(bot,self.get('testthread'),f'🧪 HISTORICAL TEST | 02 Dec 2026\nChelsea vs Crystal Palace\n{minute} — {title}\n📡 Source: {s}'); await asyncio.sleep(1.1)
            await reply('Тест завершён\n'+'\n'.join(counts))
        except asyncio.CancelledError: raise
        except Exception as exc: await reply('Ошибка теста: '+type(exc).__name__)
    async def panel(self,q,c):
        a=q.data
        if a in ('live_thread','live_testthread','live_interval'):
            c.user_data['panel_action']=a; await q.message.reply_text('Введите ID темы' if a!='live_interval' else 'Введите интервал 10–300 секунд'); return
        if a=='live_toggle':
            if not self.get('thread'): await q.message.reply_text('Сначала назначьте тему LIVE'); return
            self.set('enabled','0' if self.get('enabled')=='1' else '1')
        if a.startswith('live_src'): k=a[5:]; self.set(k,'0' if self.get(k,'1')=='1' else '1')
        if a=='live_refresh': self.nextcal=0; self.wake.set()
        if a=='live_calendar':
            rows=sorted(self.rows(),key=lambda x:x['ts'] or float('inf')); await q.message.reply_text(('\n'.join(f"{x['date']} {x['clock']} | {x['home']} – {x['away']} | {x['competition']} | {x['status']}" for x in rows if not x['ts'] or x['ts']>time.time()) or 'Нет данных')[:3900]); return
        if a=='live_test':
            if not self.get('testthread'): await q.message.reply_text('Назначьте тему тестов'); return
            if self.job and not self.job.done(): await q.message.reply_text('Тест уже идёт'); return
            self.job=asyncio.create_task(self.test(c.bot,q.message.reply_text)); await q.message.reply_text('Запущен тест сохранённых событий.'); return
        if a=='live_stop' and self.job: self.job.cancel()
        await q.message.reply_text(self.status(),reply_markup=self.menu())
    async def input(self,a,u):
        try:
            v=int(u.message.text); assert v>0 and (a!='live_interval' or 10<=v<=300)
        except (ValueError,AssertionError): await u.message.reply_text('Некорректное число. Откройте настройку снова.'); return
        self.set(a[5:],v); await u.message.reply_text(self.status(),reply_markup=self.menu())
