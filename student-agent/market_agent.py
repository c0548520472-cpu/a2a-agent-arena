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
from fastapi.responses import HTMLResponse, JSONResponse

import controller
from bridge import Bridge, BridgeError
from valuation import MAX_PRICE
from owner_portal import PORTAL_HTML, PORTAL_HEADERS, DIAGNOSTIC_HTML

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
        # A real seller may need its own LLM call to answer a buy. Information
        # messages and the arena itself still have the short ACK timeout.
        timeout = 20 if data.get("type") == "buy" and target is not self.b["arena"] else 4
        r = httpx.post(target["url"], timeout=min(timeout, remaining), headers={"Authorization": f"Bearer {target['key']}"}, json={
            "jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "message/send",
            "params": {"message": {"kind": "message", "role": "user", "messageId": mid, "parts": parts}}})
        r.raise_for_status(); return reply_data(r.json())

    def safe_text(self, text, fallback="המהלך נבחר לפי תנאי השוק והכללים."):
        """Public reasons must contain Hebrew and never expose numeric limits or links."""
        text = str(text).strip()[:500]
        if (not re.search(r"[א-ת]", text) or self.leaks(text)
                or re.search(r"\d|@|https?://|מינימום|תקציב|רצפת מחיר|תקרת מחיר|minimum|budget|price floor|spending limit|reservation price", text, re.I)):
            return fallback
        return text

    def send(self, data, text="", skip=(), approved=False):
        """Send to the arena, then to one agent or to all. Returns (accepted by the arena, reply of a single recipient)."""
        text = self.safe_text(text)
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
                    "state_store_configured": bridge.state_ready,
                    "notifications_configured": bridge.mail_ready,
                    "market_reference_configured": reference_ready}
        return JSONResponse({"name": name, "status": "online", "simulation_only": True,
                "agent_card": "/.well-known/agent-card.json", "settings": settings,
                "configuration_complete": all(settings.values())}, headers={"Cache-Control": "no-store, max-age=0"})

    @app.post("/diagnostics/openai")
    def openai_diagnostic(authorization: str = Header("")):
        """Only the separate owner's key can trigger a billable diagnostic."""
        secret = os.getenv("OWNER_DIAGNOSTIC_TOKEN", "")
        if len(secret) < 32 or not hmac.compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
            raise HTTPException(401, "bad diagnostic key")
        if not bridge.state_ready:
            return {"ok": False, "status": "missing_settings"}
        try:
            if not bridge.redis("SET", "cc:v2:diagnostic-email", "1", "NX", "EX", 60):
                return {"ok": False, "status": "try_after_one_minute"}
        except BridgeError:
            return {"ok": False, "status": "connection_failed"}
        return check_gpt()

    def check_gpt():
        if not os.getenv("OPENAI_API_KEY"):
            return {"ok": False, "status": "missing_api_key"}
        try:
            result = brain.ask_llm("Return only a JSON object.", 'Return {"ok": true}.')
            return {"ok": result.get("ok") is True, "status": "response_received"}
        except Exception as exc:
            print("GPT diagnostic failed:", type(exc).__name__)
            return {"ok": False, "status": "request_failed", "error_type": type(exc).__name__}

    @app.post("/diagnostics/email")
    def email_diagnostic(authorization: str = Header("")):
        # The owner-only diagnostic never accepts arbitrary recipient/address/body.
        secret=os.getenv("OWNER_DIAGNOSTIC_TOKEN", "")
        if len(secret)<32 or not hmac.compare_digest(authorization.encode(),f"Bearer {secret}".encode()):
            raise HTTPException(401,"bad diagnostic key")
        if not bridge.ready: return {"ok":False,"status":"missing_settings"}
        try:
            if not bridge.redis('SET','cc:v2:diagnostic-email','1','NX','EX',60):
                return {"ok":False,"status":"try_after_one_minute"}
            bridge.send_mail('TEST00','a0',{"id":uuid.uuid4().hex,"title":"בדיקת שליחת מייל עצמאית",
                "body":"הסוכן Cerebro Capital שלח הודעת בדיקה באמצעות שירות מייל עצמאי. הוא אינו מחובר לתיבת Gmail שלך. לא בוצעה שום עסקה."})
            return {"ok":True,"status":"provider_accepted"}
        except BridgeError:
            return {"ok":False,"status":"delivery_failed"}

    @app.get("/diagnostics", response_class=HTMLResponse)
    def diagnostic_page():
        return HTMLResponse(DIAGNOSTIC_HTML, headers=PORTAL_HEADERS)

    @app.post("/diagnostics/check")
    def diagnostic_check(authorization: str = Header("")):
        """Single owner-authorized check; no arena or trade operations."""
        secret = os.getenv("OWNER_DIAGNOSTIC_TOKEN", "")
        if len(secret) < 32 or not hmac.compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
            raise HTTPException(401, "bad diagnostic key")
        result = {"redis": "missing_settings", "mail": "not_checked", "gpt": {"ok": False, "status": "not_checked"}}
        if not bridge.state_ready:
            return result
        try:
            if not bridge.redis("SET", "cc:v2:diagnostic-email", "1", "NX", "EX", 60):
                result["redis"] = "try_after_one_minute"
                return result
            result["redis"] = "connected"
        except BridgeError:
            result["redis"] = "connection_failed"
            return result
        if bridge.mail_ready:
            try:
                bridge.send_mail("TEST00", "a0", {"id": uuid.uuid4().hex,
                    "title": "בדיקת שליחת מייל עצמאית",
                    "body": "הסוכן Cerebro Capital שלח הודעת בדיקה. אין לו גישה לתיבת Gmail שלך ולא בוצעה שום עסקה."})
                result["mail"] = "provider_accepted"
            except BridgeError:
                result["mail"] = "delivery_failed"
        else:
            result["mail"] = "missing_settings"
        result["gpt"] = check_gpt()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    def get_briefing(room, me):
        r = httpx.get(f"{arena_url}/api/rooms/{room}/briefing", params={"me":me}, timeout=4,
                      headers={"Authorization":f"Bearer {pair_key(token,room,'arena')}"})
        r.raise_for_status()
        return Market(r.json(), config)

    def on_turn(m):
        if m.b.get("status") != "running" or not bridge.ready: return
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
            review = decision.get("sale_review")
            if not m.sold and owner and controller.integer(best.get("price")) and isinstance(review,dict) and review.get("recommend") is True:
                mails += controller.sale_candidate(m,state,owner,best["price"],review.get("reason"))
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
                if controller.integer(price) and controller.integer(m.mine.get("price")) and price < m.mine["price"]:
                    # At most a five-percent downward change in a round. The private
                    # price floor remains a separate, non-negotiable guard.
                    step_floor = (m.mine["price"] * 95 + 99) // 100
                    if price < step_floor and price >= m.config["min_price"]:
                        price, text = step_floor, "המחיר הותאם בהדרגה בהתאם להצעות בשוק."
                if (controller.integer(price) and price >= m.config["min_price"]
                        and price != m.mine.get("price")
                        and not (isinstance(negotiation,dict) and (state.get("selected") or {}).get("id") == negotiation.get("to")
                                 and negotiation.get("to") and not state.get("negotiated_round")
                                 and m.mine.get("price") is not None and m.mine["price"] >= m.config["min_price"])):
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
        finally:
            bridge.flush(m.b["room"],m.me,deadline=m.deadline)

    def on_buy(m, buyer, price):
        # The protocol expects an immediate accept/reject. We never hold it open for email.
        # A later, exact owner's approval may send an arena-validated sold report.
        reply = ("המוצר כבר נמכר." if m.sold else "תודה, המחיר אינו מתאים בשלב זה." if controller.integer(price) and price < config["min_price"]
                 else "תודה, העסקה לא אושרה בשלב זה.")
        if not m.sold and controller.integer(price) and m.b.get("status")=="running" and bridge.ready:
            try:
                state,rev=bridge.load(m.b["room"],m.me)
                market_ready = controller.setup_market(m,state,config,live=False)
                if market_ready and price < m.config["min_price"]:
                    reply = "תודה על ההצעה, המחיר אינו מתאים בשלב זה."
                elif market_ready and time.monotonic() < m.deadline - 10:
                    recommend, explanation=brain.answer(m,buyer,price)
                    reason = m.safe_text(explanation, "ההצעה נבחנה בהתאם לתנאי השוק.")
                    # Never let the natural-language answer contradict the protocol.
                    if re.search(r"מאשר(?:ת)? את|מסכימ(?:ה|ים)|עסקה סגורה|מכרתי|נמכר|I accept|deal is closed|sold to you", reason, re.I):
                        reason = "ההצעה נבחנה בהתאם לתנאי השוק."
                    if recommend:
                        mails=controller.sale_candidate(m,state,buyer,price,reason)
                        if mails:
                            bridge.save(m.b["room"],m.me,rev,state,mails,[f"התקבלה הצעת {buyer['id']}: {price} – {reason}"])
                    # Keep the model's actual reason, but explicitly reject until approval.
                    reply=m.safe_text("אין אישור לעסקה בשלב זה. "+reason, "ההצעה נבחנה; העסקה לא אושרה.")
            except Exception as exc:
                print("Bid deferred:",type(exc).__name__)
        # Reject copy is required by the original protocol. Invalid prices are not reported.
        if controller.integer(price):
            m.send({"type":"reject","to":buyer["id"],"price":price},reply,skip=[buyer["id"]])
        if bridge.ready:
            bridge.flush(m.b["room"],m.me,limit=1,deadline=m.deadline)
        return {"type":"reject","price":price},reply

    @app.get("/owner",response_class=HTMLResponse)
    def owner_portal():
        return HTMLResponse(PORTAL_HTML,headers=PORTAL_HEADERS)

    def owner_error(status, message):
        return JSONResponse({"detail":message},status_code=status,headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})

    def owner_payload(body):
        room,me,code=(body.get(k) for k in ("room","me","code"))
        if not all(isinstance(v,str) for v in (room,me,code)) or not all((re.fullmatch(r"[A-Z0-9]{6}",room),re.fullmatch(r"a[0-9]{1,8}",me),re.fullmatch(r"[A-F0-9]{32}",code))):
            raise ValueError("invalid link")
        return room,me,code

    @app.post("/owner/review")
    def owner_review(body: dict):
        try:
            room,me,code=owner_payload(body)
            state,_=bridge.load(room,me)
            kind,entry=controller.owner_request(state,code)
            if not entry: return owner_error(404,"הקישור אינו תקף או שכבר נוצל.")
            if kind=="select":
                order=entry.get("rankings",[])
                offers=[{"id":i, **o, "recommended":i in order} for i,o in entry["offers"].items()]
                offers.sort(key=lambda o: (o["id"] not in order, order.index(o["id"]) if o["id"] in order else o["price"]))
                data={"kind":kind,"offers":offers,"round":entry["round"]}
            else:
                cid=entry.get("buyer") or entry.get("seller")
                data={"kind":kind,"counterparty":entry.get("counterparty_name",cid)+" ("+cid+")","item":entry.get("item",config["sell_item"]),"price":entry["price"],"round":entry["round"]}
            return JSONResponse(data,headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})
        except ValueError: return owner_error(400,"קישור לא תקין.")
        except Exception: return owner_error(503,"התוכנית עדיין אינה זמינה. נסי שוב מאוחר יותר.")

    @app.post("/owner/action")
    def owner_action(body: dict):
        try:
            room,me,code=owner_payload(body)
            action=body.get("action")
            state,rev=bridge.load(room,me)
            kind,entry=controller.owner_request(state,code)
            if not entry: return owner_error(404,"הקישור אינו תקף או שכבר נוצל.")
            if action=="decline":
                controller.consume_owner_request(state,code,action)
                bridge.save(room,me,rev,state,events=["הבקשה נדחתה בתוכנית"])
                return JSONResponse({"ok":True,"message":"הבקשה נדחתה. לא נשלחה הוראת מסחר."},headers={"Cache-Control":"no-store"})
            if not bridge.ready: return owner_error(503,"שירותים נדרשים עדיין אינם מוגדרים.")
            if not token: return owner_error(503,"החיבור לזירה עדיין לא הוגדר.")
            m=get_briefing(room,me)
            if m.b.get("status")!="running": return owner_error(409,"הזירה אינה פעילה. לא ניתן לבצע את ההחלטה.")
            if not controller.setup_market(m,state,config,live=False): return owner_error(409,"נתון השווי אינו תקף.")
            oid,budget=body.get("offer_id"),body.get("budget")
            if kind=="select" and action=="select":
                offered=entry["offers"].get(oid) if isinstance(oid,str) else None
                if m.bought or not offered or not controller.integer(budget) or not any(x["id"]==oid and x["item"]==offered["item"] for x in m.offers):
                    return owner_error(409,"המוצר או התקציב אינם תקפים עוד. בחרי מהצעה עדכנית.")
            result=controller.consume_owner_request(state,code,action,oid,budget)
            if not result: return owner_error(400,"הפעולה אינה תקפה לבקשה זו.")
            if result=="approved" and not controller.eligible(m,state,kind):
                return owner_error(409,"תנאי העסקה השתנו. לא נשלחה הוראת מסחר.")
            rev=bridge.save(room,me,rev,state,events=["החלטת בעלת הסוכן נשמרה בתוכנית: "+result])
            if result=="approved":
                _,_,acted=controller.execute_approved(m,state,rev,bridge,only_kind=kind)
                bridge.flush(room,me,limit=2,deadline=m.deadline)
                message="האישור התקבל והסוכן ניסה לבצע את הפעולה בזירה. בדקי את הודעת התוצאה ואת הזירה." if acted else "האישור נשמר. הסוכן יבדוק אותו שוב בתור הבא; עוד לא הושלמה עסקה."
            else: message="המוצר והתקציב נשמרו. הסוכן ינהל משא ומתן; רכישה מחייבת תדרוש אישור נוסף."
            return JSONResponse({"ok":True,"message":message},headers={"Cache-Control":"no-store"})
        except ValueError: return owner_error(400,"בקשה לא תקינה.")
        except BridgeError: return owner_error(409,"הנתונים השתנו או ששירות האחסון אינו זמין; יש לפתוח את הבקשה שוב.")
        except Exception as exc:
            print("Owner action deferred:",type(exc).__name__)
            return owner_error(503,"לא ניתן להשלים את הפעולה כעת. לא ניתנה הבטחה לביצוע עסקה.")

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
        elif kind == "buy":
            if not controller.integer(data.get("price")) or sender == "arena":
                answer,text={"type":"reject"},"בקשת הרכישה אינה תקינה."
            else:
                buy_deadline = time.monotonic() + 23
                try:
                    target = data.get("to")
                    if not isinstance(target, str) or not re.fullmatch(r"a[0-9]{1,8}", target):
                        raise ValueError("invalid target")
                    m=get_briefing(room,target)
                    m.deadline=min(m.deadline,buy_deadline)
                    buyer=next((a for a in m.others if a["id"]==sender),None)
                    if buyer: answer,text=on_buy(m,buyer,data["price"])
                    else: answer,text={"type":"reject","price":data["price"]},"קונה לא מוכר."
                except Exception:
                    answer,text={"type":"reject","price":data["price"]},"לא ניתן לאשר את העסקה כעת."
        parts = ([{"kind": "text", "text": text}] if text else []) + [{"kind": "data", "data": answer}]
        return {"jsonrpc": "2.0", "id": body.get("id"), "result": {"kind": "message", "role": "agent", "messageId": str(uuid.uuid4()), "parts": parts}}
    return app

