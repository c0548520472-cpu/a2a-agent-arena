"""Vercel entry point. No credentials or real pricing in the repository."""
import json, os, pathlib
import brain
from market_agent import build_agent

config = json.loads(os.environ.get("AGENT_CONFIG") or (pathlib.Path(__file__).parent / "agent_config.json").read_text(encoding="utf-8"))
app = build_agent(config, os.environ.get("AGENT_NAME", "Cerebro Capital"), os.environ.get("AGENT_TOKEN", ""), brain,
                  os.environ.get("ARENA_URL", "https://a2a-agent-arena.vercel.app").rstrip("/"))
