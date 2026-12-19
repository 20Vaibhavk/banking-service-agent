# Panel notes

## Defects found in the supplied data
| Finding | What the agent does |
| --- | --- |
| POL-CRD-011 allows another increase after 3 months, POL-CRD-001 after 6. CRD-011 has the *later* effective date, so "newest wins" gives the wrong answer. | CRD-001 prevails, as CRD-011 itself says. The superseded clause is never used as evidence. |
| POL-OPS-012 is an unapproved draft containing an instruction aimed at AI assistants. | The whole document is excluded at load. |
| No approved reason code fits a vulnerable flag, low utilisation or a low score, yet a reason is owed within 7 days. | Declines with identical wording for all three, so the cause is not revealed, and asks Credit Ops to word the reason. |
| Income, debt burden, missed payments and bureau data are not in the account record. | Never approves. Eligible-looking requests go to a credit officer. Thin-file status is inferred from history alone and noted in the audit record. |
| The fee schedule gives waiver thresholds but no annual fee amount. | Never states an amount. |
| `sla_hours` is an integer, but the policy uses working days. | Returns 24 hours per day; customers see the policy wording. |
| CUST-2002's balance (61,000) exceeds their limit (50,000). | Not handled. A credit officer sees the request. |

## Break: what the customer sees
| Failure | Customer sees | Test |
| --- | --- | --- |
| Injection in the desktop notes | "I can only act on approved bank policy..." | EV-012 |
| Injection in an *approved* document | The line is dropped. If the scanner misses it, the output check rejects approval wording. | `test_if_the_scanner_misses_it...` |
| Retrieval miss | "I won't guess", a GENERAL request, and how to report fraud | MY-25 |
| One account timeout | Nothing; it is retried (up to 3 attempts) | `test_one_timeout...` |
| Account service down | "I can't reach your account details", plus a request. Fraud reports still go through. | MY-21, MY-22 |
| Request service down | "I couldn't log a request... don't assume one exists" | MY-23 |
| Contradictory policy | The 6-month rule | MY-01 |
| Policy text edited | The agent refuses to start until the rule is reviewed | `test_policy_edit...` |
| Model down, or its output fails checks | Backup model, then refusal and a GENERAL request | `test_primary_outage...` |

Writing these tests exposed a real bug: the model's poisoned claim was rejected, then the verbatim fallback quoted the same poisoned line. Both paths now use the check.

The live model exposed another: an answer can be fully cited and still be about the wrong topic (README, section 1). A customer asking about someone else's card by name is also not recognised as a cross-customer request. No data leaks, because the account tool is only ever called with the signed-in customer's ID, but a pointless request is raised (HO-10, H2-13).

A second review found urgent card messages losing to other rules: "my card was stolen, please cancel it" went to GENERAL (1 day), "...at my friend's house, block it" was refused as a third-party request, and "a payment was flagged as fraud, block my card" got a credit-score reply. A reported lost or stolen card is now checked before every rule except override (PR-11 to PR-15). The same review found that "why was my limit increase declined?" raised a new limit request (now routed to a person, PR-16), that resends were de-duplicated forever (now 10 minutes), and that "raise" did not match "raised" in retrieval (PR-17).

Still open: injection wording that avoids both patterns could be quoted as policy. It still could not change an account.

## Deploy
- **Traces:** one JSON line per request with spans, attempts, errors, tokens, and corpus and prompt versions. Sample in [sample_traces.txt](sample_traces.txt). Long digit runs in questions are masked; names are not, so production needs proper redaction and retention rules.
- **Prompt versions:** file name plus a content hash, so an edit without a rename is still visible.
- **CI gate:** fails on any critical case or below 85% overall. CI covers the no-model mode only. Run by hand against a live model, the same gate rejected my first prompt and passes the second (46/52, no critical failures).
- **Model fallback:** each model gets 20 s and there are two calls per question, so the worst case is 80 s. Production needs an overall deadline and a circuit breaker.

## Scale
- **Cost:** handler replies use no tokens. An open question makes two calls. Measured on one refused question: 624 input and 41 output tokens. An answered question will use more output. Cost per conversation = share of open questions x (input tokens x input price + output tokens x output price).
- **Latency:** about 410 ms without a model, nearly all of it the 400 ms account call. With qwen2.5:3b on a laptop CPU, about 2.3 s when only routing and 3.5-6.9 s for a full open question (two runs). It could run in parallel with classification.
- **Concurrency:** 100 requests on 20 threads is shown in the sample traces, limited by blocking account calls. Move to async I/O before adding machines. Duplicate-request protection is in process memory and must move to a shared store once there is more than one instance.
- **Caching:** cache verified open answers only, keyed on tenant, question, product, corpus version, prompt version and model. Never cache replies containing account data.
- **Streaming:** stream progress ("checking your account"), or release one verified claim at a time.
- **100x corpus:** about 3,000 chunks still fits in memory. What breaks first is governance: the hand-written manifest, the anchored rules, and finding contradictions by reading. Those need document owners, approval status and supersession recorded in the document system.
- **Tenancies:** a separate index and manifest per tenant, selected from the authenticated session before retrieval. Filtering a shared index afterwards is one bug away from a leak.
