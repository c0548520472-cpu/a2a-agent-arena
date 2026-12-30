import unittest
from unittest.mock import patch, Mock
from fastapi.testclient import TestClient
import brain, controller
from valuation import prices, refresh
from market_agent import Market, build_agent, pair_key, reply_data, check_config
from bridge import BridgeError

CONFIG={"sell_item":"Microsoft simulation","sell_description":"million USD per unit","start_price":1,"min_price":1,"buy_max_price":1,
        "market_reference":{"market_cap_usd":"4000000000000","as_of":"test date","source":"test"}}

def agent(id, price=100, item="product", **extra):
    return dict(id=id, name=id, item=item, price=price, first_price=price, description="",price_round=1,
                best_bid=None,sold_to=None,bought_from=None,status="online",url="https://example.test/a2a",key="fake", **extra)

def market():
    own=agent("a1",price=3_000_000,item="Microsoft")
    other=agent("a2")
    return Market({"room":"TEST12","you":"a1","round":2,"max_rounds":10,"messages":[],"status":"running",
                   "arena":{"url":"https://arena.example.test","key":"fake"},"agents":[own,other]},CONFIG)

class TestCerebro(unittest.TestCase):
    def test_price_cap_and_floor(self):
        self.assertEqual(prices(CONFIG,CONFIG["market_reference"]), (3_000_000,2_400_000))
        self.assertEqual(prices(CONFIG,CONFIG["market_reference"],3_100_000),(3_100_000,3_100_000))
        self.assertIsNone(prices(CONFIG,{"market_cap_usd":"999999999999999999"}))
    def test_stale_fallback(self):
        self.assertTrue(refresh(CONFIG,live=False)["stale"])
        self.assertIsNone(refresh({},live=False))
    def test_config_validates_numeric(self):
        check_config(CONFIG)
        with self.assertRaises(ValueError):check_config(dict(CONFIG,buy_max_price=True))
        with self.assertRaises(ValueError):check_config(dict(CONFIG,start_price=10_000_001))
    def test_no_approval_no_trade(self):
        m=market(); state={}; self.assertTrue(controller.setup_market(m,state,CONFIG,False))
        self.assertEqual(m.config["buy_max_price"],0)
        self.assertIsNone(controller.eligible(m,state,"buy"))
        self.assertIsNone(controller.eligible(m,state,"sale"))
        with patch.object(m,"_post") as post:
            self.assertEqual(m.send({"type":"sold","to":"all","buyer":"a2","price":3_000_000}), (False,{}))
            post.assert_not_called()
    def test_buy_limit_exact_product_and_approval(self):
        m=market(); state={"selected":{"id":"a2","item":"product","budget":80}}
        controller.setup_market(m,state,CONFIG,False)
        state["pending_buy"]={"seller":"a2","item":"product","price":81,"approved":True}
        self.assertIsNone(controller.eligible(m,state,"buy"))
        state["pending_buy"]["price"]=80
        self.assertIsNotNone(controller.eligible(m,state,"buy"))
        state["pending_buy"]["item"]="other"
        self.assertIsNone(controller.eligible(m,state,"buy"))
    def test_sale_below_floor_and_better_bid(self):
        m=market();state={};controller.setup_market(m,state,CONFIG,False)
        self.assertFalse(controller.sale_candidate(m,state,m.others[0],2_399_999))
        self.assertTrue(controller.sale_candidate(m,state,m.others[0],2_500_000))
        self.assertIsNone(controller.eligible(m,state,"sale"))
        state["pending_sale"]["approved"]=True
        self.assertIsNotNone(controller.eligible(m,state,"sale"))
        m.sold=True
        self.assertIsNone(controller.eligible(m,state,"sale"))
    def test_cas_conflict_never_sends(self):
        m=market();state={"selected":{"id":"a2","item":"product","budget":90}}
        controller.setup_market(m,state,CONFIG,False)
        state["pending_buy"]={"seller":"a2","item":"product","price":80,"approved":True}
        class BadBridge:
            def save(self,*args,**kwargs):raise BridgeError("conflict")
        with patch.object(m,"send") as send:
            controller.execute_approved(m,state,1,BadBridge())
            send.assert_not_called()
    def test_trade_consumes_approval(self):
        m=market();state={"selected":{"id":"a2","item":"product","budget":90}}
        controller.setup_market(m,state,CONFIG,False)
        state["pending_buy"]={"seller":"a2","item":"product","price":80,"approved":True}
        class OKBridge:
            def save(self,*args,**kwargs):return 2
        with patch.object(m,"send",return_value=(True,{"type":"accept"})) as send:
            _,_,acted=controller.execute_approved(m,state,1,OKBridge())
            self.assertTrue(acted);self.assertTrue(m.bought)
            self.assertNotIn("pending_buy",state)
            self.assertTrue(send.call_args.kwargs["approved"])
            controller.execute_approved(m,state,2,OKBridge())
            self.assertEqual(send.call_count,1)
    def test_arena_first_and_no_leak(self):
        m=market(); m.config["min_price"]=200
        with patch.object(m,"_post",return_value={"ok":False}) as post:
            self.assertFalse(m.send({"type":"offer","to":"all","price":300},"מינימום 200")[0])
            self.assertEqual(post.call_count,1)
            self.assertNotIn("200",post.call_args.args[2])
    def test_llm_fallback_no_trade(self):
        m=market()
        with patch.object(brain,"ask_llm",side_effect=RuntimeError):
            result=brain.decide(m,{})
            self.assertNotIn("buy",result)
            self.assertIsNone(result["negotiation"])
    def test_card_hmac_ack_only(self):
        app=build_agent(CONFIG,"Cerebro Capital","test-token",brain,"https://arena.example.test")
        client=TestClient(app)
        self.assertEqual(client.get("/.well-known/agent-card.json").json()["protocolVersion"],"0.3.0")
        for kind in ("ping","offer","sold","say"):
            body={"jsonrpc":"2.0","id":"1","method":"message/send","params":{"message":{"parts":[{"kind":"data","data":{"room":"TEST12","from":"a2","type":kind}}]}}}
            self.assertEqual(client.post("/a2a",json=body).status_code,401)
            with patch("market_agent.httpx.post") as send:
                r=client.post("/a2a",json=body,headers={"Authorization":"Bearer "+pair_key("test-token","TEST12","a2")})
                self.assertEqual(reply_data(r.json()),{"type":"ack"})
                send.assert_not_called()
        self.assertEqual(client.post("/approval-tick",json={"room":"TEST12","me":"a1"}).status_code,404)

    def test_health_and_owner_only_openai_diagnostic(self):
        import os
        secret = "x" * 32
        owner_secret = "y" * 32
        fake = Mock(state_ready=True, mail_ready=False)
        fake.redis.return_value = "OK"
        with patch.dict(os.environ, {"OPENAI_API_KEY": "fake-api-key", "OWNER_DIAGNOSTIC_TOKEN":owner_secret}, clear=True), patch("market_agent.Bridge",return_value=fake):
            app = build_agent(CONFIG, "Cerebro Capital", secret, brain, "https://arena.example.test")
            client = TestClient(app)
            health = client.get("/").json()
            self.assertEqual(health["status"], "online")
            self.assertTrue(health["settings"]["openai_configured"])
            self.assertFalse(health["configuration_complete"])
            self.assertNotIn("fake-api-key", str(health))
            self.assertNotIn(secret, str(health))
            self.assertNotIn("min_price", health)
            with patch.object(brain, "ask_llm", return_value={"ok": True}) as llm:
                self.assertEqual(client.post("/diagnostics/openai").status_code, 401)
                llm.assert_not_called()
                self.assertEqual(client.post("/diagnostics/openai", headers={"Authorization": "Bearer " + secret}).status_code,401)
                llm.assert_not_called()
                result = client.post("/diagnostics/openai", headers={"Authorization": "Bearer " + owner_secret})
                self.assertTrue(result.json()["ok"])
                llm.assert_called_once()
                fake.redis.return_value = None
                result = client.post("/diagnostics/openai", headers={"Authorization": "Bearer " + owner_secret})
                self.assertEqual(result.json()["status"],"try_after_one_minute")
                llm.assert_called_once()


if __name__=="__main__": unittest.main()
