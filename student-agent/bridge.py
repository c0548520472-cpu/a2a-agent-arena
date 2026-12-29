"""Authenticated, durable state and mail queue via the owner's Google Apps Script."""
import hashlib
import hmac
import json
import os
import secrets
import time
import httpx

class BridgeError(RuntimeError):
    pass

class Bridge:
    def __init__(self):
        self.url = os.getenv("CEREBRO_BRIDGE_URL", "")
        self.secret = os.getenv("CEREBRO_BRIDGE_SECRET", "")
        self.ready = bool(self.url.startswith("https://script.google.com/macros/s/") and len(self.secret) >= 32)

    def call(self, op, **fields):
        if not self.ready:
            raise BridgeError("Email bridge not configured")
        payload = json.dumps({"op": op, "ts": int(time.time()), "nonce": secrets.token_hex(12), **fields},
                             ensure_ascii=False, separators=(",", ":"))
        signature = hmac.new(self.secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        try:
            r = httpx.post(self.url, json={"payload":payload,"signature":signature}, timeout=5, follow_redirects=True)
            r.raise_for_status()
            result = r.json()
            if result.get("ok") is not True:
                raise BridgeError(str(result.get("error") or "bridge failed"))
            return result
        except Exception as exc:
            raise BridgeError(type(exc).__name__) from exc

    def load(self, room, me):
        result = self.call("load", room=room, me=me)
        return result["state"], result["rev"]

    def save(self, room, me, rev, state, mails=(), events=()):
        return self.call("save", room=room, me=me, rev=rev, state=state, mails=list(mails), events=list(events))["rev"]

    def event(self, room, me, message):
        try:
            self.call("event", room=room, me=me, event=str(message)[:1200])
        except BridgeError:
            print("Audit bridge unavailable")
