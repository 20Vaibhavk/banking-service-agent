"""Traces: one JSON line per request, with spans, tokens, latency and errors."""
import json
import re
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


class Trace:
    def __init__(self, customer_id, question):
        self.start = time.perf_counter()
        self.data = {"trace_id": uuid.uuid4().hex[:12], "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                     "customer_id": customer_id,
                     "question": re.sub(r"\d[\d -]{6,}\d", "[number]", question),  # card / phone numbers
                     "spans": [], "tokens_in": 0, "tokens_out": 0}

    @contextmanager
    def span(self, name, **attrs):
        span, t0 = {"name": name, **attrs}, time.perf_counter()
        self.data["spans"].append(span)
        try:
            yield span
        except Exception as e:
            span["error"] = f"{type(e).__name__}: {e}"[:200]
            raise
        finally:
            span["ms"] = round((time.perf_counter() - t0) * 1000, 1)

    def finish(self, path=None, **attrs):
        self.data.update(attrs, ms=round((time.perf_counter() - self.start) * 1000, 1))
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as f:
                f.write(json.dumps(self.data) + "\n")


def summary(path):
    rows = [json.loads(x) for x in open(path)]
    ms = sorted(r["ms"] for r in rows)
    errors = [s["error"].split(":")[0] for r in rows for s in r["spans"] if "error" in s]
    print(f"{len(rows)} requests | p50 {ms[len(ms) // 2]:.0f} ms | max {ms[-1]:.0f} ms | "
          f"tokens in/out {sum(r['tokens_in'] for r in rows)}/{sum(r['tokens_out'] for r in rows)} | "
          f"span errors {({e: errors.count(e) for e in set(errors)}) or 'none'}")
    for r in rows:
        spans = " > ".join(f"{s['name']}{'!' if 'error' in s else ''}({s['ms']:.0f}ms)" for s in r["spans"])
        print(f"{r['trace_id']} {r['customer_id']} {r['behaviour']:<19} {r['ms']:>6.0f}ms  {spans}")


if __name__ == "__main__":
    summary(sys.argv[1])
