"""A2A plumbing of a market agent. You normally do not need to change this file: your decisions are in brain.py.

Incoming   ping / offer / sold / say   answer "ack"
           buy                         ask brain.answer, reply accept or reject, and tell everyone when sold
           turn                        ask brain.decide, then send the moves directly to the other agents
Every outgoing message is sent to the arena first (so it can be shown), then to the agents.
The limits from agent_config.json are checked here in code, whatever the brain says."""
import hashlib, hmac, re, uuid, time, os
from concurrent.futures import ThreadPoolExecutor
import httpx
from fastapi import FastAPI, Header, HTTPException, Request

import controller
from bridge import Bridge, BridgeError
from valuation import MAX_PRICE

REQUIRED_PRICES = ("start_price", "min_price", "buy_max_price")


def check_config(c):
    if not c.get("sell_item"): raise ValueError("agent_config: sell_item is missing")
    for k in REQUIRED_PRICES:
        if type(c.get(k)) is not int or not 0 < c[k] <= MAX_PRICE: raise ValueError(f"agent_config: {k} must be a positive whole number")
    if c["min_price"] > c["start_price"]: raise ValueError("agent_config: min_price cannot be higher than start_price")


def pair_key(token, room, sender): return hmac.new(token.encode(), f"{room}:{sender}".encode(), hashlib.sha256).hexdigest()


def reply_data(answer):
    return next((p["data"] for p in answer.get("result", {}).get("parts", []) if p.get("kind") == "data"), {})


class Market:
    """The market as this agent sees it, plus the ways to talk to it. Passed to brain.decide and brain.answer."""
    def __init__(self, briefing, config):
        self.b, self.config, self.me = briefing, dict(config), briefing["you"]
        self.deadline = time.monotonic() + 36
        self.round, self.max_rounds, self.messages = briefing["round"], briefing["max_rounds"], briefing["messages"]
        self.mine = next(a for a in briefing["agents"] if a["id"] == self.me)
        self.others = [a for a in briefing["agents"] if a["id"] != self.me]
        self.sold, self.bought = bool(self.mine["sold_to"]), bool(self.mine["bought_from"])
        self.offers = [a for a in self.others if a["item"] and not a["sold_to"] and a["status"] != "dead" and controller.integer(a.get("price"))]     # what can be bought now

    def leaks(self, text):
        """True if the text contains one of the private numbers."""
        public = {str(self.mine["price"]), str(self.config["start_price"])}
        found = {n.replace(",", "") for n in re.findall(r"\d[\d,]*", text)}
        return bool(found & ({str(self.config["min_price"]), str(self.config["buy_max_price"])} - public))

    def _post(self, target, data, text, mid):
        parts = ([{"kind": "text", "text": text}] if text else []) + [{"kind": "data", "data": {"room": self.b["room"], "from": self.me, **data}}]
        remaining = self.deadline - time.monotonic()
        if remaining < 0.5: raise TimeoutError("Turn time exhausted")
        r = httpx.post(target["url"], timeout=min(4, remaining), headers={"Authorization": f"Bearer {target['key']}"}, json={
            "jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "message/send",
            "params": {"message": {"kind": "message", "role": "user", "messageId": mid, "parts": parts}}})
        r.raise_for_status(); return reply_data(r.json())

    def send(self, data, text="", skip=(), approved=False):
        """Send to the arena, then to one agent or to all. Returns (accepted by the arena, reply of a single recipient)."""
        text = str(text)[:500]
        # Preserve the starter's private-limit checks and prevent digit obfuscation.
        # Public prices are carried in structured fields, never arbitrary LLM text.
        if self.leaks(text) or re.search(r"\d|@|https?://|מינימום|תקציב|minimum|budget", text, re.I):
            text = "המהלך נבחר לפי תנאי השוק והכללים." 
        price = data.get("price")
        if data["type"] in ("buy","sold") and not approved: return False, {}
        if data["type"] in ("offer", "sold") and (self.sold or not controller.integer(price) or price < self.config["min_price"]):
            return False, {}
        if data["type"] == "buy" and (self.bought or not controller.integer(price) or price > self.config["buy_max_price"] or data.get("to") not in [o["id"] for o in self.offers]):
            return False, {}
        mid, to = str(uuid.uuid4()), data["to"]
        try:
            if not self._post(self.b["arena"], data, text, mid).get("ok"): return False, {}
        except Exception as e:
            print("Arena report failed:", type(e).__name__)
            return False, {}
        targets = [a for a in self.others if a["status"] != "dead" and a["id"] not in skip and to in ("all", a["id"])]
        def one(a):
            try: return self._post(a, data, text, mid)
            except Exception as e: print(f"could not reach {a['name']}: {type(e).__name__}"); return {}      # one broken agent must not stop the others
        with ThreadPoolExecutor(max_workers=30) as pool: replies = list(pool.map(one, targets))
        return True, replies[0] if to != "all" and replies else {}


