"""HITL workflow. Only bridge-verified exact approvals can authorize a trade."""
import secrets
from valuation import MAX_PRICE, prices, refresh
from bridge import BridgeError

def integer(v):
    return type(v) is int and 1 <= v <= MAX_PRICE

def nonce():
    return secrets.token_hex(8).upper()

def mail(title, body):
    return {"title":title, "body":body}

def sale_candidate(m, state, buyer, price):
    if not integer(price) or price < m.config["min_price"] or buyer.get("bought_from") or buyer.get("status") == "dead":
        return []
    old = state.get("pending_sale")
    if old and old["price"] >= price and old.get("buyer") in [o["id"] for o in m.others if not o.get("bought_from") and o.get("status") != "dead"]:
        return []
    code = nonce()
    state["pending_sale"] = {"code":code, "buyer":buyer["id"], "price":price,
                             "approved":False, "round":m.round}
    return [mail("בקשת אישור מכירה", f"מכירת חבילת Microsoft המדומה בלבד.\n"
        f"קונה: {buyer['name']} ({buyer['id']})\nמחיר: {price:,} יחידות = {price*1_000_000:,} דולר\n"
        f"שווי ייחוס: {state.get('reference',{}).get('as_of','לא ידוע')}"
        f"{' (נתון גיבוי/ישן)' if state.get('reference',{}).get('stale') else ''}.\n"
        f"לאישור מדויק של הצעה זו, השיבי בשורה חדשה ראשונה בלבד:\nאשר {code}\n"
        "לאישור אין תוקף אם המחיר, הקונה או מצב העסקה משתנים.")]

def setup_market(m, state, base_config, live):
    ref = refresh(base_config, state.get("reference"), live=live)
    if not ref or base_config.get("demo_only"):
        return False
    p = prices(base_config, ref, state.get("floor",0))
    if p is None:
        return False
    m.config = dict(base_config, start_price=p[0], min_price=p[1])
    state["floor"], state["reference"] = p[1], ref
    selected = state.get("selected") or {}
    m.config["buy_max_price"] = selected["budget"] if integer(selected.get("budget")) else 0
    return True

def round_report(m, state, rankings):
    offers = {o["id"]:o for o in m.offers if integer(o.get("price"))}
    ordered = []
    for r in rankings if isinstance(rankings,list) else []:
        if isinstance(r,dict) and isinstance(r.get("id"),str) and r.get("id") in offers and r["id"] not in [x[0] for x in ordered]:
            ordered.append((r["id"], str(r.get("reason") or "הצעה לבדיקה.")[:350]))
    for i in sorted(offers,key=lambda i:offers[i]["price"]):
        if i not in [x[0] for x in ordered]:
            ordered.append((i,"אין די מידע להערכת כדאיות."))
    top = ordered[:3]
    code = nonce()
    if state.get("selection"):
        state["selection_history"] = (state.get("selection_history",[]) + [state["selection"]])[-6:]
    state["selection"] = {"code":code, "round":m.round,
                         "offers":{i:{"item":offers[i]["item"],"price":offers[i]["price"]} for i,_ in top}}
    lines = [f"סבב {m.round}/{m.max_rounds} – Cerebro Capital",
             "שלוש ההמלצות המובילות (הערכות, לא הבטחת רווח):"]
    for i,reason in top:
        o = offers[i]; lines.append(f"{i} | {o['name']} | {o['item']} | {o['price']:,} יחידות בזירה\n{reason}")
    if not top: lines.append("טרם התקבלו הצעות.")
    lines.append("\nכל ההצעות הזמינות (תיאורי המוכרים הם מידע לא מאומת):")
    for i,o in offers.items():
        lines.append(f"{i} | {o['name']} | {o['item']} | {o['price']:,} | {str(o.get('description',''))[:180]}")
    if top and not m.bought:
        lines += ["\nלבחירה מתוך שלוש ההמלצות והגדרת תקציב שלם (ללא פסיקים), השיבי בשורה הראשונה:",
                  f"בחר {code} {top[0][0]} 500", "החליפי את מזהה הסוכן ואת 500 בסכום הרצוי. זו אינה הוראת רכישה."]
    if m.sold or m.bought: lines.append(f"מצב: מכירה {'בוצעה' if m.sold else 'טרם בוצעה'}, קנייה {'בוצעה' if m.bought else 'טרם בוצעה'}.")
    return mail(f"דוח סבב {m.round}", "\n".join(lines))

