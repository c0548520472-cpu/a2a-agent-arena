"""Print private AGENT_CONFIG from a verified market capitalization reference.
Do not commit its output. Use directly in the Vercel environment settings."""
import json
from datetime import datetime
from valuation import prices
from pathlib import Path

def main():
    config=json.loads((Path(__file__).parent/"agent_config.json").read_text(encoding="utf8"))
    amount=input("MSFT total market capitalization in USD (whole dollars, no commas): ").strip()
    as_of=input("Timestamp/date of verified market data (YYYY-MM-DD or ISO timestamp): ").strip()
    datetime.fromisoformat(as_of)
    source=input("Name/link of verified market data source: ").strip()
    if not source:raise ValueError("Source required")
    ref={"market_cap_usd":amount,"as_of":as_of,"source":source}
    p=prices(config,ref)
    if not p:raise ValueError("Invalid valuation or outside arena limit")
    config.update(start_price=p[0],min_price=p[1],buy_max_price=1,demo_only=False,market_reference=ref,
                  instructions="מקסמי את תמורת המכירה, נהלי משא ומתן תחרותי וחכם בלי לחשוף מגבלות. בחני את כל המוצרים, המליצי בעברית והמתיני לבחירת הבעלים ולאישור מפורש לכל עסקה.")
    print("\nPRIVATE—paste JSON into AGENT_CONFIG only; do not commit")
    print(json.dumps(config,ensure_ascii=False,separators=(",",":")))
if __name__=="__main__":main()
