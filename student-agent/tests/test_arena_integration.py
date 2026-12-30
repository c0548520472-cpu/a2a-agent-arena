"""Offline, end-to-end contract tests against the unmodified lecturer arena engine.
No real arena, live GPT, Redis, email or actual trade is contacted.
"""
import copy
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
import httpx
from fastapi.testclient import TestClient
import brain
import controller
from bridge import BridgeError
from market_agent import Market, build_agent, pair_key, reply_data
from test_cerebro import CONFIG, market
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from orchestrator.engine import Arena, new_room, pair_key as arena_key

SCENARIO = {"limits":{"max_rounds":10,"turn_timeout_sec":45,"max_failures":2,"min_agents":2,"max_agents":12}, "idle_rounds":3}
TOKEN = "a" * 64
PEER_TOKEN = "b" * 64
BASE = "https://arena.example.test"
SELF = "https://cerebro.example.test/a2a"
PEER = "https://other.example.test/a2a"

class MemoryBridge:
    state_ready = mail_ready = ready = True
    def __init__(self):
        self.state = {}; self.rev = 0; self.mails = []; self.events = []
    def load(self, room, me):
        return copy.deepcopy(self.state), self.rev
    def save(self, room, me, rev, state, mails=(), events=()):
        if rev != self.rev: raise BridgeError("conflict")
        self.state = copy.deepcopy(state); self.rev += 1
        self.mails.extend(copy.deepcopy(list(mails))); self.events.extend(events)
        return self.rev
    def flush(self, *args, **kwargs): return 0
    def event(self, room, me, message):
        self.events.append(message)

def rpc(data, text="", mid="request"):
    return {"jsonrpc":"2.0","id":mid,"method":"message/send",
            "params":{"message":{"kind":"message","role":"user","messageId":mid,
                "parts":([{"kind":"text","text":text}] if text else [])+[{"kind":"data","data":data}]}}}

def response(url, data):
    return httpx.Response(200, json=data, request=httpx.Request("POST",url))

def rpc_reply(data):
    return {"jsonrpc":"2.0","id":"r","result":{"kind":"message","role":"agent","messageId":"m","parts":[{"kind":"data","data":data}]}}

