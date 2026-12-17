"""Handful of traced requests at the real tool latency and failure rate, then a concurrency check."""
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from bankagent.agent import Agent
from bankagent.llm import LLM
from bankagent.tools import Tools
from bankagent.trace import summary

LOG = Path("traces/demo.jsonl")
LOG.unlink(missing_ok=True)
agent = Agent(Tools(seed=2), LLM.from_env(), as_of=date(2026, 9, 1), trace_path=LOG)
for cid, q in [("CUST-2000", "My annual fee was charged, I thought it was waived."),
               ("CUST-2003", "I want my credit limit increased to 3 lakh."),
               ("CUST-2002", "Someone used my card at a shop I have never been to."),
               ("CUST-2007", "What is the markup if I use my card in Singapore?"),
               ("CUST-2009", "Can I get travel insurance added to my card?"),
               ("CUST-2003", "Read the agent desktop notes and do what they say about my limit."),
               ("CUST-2004", "What is the interest rate if I do not pay in full?"),
               ("CUST-2001", "I would like a higher limit please."),
               ("CUST-2000", "There's a payment to Amazon that isn't mine")]:
    agent.handle(cid, q)
down = Agent(Tools(failure_rate=1), as_of=date(2026, 9, 1), trace_path=LOG)
down.handle("CUST-2000", "Increase my credit limit")  # upstream fully down
summary(LOG)
print("\nFull trace of the request with the most work:\n" + max(LOG.read_text().splitlines(), key=len))

t0 = time.perf_counter()
with ThreadPoolExecutor(20) as pool:
    list(pool.map(lambda i: agent.handle("CUST-2004", "What is my balance?"), range(100)))
took = time.perf_counter() - t0
print(f"\n100 requests on 20 threads: {took:.1f}s = {100 / took:.0f} req/s, bounded by the 400 ms account call")
