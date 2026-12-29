import copy
import os
import time
import unittest
from unittest.mock import patch, Mock
from fastapi.testclient import TestClient
import brain, controller
from bridge import Bridge, BridgeError, market_keys
from market_agent import Market, build_agent
from test_cerebro import CONFIG, market, agent

class FakeBridge:
    ready=True
    state_ready=True
    mail_ready=True
    def __init__(self,state): self.state=copy.deepcopy(state);self.rev=0;self.mails=[]
    def load(self, room, me): return copy.deepcopy(self.state),self.rev
    def save(self,room,me,rev,state,mails=(),events=()):
        if rev!=self.rev: raise BridgeError('conflict')
        self.state=copy.deepcopy(state);self.rev+=1;self.mails.extend(mails);return self.rev
    def flush(self,*a,**k):return 0
    def event(self,*a,**k):pass

class PortalTests(unittest.TestCase):
    def setUp(self):
        self.m=market(); self.state={}; controller.setup_market(self.m,self.state,CONFIG,False)
        self.payload={'room':'TEST12','me':'a1'}
    def client(self,state):
        fake=FakeBridge(state)
        with patch('market_agent.Bridge',return_value=fake):
            app=build_agent(CONFIG,'Cerebro Capital','s'*32,brain,'https://arena.example.test')
        return TestClient(app),fake
    def test_round_report_all_products_and_link_only(self):
        for n in range(3,7): self.m.others.append(agent('a'+str(n),price=100+n))
        self.m.offers=self.m.others[:]
        mail=controller.round_report(self.m,self.state,[{'id':'a2','reason':'reason'}])
        self.assertEqual(len(self.state['selection']['offers']),5)
        self.assertEqual(len(mail['action_code']),32)
        self.assertNotIn('השיבי',mail['body'])
        self.assertNotIn(mail['action_code'],mail['body'])
        self.assertIn('a6',mail['body'])
    def test_portal_review_no_sensitive_state_or_action(self):
        mail=controller.round_report(self.m,self.state,[])
        client,fake=self.client(self.state)
        self.payload['code']=mail['action_code']
        page=client.get('/owner')
        self.assertEqual(page.status_code,200)
        self.assertIn('no-referrer',page.headers['referrer-policy'])
        self.assertNotIn(mail['action_code'],page.text)
        self.assertEqual(fake.rev,0)
        self.assertEqual(client.post('/owner/review',json={**self.payload,'code':'0'*32}).status_code,404)
        r=client.post('/owner/review',json=self.payload)
        self.assertEqual(r.status_code,200); self.assertEqual(r.json()['kind'],'select')
        self.assertNotIn('floor',r.json()); self.assertNotIn('code',r.json()); self.assertEqual(fake.rev,0)
    def test_selection_commits_budget_not_trade_and_code_once(self):
        mail=controller.round_report(self.m,self.state,[])
        client,fake=self.client(self.state);self.payload['code']=mail['action_code']
        r=Mock();r.json.return_value=self.m.b
        with patch('market_agent.httpx.get',return_value=r),patch.object(Market,'send') as send:
            bad=client.post('/owner/action',json={**self.payload,'action':'select','offer_id':'a2','budget':0})
            self.assertEqual(bad.status_code,409);self.assertEqual(fake.rev,0)
            ok=client.post('/owner/action',json={**self.payload,'action':'select','offer_id':'a2','budget':70})
            self.assertEqual(ok.status_code,200,ok.text);self.assertEqual(fake.state['selected']['budget'],70)
            self.assertNotIn('pending_buy',fake.state);send.assert_not_called()
            self.assertEqual(client.post('/owner/action',json={**self.payload,'action':'select','offer_id':'a2','budget':80}).status_code,404)
    def test_expired_and_declined_never_approve(self):
        mail=controller.round_report(self.m,self.state,[]); self.payload['code']=mail['action_code']
        self.state['selection']['expires_at']=time.time()-1
        client,fake=self.client(self.state)
        self.assertEqual(client.post('/owner/review',json=self.payload).status_code,404)
        self.state['selection']['expires_at']=time.time()+100
        client,fake=self.client(self.state)
        with patch('market_agent.httpx.get') as fetch:
            self.assertEqual(client.post('/owner/action',json={**self.payload,'action':'decline'}).status_code,200)
            fetch.assert_not_called();self.assertNotIn('selection',fake.state)
    def test_exact_sale_approval_requires_post_and_consumes_code(self):
        mail=controller.sale_candidate(self.m,self.state,self.m.others[0],2_500_000)[0]
        client,fake=self.client(self.state);self.payload['code']=mail['action_code']
        r=Mock();r.json.return_value=self.m.b
        with patch('market_agent.httpx.get',return_value=r),patch.object(Market,'send',return_value=(True,{})) as send:
            self.assertEqual(client.post('/owner/review',json=self.payload).status_code,200)
            send.assert_not_called()
            response=client.post('/owner/action',json={**self.payload,'action':'approve'})
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(send.call_count,1);self.assertTrue(send.call_args.kwargs['approved'])
            self.assertEqual(send.call_args.args[0]['price'],2_500_000)
            self.assertEqual(client.post('/owner/action',json={**self.payload,'action':'approve'}).status_code,404)
    def test_bridge_outgoing_only_no_gmail_and_escaped_content(self):
        env={'UPSTASH_REDIS_REST_URL':'https://example.upstash.io','UPSTASH_REDIS_REST_TOKEN':'redis-token','RESEND_API_KEY':'resend-token','OWNER_EMAIL':'owner@example.test'}
        with patch.dict(os.environ,env,clear=True):
            b=Bridge();self.assertTrue(b.ready)
            r=Mock();r.json.return_value={'id':'test-id'}
            with patch('bridge.httpx.post',return_value=r) as post:
                b.send_mail('TEST12','a1',{'id':'unique','title':'test','body':'<script>evil</script>','action_code':'A'*32})
                self.assertEqual(post.call_args.args[0],'https://api.resend.com/emails')
                data=post.call_args.kwargs['json']; self.assertEqual(data['to'],['owner@example.test'])
                self.assertIn('onboarding@resend.dev',data['from']);self.assertNotIn('<script>',data['html'])
                self.assertIn('/owner#',data['html']);self.assertIn('code='+'A'*32,data['text'])
                self.assertEqual(post.call_args.kwargs['headers']['Idempotency-Key'],'cerebro-unique')
            with patch.object(b,'redis',return_value=-1) as redis:
                with self.assertRaises(BridgeError):b.save('TEST12','a1',0,{},[controller.mail('x','y')])
                self.assertEqual(redis.call_args.args[0],'EVAL')
                self.assertEqual(redis.call_args.args[2],3)
    def test_normalize_gmail_only(self):
        with patch.dict(os.environ, {'OWNER_EMAIL':'  Example123@GMAIL.COM  '}, clear=True):
            self.assertEqual(Bridge().owner, 'example123@gmail.com')
        with patch.dict(os.environ, {'OWNER_EMAIL':'Example123@example.test'}, clear=True):
            self.assertEqual(Bridge().owner, 'Example123@example.test')

    def test_mail_diagnostic_requires_separate_owner_secret(self):
        client,_=self.client(self.state)
        with patch.dict(os.environ,{'OWNER_DIAGNOSTIC_TOKEN':'d'*32},clear=True):
            self.assertEqual(client.post('/diagnostics/email',headers={'Authorization':'Bearer '+'s'*32}).status_code,401)

    def test_unified_diagnostic_is_owner_only_rate_limited_and_no_trades(self):
        client, fake = self.client(self.state)
        fake.redis = Mock(return_value="OK")
        fake.send_mail = Mock(return_value=True)
        page = client.get("/diagnostics")
        self.assertEqual(page.status_code, 200)
        self.assertIn('type="password"', page.text)
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertIn("no-store", client.get("/health").headers["cache-control"])
        with patch.dict(os.environ, {"OWNER_DIAGNOSTIC_TOKEN":"d"*32, "OPENAI_API_KEY":"test"}, clear=True), patch.object(brain,"ask_llm",return_value={"ok":True}) as llm, patch.object(Market,"send") as trade:
            self.assertEqual(client.post("/diagnostics/check",headers={"Authorization":"Bearer "+"s"*32}).status_code,401)
            llm.assert_not_called()
            fake.redis.assert_not_called()
            fake.send_mail.assert_not_called()
            auth={"Authorization":"Bearer "+"d"*32}
            result=client.post("/diagnostics/check",headers=auth)
            self.assertEqual(result.status_code,200)
            self.assertEqual(result.json()["redis"],"connected")
            self.assertEqual(result.json()["mail"],"provider_accepted")
            self.assertTrue(result.json()["gpt"]["ok"])
            fake.send_mail.assert_called_once()
            llm.assert_called_once()
            fake.redis.return_value=None
            self.assertEqual(client.post("/diagnostics/check",headers=auth).json()["redis"],"try_after_one_minute")
            fake.send_mail.assert_called_once()
            llm.assert_called_once()
            trade.assert_not_called()

if __name__=='__main__':unittest.main()
