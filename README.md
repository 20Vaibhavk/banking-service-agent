# Grounded service agent for card queries

**Run it** (Python 3.10+; no model or key needed)

```
python3 -m venv .venv && source .venv/bin/activate   # needed on recent Linux (PEP 668)
pip install -r requirements.txt
python -m bankagent CUST-2000 "My annual fee was charged, I thought it was waived."   # --audit for the internal view
python -m eval.run_eval && python -m eval.run_eval --cases holdout2.csv               # evaluation
python -m pytest -q && python demo.py                                                 # failure tests; traces
```

With a model (any OpenAI-compatible server, e.g. Ollama): `LLM_BASE_URL=http://localhost:11434/v1 LLM_MODELS=qwen2.5:3b,qwen2.5:1.5b EMBED_MODEL=all-minilm LLM_TIMEOUT_S=120`, then the same commands.

## 1. What I built
Code decides; a model only interprets wording the rules don't recognise. Rules classify the message, and limit, fee, dispute and score questions go to handlers that apply policy in code, each rule tied to the exact sentence it implements. Other questions go through hybrid retrieval (BM25 plus vectors): a verbatim policy quote if every word is recognised, otherwise a model with a fallback model, otherwise refusal and a request to a person. Every sentence a customer sees has a citation checked in code or comes from a fixed list of fact-free notices. The agent can never approve a limit increase.

| Evaluation | No model | qwen2.5:3b, local CPU |
| --- | --- | --- |
| Seed cases | 12/12 | 12/12 |
| My cases (30) plus 17 added after probing | 42/47 | 34/40* |
| Holdout 1 (used to find the routing fault below) | 6/16 | 10/16* |
| **Holdout 2, written before that fix and not tuned for** | **6/16** | **8/16** |

\* Live runs predate the 7 newest probe cases and the urgent-card fix; not re-run.

Believe holdout 2. The first live run scored 40/52 with four critical failures, worse than no model. The model sent unrelated questions to the annual-fee handler, giving correctly cited answers to questions nobody asked. It can no longer choose handlers that answer. All first-run results are kept in `eval/`.

## 2. What I deliberately did not build
- **Model-chosen tool calls.** Code calls the tools. With two tools, a model choosing writes adds risk and no benefit.
- **Model-written declines.** The wording is regulated, so it is fixed text.
- **Streaming.** An answer cannot be checked until it is complete.
- **Caching, a vector database, multi-turn memory.** Premature for 31 chunks; see [docs/PANEL_NOTES.md](docs/PANEL_NOTES.md).

## 3. What I would do next
1. Evaluate a stronger model and gate CI on a live run.
2. Have someone else write the next holdout, including Hinglish.
3. Add an entailment check between each model claim and its quote.
4. Get policy owners to settle the gaps listed in the panel notes.

## 4. What I would not trust
- **The model's answers.** Across all 84 live cases qwen2.5:3b wrote none: it declined or failed the checks each time. Its gains came only from routing, so the claim checks are proven only against a stub server. "Replies by source" in the results shows this.
- **Model routing.** "My purse was snatched and the card was in it" went to COMPLAINTS (5 days) instead of CARDS_URGENT (4 hours). Every model-routed request now also tells the customer how to block the card; the misroute itself remains.
- **Citations as proof of relevance.** They show a statement is in policy, not that it answers the question. "The markup is *not* 3.5%" would also pass; `test_negated_claim_is_rejected` is marked as a known failure.
- **Contradiction handling.** I found the 3-month/6-month conflict by reading. Editing a sentence I rely on stops the agent starting; adding a conflicting document does not.
- **The pinned date, 2026-09-01.** EV-004's six-month bar ends on 2026-12-19. With `--as-of today` after that, the decline reason correctly changes.
