"""Durable private state (Upstash Redis REST) and outgoing-only Resend notifications.
No Google or Gmail credentials, scopes, mailbox reading or sending as the owner.
"""
import html
import json
import os
import re
import secrets
import time
from urllib.parse import urlencode, urlparse
import httpx

class BridgeError(RuntimeError):
    pass

TTL = 30 * 86400
# The state and all notification/audit entries commit in the same atomic CAS.
# Redis hash tags keep keys together even on a clustered service.
SAVE = '''
local rev = tonumber(redis.call('HGET', KEYS[1], 'rev') or '0')
if rev ~= tonumber(ARGV[1]) then return -1 end
local nextrev = rev + 1
redis.call('HSET', KEYS[1], 'rev', nextrev, 'state', ARGV[2])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
for _,v in ipairs(cjson.decode(ARGV[4])) do redis.call('RPUSH', KEYS[2], v) end
for _,v in ipairs(cjson.decode(ARGV[5])) do redis.call('LPUSH', KEYS[3], v) end
redis.call('LTRIM', KEYS[3], 0, 499)
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[3]))
redis.call('EXPIRE', KEYS[3], tonumber(ARGV[3]))
return nextrev
'''

def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))

def market_keys(room, me):
    if not re.fullmatch(r'[A-Z0-9]{6}',room) or not re.fullmatch(r'a[0-9]{1,8}',me):
        raise BridgeError('invalid market')
    tag = 'cc:v2:{'+room+'-'+me+'}'
    return [tag+':state',tag+':mail',tag+':audit']

class Bridge:
    def __init__(self):
        self.url = (os.getenv('UPSTASH_REDIS_REST_URL') or os.getenv('KV_REST_API_URL') or '').rstrip('/')
        self.token = os.getenv('UPSTASH_REDIS_REST_TOKEN') or os.getenv('KV_REST_API_TOKEN') or ''
        self.mail_key = os.getenv('RESEND_API_KEY','')
        self.owner = os.getenv('OWNER_EMAIL','').strip()
        # Gmail addresses are case-insensitive; Resend's sandbox may compare strings.
        if self.owner.lower().endswith('@gmail.com'):
            self.owner = self.owner.lower()
        self.sender = os.getenv('RESEND_FROM','Cerebro Capital <onboarding@resend.dev>')
        self.agent_url = os.getenv('AGENT_PUBLIC_URL','https://cerebro-capital.vercel.app').rstrip('/')
        u = urlparse(self.url)
        self.state_ready = u.scheme == 'https' and bool(u.hostname and u.hostname.endswith('.upstash.io')) and not u.username and bool(self.token)
        self.mail_ready = bool(self.mail_key and re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',self.owner)
                               and re.fullmatch(r'https://[a-zA-Z0-9.-]+\.vercel\.app',self.agent_url))
        self.ready = self.state_ready and self.mail_ready

    def redis(self, *args):
        if not self.state_ready: raise BridgeError('state store not configured')
        try:
            r = httpx.post(self.url, headers={'Authorization':'Bearer '+self.token}, json=list(args), timeout=3)
            r.raise_for_status()
            body = r.json()
            if 'error' in body: raise BridgeError('state store command failed')
            return body['result']
        except Exception as exc:
            raise BridgeError(type(exc).__name__) from exc

    def load(self, room, me):
        key,_,_ = market_keys(room,me)
        result = self.redis('HMGET',key,'rev','state')
        if not result or result[0] is None: return {},0
        try: return json.loads(result[1]),int(result[0])
        except (ValueError, TypeError) as exc: raise BridgeError('invalid stored state') from exc

    def save(self, room, me, rev, state, mails=(), events=()):
        keys = market_keys(room,me)
        raw = dumps(state)
        if len(raw.encode('utf-8')) > 150000: raise BridgeError('state too large')
        packets=[]
        for m in list(mails)[:8]:
            packets.append(dumps({'id':secrets.token_hex(16),'title':str(m['title'])[:120],
                                  'body':str(m['body'])[:24000], 'action_code':m.get('action_code')}))
        audit = [dumps({'at':int(time.time()),'event':str(v)[:10000]}) for v in list(events)[:12]]
        new = self.redis('EVAL',SAVE,3,*keys,rev,raw,TTL,dumps(packets),dumps(audit))
        if int(new) < 0: raise BridgeError('concurrent edit')
        return int(new)

    def event(self, room, me, message):
        try:
            state,rev = self.load(room,me)
            self.save(room,me,rev,state,events=[message])
        except BridgeError: print('Audit deferred')

    def send_mail(self, room, me, m):
        if not self.mail_ready: raise BridgeError('notification sender not configured')
        code=m.get('action_code')
        url=None
        if isinstance(code,str) and re.fullmatch(r'[A-F0-9]{32}',code):
            # Fragment keeps the secret out of HTTP access logs and Referrer headers.
            url=self.agent_url+'/owner#'+urlencode({'room':room,'me':me,'code':code})
        body=str(m['body'])
        link = ('\n\nפתיחת התוכנית לבחירה או לאישור: '+url+'\nאין להשיב למייל זה.') if url else ''
        markup='<div dir="rtl" style="font:16px Arial;line-height:1.6;color:#182147;max-width:700px;margin:auto"><h2>Cerebro Capital</h2><p style="white-space:pre-wrap">'+html.escape(body)+'</p>'
        if url: markup+='<a style="display:inline-block;background:#304a9f;color:white;padding:14px 24px;border-radius:8px;text-decoration:none" href="'+html.escape(url,quote=True)+'">פתיחת התוכנית</a><p>אין צורך להשיב למייל.</p>'
        markup+='<p style="color:#64748b">מסחר מדומה בלבד</p></div>'
        try:
            r=httpx.post('https://api.resend.com/emails',headers={'Authorization':'Bearer '+self.mail_key,
                'Idempotency-Key':'cerebro-'+m['id']},json={'from':self.sender,'to':[self.owner],
                'subject':'Cerebro Capital | '+m['title'],'text':body+link,'html':markup},timeout=4)
            r.raise_for_status()
            if not r.json().get('id'): raise BridgeError('notification rejected')
            return True
        except Exception as exc: raise BridgeError(type(exc).__name__) from exc

    def flush(self, room, me, limit=3, deadline=None):
        """Retry durable outbox on later turns. Provider idempotency avoids duplicate sends."""
        if not self.ready: return 0
        _,key,_=market_keys(room,me)
        sent=0
        for _ in range(limit):
            if deadline is not None and time.monotonic()+10>deadline: break
            try:
                raw=self.redis('LINDEX',key,0)
                if not raw: break
                self.send_mail(room,me,json.loads(raw))
                self.redis('LREM',key,1,raw)
                sent+=1
            except Exception as exc:
                print('Notification deferred:',type(exc).__name__)
                break
        return sent