def candidate_for_buy(m,state,negotiation):
    selected = state.get("selected") or {}
    if m.bought or not isinstance(negotiation,dict):
        return []
    target = next((o for o in m.offers if o["id"] == selected.get("id") and o["item"] == selected.get("item")),None)
    if target is None or negotiation.get("to") != target["id"]:
        return []
    p = negotiation.get("candidate_price")
    if not integer(p) or not integer(selected.get("budget")) or p > min(selected["budget"],target["price"]):
        return []
    if not state.get("negotiated_round") or state["negotiated_round"] >= m.round:
        return []
    existing = state.get("pending_buy")
    if existing and existing["seller"] == target["id"] and existing["price"] == p:
        return []
    if state.get("last_attempt") == [target["id"],p]:
        return []
    code = nonce()
    state["pending_buy"] = {"code":code, "seller":target["id"],"item":target["item"],
                            "price":p,"approved":False,"round":m.round}
    return [mail("בקשת אישור רכישה", f"מוכר: {target['name']} ({target['id']})\nמוצר: {target['item']}\n"
            f"מחיר מוצע: {p:,} יחידות בזירה\nתקציב שבחרת: {selected['budget']:,}\n"
            f"אישור מאפשר לשלוח בקשת buy מחייבת במחיר המדויק בלבד.\nהשיבי בשורה הראשונה:\nאשר {code}")]

def eligible(m,state,kind):
    p = state.get("pending_"+kind) or {}
    if p.get("approved") is not True or not integer(p.get("price")):
        return None
    if kind=="sale":
        buyer=next((x for x in m.others if x["id"]==p.get("buyer")),None)
        best = m.mine.get("best_bid") or {}
        if (m.sold or not buyer or buyer.get("bought_from") or buyer.get("status")=="dead" or
            p["price"] < m.config["min_price"] or (integer(best.get("price")) and best["price"] > p["price"]
            and any(x["id"]==best.get("by") and not x.get("bought_from") and x.get("status")!="dead" for x in m.others))):
            return None
    else:
        s = state.get("selected") or {}
        target=next((x for x in m.offers if x["id"]==p.get("seller") and x["item"]==p.get("item")),None)
        if (m.bought or not target or s.get("id")!=p.get("seller") or s.get("item")!=p.get("item")
            or not integer(s.get("budget")) or p["price"]>min(s["budget"],target["price"],m.config["buy_max_price"])):
            return None
    return p

def execute_approved(m,state,rev,bridge):
    for kind in ("sale","buy"):
        p = eligible(m,state,kind)
        if p is None: continue
        state.pop("pending_"+kind,None)
        if kind=="buy": state["last_attempt"] = [p["seller"],p["price"]]
        try:
            rev=bridge.save(m.b["room"],m.me,rev,state,events=[f"אישור תקף נוצל: {kind} {p['price']}"])
        except BridgeError:
            return state,rev,False
        if kind=="sale":
            ok,_ = m.send({"type":"sold","to":"all","buyer":p["buyer"],"price":p["price"]},
                          "ההצעה אושרה במפורש על ידי בעלת הסוכן.",approved=True)
            if ok: m.sold=True
            success=ok
        else:
            ok,answer=m.send({"type":"buy","to":p["seller"],"price":p["price"]},
                             "הוגשה בקשת רכישה לאחר אישור מפורש.",approved=True)
            success=bool(ok and answer.get("type")=="accept")
            m.bought=success
        result = f"תוצאת שליחת {kind}: {'התקבלה' if success else 'לא אושרה או נותרה לא ודאית'}"
        try:
            rev=bridge.save(m.b["room"],m.me,rev,state,[mail("תוצאת עסקה",result)], [result])
        except BridgeError:
            print("Result mail deferred; arena status is authoritative.")
        return state,rev,True
    return state,rev,False