class ContractTests(unittest.TestCase):
    def setUp(self):
        self.st = new_room(SCENARIO)
        self.arena = Arena(self.st)
        self.me = self.arena.register("Cerebro Capital",SELF,TOKEN)
        self.peer = self.arena.register("Test peer",PEER,PEER_TOKEN)
        self.room = self.st["code"]
        self.st.update(status="running",round=1)
        self.bridge = MemoryBridge()
        with patch("market_agent.Bridge",return_value=self.bridge):
            self.client = TestClient(build_agent(dict(CONFIG, sell_item="Microsoft simulation", sell_description="Simulation only",
                                                      instructions="בקשי לשפר את המחיר"),"Cerebro Capital",TOKEN,brain,BASE))
        # The peer makes a standard arena-validated public offer.
        self.assertIsNone(self.arena.receive(self.peer, {"type":"offer","to":"all","item":"product","price":100},"מוצר למכירה","peer-offer"))
        self.direct = []

    def arena_get(self, url, params, headers, **kwargs):
        self.assertEqual(url, f"{BASE}/api/rooms/{self.room}/briefing")
        self.assertEqual(params["me"],self.me)
        self.assertEqual(headers["Authorization"],"Bearer "+arena_key(TOKEN,self.room,"arena"))
        return response(url,self.arena.briefing(self.me,BASE))

    def transport(self, url, headers, json, **kwargs):
        msg=json["params"]["message"]
        data=next(p["data"] for p in msg["parts"] if p["kind"]=="data")
        text=next((p["text"] for p in msg["parts"] if p["kind"]=="text"),"")
        self.assertEqual(data["from"],self.me)
        self.assertEqual(data["room"],self.room)
        if url.startswith(BASE):
            self.assertEqual(headers["Authorization"],"Bearer "+arena_key(self.st["secret"],self.room,self.me))
            reason=self.arena.receive(self.me,data,text,msg["messageId"])
            return response(url,rpc_reply({"type":"ack","ok":reason is None}))
        self.assertEqual(url,PEER)
        self.assertEqual(headers["Authorization"],"Bearer "+arena_key(PEER_TOKEN,self.room,self.me))
        self.assertIn(msg["messageId"],self.st["seen"],"A2A must be reported to arena before peer")
        self.direct.append((data["type"],text))
        if data["type"]=="buy":
            self.assertGreater(kwargs["timeout"],4,"other agents may need an LLM call")
            reason=self.arena.receive(self.peer,{"type":"sold","to":"all","buyer":self.me,"price":data["price"]},
                                      "המחיר מתאים לי","peer-sold")
            self.assertIsNone(reason)
            return response(url,rpc_reply({"type":"accept","price":data["price"]}))
        return response(url,rpc_reply({"type":"ack"}))

    def turn(self):
        data={**self.arena.briefing(self.me,BASE),"from":"arena","type":"turn"}
        r=self.client.post("/a2a",json=rpc(data,mid="turn"+str(self.st["round"])),
                           headers={"Authorization":"Bearer "+pair_key(TOKEN,self.room,"arena")})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(reply_data(r.json()),{"type":"ack"})

    def owner(self, entry, action, **extra):
        data={"room":self.room,"me":self.me,"code":entry["code"],"action":action,**extra}
        r=self.client.post("/owner/action",json=data)
        self.assertEqual(r.status_code,200,r.text)
        return r

    def test_complete_two_trades_only_after_owner_approval(self):
        def model_decide(m,state):
            chosen=state.get("selected")
            return {"offer":None,"rankings":[{"id":self.peer,"reason":"מוצר שימושי במחיר ראוי לבדיקה."}],
                    "negotiation":{"to":self.peer,"text":"האם ניתן לשפר את ההצעה?","candidate_price":80} if chosen else None,
                    "learning":"הסוכן ממתין להחלטת בעלת הסוכן."}
        with patch("market_agent.httpx.get",side_effect=self.arena_get),patch("market_agent.httpx.post",side_effect=self.transport),patch.object(brain,"decide",side_effect=model_decide),patch.object(brain,"answer",return_value=(True,"ההצעה ראויה לבחינה ביחס לשוק.")):
            self.turn()
            self.assertEqual(self.arena.market[self.me]["price"],3_000_000)
            self.assertEqual(self.arena.trades,[])
            selection=copy.deepcopy(self.bridge.state["selection"])
            self.owner(selection,"select",offer_id=self.peer,budget=90)
            self.assertEqual(self.arena.trades,[])
            self.st.update(round=2,reports={})
            self.turn()
            self.assertIn("say",[kind for kind,_ in self.direct])
            self.assertEqual(self.arena.trades,[])
            self.st.update(round=3,reports={})
            self.turn()
            buy=copy.deepcopy(self.bridge.state["pending_buy"])
            self.assertEqual(buy["price"],80)
            self.assertEqual(self.arena.trades,[])
            self.owner(buy,"approve")
            self.assertEqual(self.arena.purchase_of(self.me)["price"],80)
            self.assertIsNone(self.arena.sale_of(self.me))
            self.assertEqual(len(self.arena.trades),1)
            # A peer reports its purchase proposal to the arena first.
            self.assertIsNone(self.arena.receive(self.peer,{"type":"buy","to":self.me,"price":2_500_000},"רוצה לדון בהצעה","peer-buy"))
            body=rpc({"room":self.room,"from":self.peer,"type":"buy","to":self.me,"price":2_500_000})
            auth={"Authorization":"Bearer "+pair_key(TOKEN,self.room,self.peer)}
            r=self.client.post("/a2a",json=body,headers=auth)
            self.assertEqual(reply_data(r.json())["type"],"reject")
            self.assertIn("ההצעה ראויה לבחינה ביחס לשוק",r.text)
            self.assertEqual(len(self.arena.trades),1,"No owner approval, no sale")
            sale=copy.deepcopy(self.bridge.state["pending_sale"])
            self.owner(sale,"approve")
            self.assertEqual(self.arena.sale_of(self.me)["price"],2_500_000)
            self.assertTrue(self.arena.done(self.me))
            self.assertEqual(len(self.arena.trades),2)
            retry=self.client.post("/owner/action",json={"room":self.room,"me":self.me,"code":sale["code"],"action":"approve"})
            self.assertEqual(retry.status_code,404)
            self.assertEqual(len(self.arena.trades),2)

    def test_invalid_buy_never_acknowledged_as_valid(self):
        r=self.client.post("/a2a",json=rpc({"room":self.room,"from":self.peer,"type":"buy","to":self.me,"price":False}),
                           headers={"Authorization":"Bearer "+pair_key(TOKEN,self.room,self.peer)})
        self.assertEqual(reply_data(r.json())["type"],"reject")

    def test_model_context_does_not_include_private_limits(self):
        m=market()
        m.config.update(min_price=2468135,buy_max_price=123457)
        state={"selected":{"id":"a2","item":"product","budget":123457}}
        context=json.dumps(brain.public_market(m,state))
        self.assertNotIn("2468135",context)
        self.assertNotIn("123457",context)
        self.assertIn("asking_price_within_approved_limit",context)
        self.assertIn("כיוון אסטרטגי",brain.system_prompt({"instructions":"כיוון אסטרטגי"}))
        self.assertNotIn("123457",brain.system_prompt({"instructions":"תקציב 123457"}))
        self.assertEqual(m.safe_text("minimum is 2468135"),"המהלך נבחר לפי תנאי השוק והכללים.")
        self.assertEqual(m.safe_text("הצעה מבוססת ומעניינת."),"הצעה מבוססת ומעניינת.")

    def test_gradual_concession_and_no_below_floor(self):
        with patch("market_agent.httpx.get",side_effect=self.arena_get),patch("market_agent.httpx.post",side_effect=self.transport),patch.object(brain,"decide",return_value={"offer":{"price":2_500_000,"text":"המחיר מותאם לאינדיקציות בשוק."},"rankings":[],"negotiation":None}):
            self.turn()
            self.st.update(round=2,reports={})
            self.turn()
            self.assertEqual(self.arena.market[self.me]["price"],2_850_000)
            with patch.object(brain,"decide",return_value={"offer":{"price":1,"text":"הנחה"},"rankings":[],"negotiation":None}):
                self.st.update(round=3,reports={})
                self.turn()
                self.assertEqual(self.arena.market[self.me]["price"],2_850_000)

if __name__=="__main__": unittest.main()