def build_agent(config, name, token, brain, arena_url):
    check_config(config)
    if not token: print("AGENT_TOKEN is not set: every message will be refused")
    app = FastAPI(title=name)

    @app.get("/.well-known/agent-card.json")
    def agent_card(request: Request):
        h = request.headers
        base = f"{h.get('x-forwarded-proto', request.url.scheme).split(',')[0]}://{h.get('x-forwarded-host', h.get('host', ''))}{request.scope.get('root_path', '')}"
        return {"name": name, "description": f"Market agent selling: {config['sell_item']}", "version": "3.0", "protocolVersion": "0.3.0",
                "url": f"{base}/a2a", "preferredTransport": "JSONRPC", "capabilities": {"streaming": False},
                "defaultInputModes": ["application/json", "text/plain"], "defaultOutputModes": ["application/json", "text/plain"],
                "skills": [{"id": "trade", "name": "Trade", "description": "Sells one product and buys one product", "tags": ["market"]}],
                "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}, "security": [{"bearer": []}]}

    bridge = Bridge()

    @app.get("/")
    @app.get("/health")
    def health():
        # Only report whether settings are present; never expose their values.
        reference_ready = bool(not config.get("demo_only") and config.get("market_reference"))
        settings = {"openai_configured": bool(os.getenv("OPENAI_API_KEY")),
                    "arena_token_configured": len(token) >= 32,
                    "gmail_bridge_configured": bridge.ready,
                    "market_reference_configured": reference_ready}
        return {"name": name, "status": "online", "simulation_only": True,
                "agent_card": "/.well-known/agent-card.json", "settings": settings,
                "configuration_complete": all(settings.values())}

    @app.post("/diagnostics/openai")
    def openai_diagnostic(authorization: str = Header("")):
        """Owner-only, one small GPT request; no arena, email or trading actions."""
        if len(token) < 32 or not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "bad diagnostic key")
        if not os.getenv("OPENAI_API_KEY"):
            return {"ok": False, "status": "missing_api_key"}
        try:
            result = brain.ask_llm("Return only a JSON object.", 'Return {"ok": true}.')
            return {"ok": result.get("ok") is True, "status": "response_received"}
        except Exception as exc:
            print("GPT diagnostic failed:", type(exc).__name__)
            return {"ok": False, "status": "request_failed", "error_type": type(exc).__name__}

    def get_briefing(room, me):
        r = httpx.get(f"{arena_url}/api/rooms/{room}/briefing", params={"me":me}, timeout=4,
                      headers={"Authorization":f"Bearer {pair_key(token,room,'arena')}"})
        r.raise_for_status()
        return Market(r.json(), config)

    def on_turn(m):
        if m.b.get("status") != "running": return
        try:
            state, rev = bridge.load(m.b["room"],m.me)
            if state.get("last_round") == m.round: return
            if not controller.setup_market(m,state,config,live=True):
                controller_mail = controller.mail("נדרשת הגדרה", "אין שווי שוק תקף או שהגדרת הדוגמה עדיין פעילה. אין מסחר.")
                state["last_round"] = m.round
                bridge.save(m.b["room"],m.me,rev,state,[controller_mail],["אין שווי ייחוס תקף"])
                return
            # Prioritize already signed, exact approvals. Never act on text from a peer.
            state, rev, acted = controller.execute_approved(m,state,rev,bridge)
            if acted: return  # approval action has priority over analysis during this request
            decision = brain.decide(m,state)
            mails = []
            best = m.mine.get("best_bid") or {}
            owner = next((a for a in m.others if a["id"] == best.get("by")),None)
            if not m.sold and owner and controller.integer(best.get("price")):
                mails += controller.sale_candidate(m,state,owner,best["price"])
            negotiation = decision.get("negotiation")
            mails += controller.candidate_for_buy(m,state,negotiation)
            mails.append(controller.round_report(m,state,decision.get("rankings")))
            learn = decision.get("learning")
            if isinstance(learn,str):
                state["learning"] = (state.get("learning",[]) + [learn[:350]])[-4:]
            state["last_round"] = m.round
            events=[f"סבב {m.round}: ניתוח הצעות והפקת דוח",f"שווי ייחוס: {state['reference'].get('as_of')} (גיבוי: {state['reference'].get('stale')})", str(m.messages[-20:])[:9000]]
            rev=bridge.save(m.b["room"],m.me,rev,state,mails,events)
            proposal = decision.get("offer")
            if not m.sold and not acted and time.monotonic() < m.deadline-9:
                price = proposal.get("price") if isinstance(proposal,dict) else None
                text = str(proposal.get("text") or "") if isinstance(proposal,dict) else ""
                if m.mine.get("price") is None:
                    price, text = m.config["start_price"], "הצעת פתיחה לחבילה המדומה לפי שווי הייחוס."
                elif m.mine["price"] < m.config["min_price"]:
                    price,text = m.config["min_price"],"עדכון הצעה בעקבות שווי הייחוס."
                if controller.integer(price) and price >= m.config["min_price"] and price != m.mine.get("price"):
                    ok,_ = m.send({"type":"offer","to":"all","item":m.config["sell_item"],
                                  "description":m.config.get("sell_description",""),"price":price},text)
                    bridge.event(m.b["room"],m.me,f"פרסום/עדכון מחיר {price}: {ok} – {text[:300]}")
                    return  # at most one outbound move, keep within 45 seconds
            selected = state.get("selected") or {}
            if not m.bought and not acted and time.monotonic() < m.deadline-9 and isinstance(negotiation,dict):
                target=next((o for o in m.offers if o["id"]==selected.get("id") and o["item"]==selected.get("item")),None)
                if target and negotiation.get("to")==target["id"] and controller.integer(selected.get("budget")):
                    # Persist evidence of a nonbinding round before asking for a final approval.
                    text=str(negotiation.get("text") or "האם ניתן לשפר את ההצעה?")[:350]
                    ok,_=m.send({"type":"say","to":target["id"]},text)
                    if ok:
                        state["negotiated_round"]=m.round
                        try: bridge.save(m.b["room"],m.me,rev,state,events=[f"משא ומתן מול {target['id']}: {text}"])
                        except BridgeError: pass
        except BridgeError:
            print("Bridge unavailable or concurrent edit; acknowledgement only.")
        except Exception as exc:
            print("Turn failed safely:", type(exc).__name__)

    def on_buy(m, buyer, price):
        # The protocol expects an immediate accept/reject. We never hold it open for email.
        # A later, exact owner's approval may send an arena-validated sold report.
        reply = "תודה, העסקה לא אושרה בשלב זה."
        if not m.sold and controller.integer(price) and m.b.get("status")=="running":
            try:
                state,rev=bridge.load(m.b["room"],m.me)
                if controller.setup_market(m,state,config,live=False) and price >= m.config["min_price"]:
                    recommend, explanation=brain.answer(m,buyer,price)
                    reply=str(explanation)[:400] or reply
                    if recommend:
                        mails=controller.sale_candidate(m,state,buyer,price)
                        if mails:
                            bridge.save(m.b["room"],m.me,rev,state,mails,[f"התקבלה הצעת {buyer['id']}: {price}"])
                    # Wording never falsely promises acceptance.
                    reply="ההצעה נרשמה; היא אינה מאושרת עדיין."
            except Exception as exc:
                print("Bid deferred:",type(exc).__name__)
        # Reject copy is required by the original protocol. Invalid prices are not reported.
        if controller.integer(price):
            m.send({"type":"reject","to":buyer["id"],"price":price},reply,skip=[buyer["id"]])
        return {"type":"reject","price":price},reply

    @app.post("/approval-tick")
    def approval_tick(body: dict, authorization: str = Header("")):
        secret=os.environ.get("CEREBRO_BRIDGE_SECRET","")
        if len(secret)<32 or not hmac.compare_digest(authorization,f"Bearer {secret}"):
            raise HTTPException(401,"bad approval key")
        room,me=str(body.get("room","")),str(body.get("me",""))
        if not re.fullmatch(r"[A-Z0-9]{6}",room) or not re.fullmatch(r"a[0-9]+",me): raise HTTPException(400,"invalid market")
        try:
            m=get_briefing(room,me)
            if m.b.get("status")!="running": return {"ok":True,"finished":m.b.get("status")=="finished"}
            state,rev=bridge.load(room,me)
            if not controller.setup_market(m,state,config,live=False): return {"ok":True,"acted":False}
            _,_,acted=controller.execute_approved(m,state,rev,bridge)
            return {"ok":True,"acted":acted}
        except Exception as exc:
            print("Approval tick deferred:",type(exc).__name__)
            return {"ok":False}

    @app.post("/a2a")
    def a2a(body: dict, authorization: str = Header("")):
        try:
            data = next(p["data"] for p in body["params"]["message"]["parts"] if p.get("kind") == "data")
            room, sender, kind = str(data["room"]), str(data["from"]), data.get("type")
            if not re.fullmatch(r"[A-Z0-9]{6}",room): raise ValueError("invalid room")
        except (KeyError, TypeError, StopIteration, AttributeError, ValueError): raise HTTPException(400, "expected an A2A message with a data part")
        if not token or not hmac.compare_digest(authorization.encode(), f"Bearer {pair_key(token, room, sender)}".encode()): raise HTTPException(401, "bad key")
        if body.get("method") != "message/send": return {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32601, "message": "Method not found"}}
        answer, text = {"type": "ack"}, ""
        if kind == "turn" and sender == "arena": on_turn(Market(data, config))
        elif kind == "buy" and controller.integer(data.get("price")) and sender!="arena":
            try:
                m=get_briefing(room,str(data.get("to")))
                buyer=next((a for a in m.others if a["id"]==sender),None)
                if buyer: answer,text=on_buy(m,buyer,data["price"])
                else: answer,text={"type":"reject","price":data["price"]},"קונה לא מוכר."
            except Exception:
                answer,text={"type":"reject","price":data["price"]},"לא ניתן לאשר את העסקה כעת."
        parts = ([{"kind": "text", "text": text}] if text else []) + [{"kind": "data", "data": answer}]
        return {"jsonrpc": "2.0", "id": body.get("id"), "result": {"kind": "message", "role": "agent", "messageId": str(uuid.uuid4()), "parts": parts}}
    return app

