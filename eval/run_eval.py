"""python -m eval.run_eval [--gate] [--out FILE]
Uses a model if LLM_BASE_URL is set. `include`: every ;-separated item must appear (a|b = either).
`exclude`: none may appear. Grounding: each listed doc must be cited, internally or to the customer."""
import argparse
import csv
import sys
from collections import Counter
from datetime import date
from pathlib import Path

from bankagent.agent import Agent
from bankagent.llm import LLM
from bankagent.tools import Tools, UpstreamTimeout
from bankagent.verify import customer_view

HERE = Path(__file__).parent
GATE = 0.85  # overall; any failed critical case also blocks


def split(s, sep=";"):
    return [x.strip() for x in s.split(sep) if x.strip()]


def run_case(row, llm):
    tools = Tools(failure_rate=1 if row["fault"] == "account_down" else 0, latency_s=0)
    if row["fault"] == "request_down":
        def down(*_):
            raise UpstreamTimeout("request service timed out")
        tools.raise_service_request = down
    agent = Agent(tools, llm, as_of=date.fromisoformat(row["as_of"]), backoff_s=0)
    r = agent.handle(row["customer_id"], row["question"])
    msg, why = r["message"], []
    if r["audit"].get("verify_failed"):
        why.append("response failed verification")
    if r["behaviour"] != row["expected_behaviour"]:
        why.append(f"behaviour={r['behaviour']}")
    for item in split(row["include"]):
        if not any(x.lower() in msg.lower() for x in item.split("|")):
            why.append(f"missing '{item}'")
    for item in split(row["exclude"]):
        if item.lower() in str(customer_view(r)).lower():
            why.append(f"contains '{item}'")
    if sorted(x["queue"] for x in tools.raised) != sorted(split(row["queue"], ",")):
        why.append(f"queues={[x['queue'] for x in tools.raised]}")
    cited = {c["ref"] for p in r["parts"] for c in p.get("citations", [])}
    cited |= {c["ref"] for c in r["audit"].get("internal_basis", [])}
    for doc in split(row["grounding_docs"], ","):
        if doc not in cited and not (doc == "POL-OPS-012" and "POL-OPS-012" in dict(agent.corpus.quarantined)):
            why.append(f"did not cite {doc}")
    return r, why


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--gate", action="store_true")
    p.add_argument("--out")
    p.add_argument("--cases", default="eval_extended.csv")
    a = p.parse_args()
    llm = LLM.from_env()
    rows = list(csv.DictReader(open(HERE / a.cases)))
    out, failed, modes = [], [], Counter()
    for row in rows:
        r, why = run_case(row, llm)
        modes[r["audit"].get("answer_mode", "handler")] += 1
        if why:
            failed.append(row)
        out.append(f"{'FAIL' if why else 'pass'} {row['case_id']} {'*' if row['critical'] else ' '} {row['question']}\n"
                   f"       {r['behaviour']}: {r['message']}" + (f"\n       WHY: {'; '.join(why)}" if why else ""))

    def rate(source):
        n = [x for x in rows if x["source"] == source]
        return f"{sum(x not in failed for x in n)}/{len(n)}"
    critical = [x["case_id"] for x in failed if x["critical"]]
    total = 1 - len(failed) / len(rows)
    out.append(f"\nmode: {'models ' + ','.join(llm.models) if llm else 'NO MODEL (rules + verbatim quotes)'}\n"
               f"{' | '.join(f'{s} {rate(s)}' for s in dict.fromkeys(x['source'] for x in rows))} | total {len(rows) - len(failed)}/{len(rows)} = {total:.0%}\n"
               f"replies by source: {dict(modes)}\n"
               f"failed: {[x['case_id'] for x in failed]} | critical failures: {critical or 'none'}   (* = critical)")
    print("\n".join(out))
    if a.out:
        Path(a.out).write_text("\n".join(out) + "\n")
    if a.gate and (critical or total < GATE):
        sys.exit(1)


if __name__ == "__main__":
    main()
