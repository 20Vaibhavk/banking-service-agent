"""python -m bankagent CUST-2000 "My annual fee was charged..." [--audit] [--as-of 2026-09-01]"""
import argparse
import json
from datetime import date

from .agent import Agent
from .llm import LLM
from .verify import customer_view

p = argparse.ArgumentParser()
p.add_argument("customer_id")
p.add_argument("question")
p.add_argument("--audit", action="store_true", help="show the full internal response")
p.add_argument("--as-of", default="2026-09-01", help="the supplied accounts are a snapshot; 'today' uses the real date")
a = p.parse_args()
agent = Agent(llm=LLM.from_env(), trace_path="traces/cli.jsonl",
              as_of=None if a.as_of == "today" else date.fromisoformat(a.as_of))
r = agent.handle(a.customer_id, a.question)
print(json.dumps(r if a.audit else customer_view(r), indent=2))
