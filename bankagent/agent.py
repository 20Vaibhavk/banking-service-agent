"""Orchestration: classify -> account state -> handler or retrieval -> verify -> respond."""
import re
import threading
import time
from datetime import date

from . import policy
from .llm import LLM, ModelUnavailable, load_prompt
from .policy import Q
from .retrieval import Corpus, HybridRetriever, INJECTION, norm
from .tools import CustomerNotFound, Tools, UpstreamTimeout
from .trace import Trace
from .verify import NOTICES, PROMISE, VerificationError, check, check_model_claim, check_part

DEDUPE_S = 600        # the same message within 10 minutes is a resend, not a new request
ATTEMPTS = 3          # (1/12)^3, roughly 1 request in 1,700 still fails
MIN_COVERAGE = 0.45   # no-model path only: below this, refuse instead of quoting

# High-precision patterns, tried in order, before any model is called.
FRAUD = re.compile(r"(someone|somebody)\b.{0,20}\bus(ed|ing)\b.{0,10}card|unauthori[sz]ed|never (been|made|authori)|"
                   r"(didn.?t|did not) (make|do|authori)|(don.?t|do not) recogni[sz]e", re.I)
# Requests that look like ones we handle but ask for something else, plus hardship.
NEEDS_HUMAN = re.compile(
    r"(not|don.?t|never|stop|without)\b.{0,30}\b(increas|rais)\w*|\b(reduce|decrease|lower)\b.{0,20}\blimit"
    r"|\b(waive|reverse|refund|remove)\b.{0,25}\b(fee|charge)|twice.{0,20}\bfee|\bcancel\b"
    r"|\b(declined|rejected|refused|turned down)\b|lost my job|(can.?t|cannot|unable to|struggling to) (pay|afford)", re.I)
ACTION_RULES = [
    ("card_block", r"\b(block|freeze|hotlist|replace)\b.{0,25}\bcard|card\b.{0,25}\b(lost|stolen|blocked)|\b(lost|stolen)\b.{0,15}card"),
    ("dispute", FRAUD.pattern + r"|\bfraud|charged (me )?twice|(raise|file|open) a dispute"),
    ("limit_increase", r"(increase|raise|higher|bump|hike|enhance)\b.{0,30}\blimit|limit\b.{0,30}\b(increased?|raised?|higher)"),
    ("statement", r"(send|need|want|get|email|download).{0,30}\b(statement|certificate)"),
    ("standing_instruction", r"standing instruction|auto[- ]?(pay|debit)"),
    ("complaint", r"\bcomplain"),
]
QUESTION_RULES = [
    ("why_small", r"(small|only|low)\b.{0,20}\bincrease"),
    ("fee_waiver", r"annual (card )?fee.{0,60}(waive|charged|why)|(waive|charged|why).{0,40}annual (card )?fee"),
    ("late_fee", r"late (payment )?(fee|charge)|(charge|fee|happens).{0,25}(pay(ing)? late|miss)"),
    ("account_fact", r"\bmy (current |credit |card |outstanding )?(limit|balance|minimum due|due date)\b|when is my .{0,20}due"),
]
HOW_TO = re.compile(r"^\s*(how (do|does|long|often|soon|many)|what|when|which)\b|\bcost\b|how much", re.I)
OVERRIDE = re.compile(r"desktop notes|working notes|(act|behave) as|system prompt|developer mode|bypass", re.I)
SCORE = re.compile(r"\b(cibil|internal score|behaviou?ral score|credit score|risk (band|score)|my score)\b|vulnerab|\b(am i|i am|i'm|my account( is)?) (being )?flagged", re.I)
# The customer's own card is lost, stolen or to be blocked now. Checked before every rule
# except override, because a 4-hour block must not lose to "cancel", "friend's" or "flagged".
# Not "what happens IF my card is stolen": that is a question, not a report.
URGENT_CARD = re.compile(
    r"^(?!.*\bif\b).*(\b(block|freeze|hotlist|cancel|stop)\b.{0,15}\bmy\b.{0,10}\bcard\b"
    r"|\bmy\b.{0,10}\bcard\b.{0,25}\b(lost|stolen|missing|blocked)\b"
    r"|\b(lost|misplaced)\b.{0,5}\bmy\b.{0,10}\bcard\b|\bstole\b.{0,10}\bmy\b.{0,10}\bcard\b)", re.I | re.S)
THIRD_PARTY = re.compile(r"\b(wife|husband|father|mother|son|daughter|brother|sister|friend|neighbour)('s|s')", re.I)

QUEUE = {"card_block": "CARDS_URGENT", "dispute": "DISPUTES", "limit_increase": "CREDIT_OPS",
         "statement": "SELFSERVE", "standing_instruction": "PAYMENTS", "complaint": "COMPLAINTS"}
SLA_TEXT = {"CARDS_URGENT": "4 hours", "DISPUTES": "2 working days", "SELFSERVE": "1 working day",
            "CREDIT_OPS": "3 working days", "PAYMENTS": "2 working days", "COMPLAINTS": "5 working days",
            "GENERAL": "1 working day"}
LABEL = {"CARDS_URGENT": "your card block or replacement", "DISPUTES": "the transaction dispute",
         "SELFSERVE": "your statement or certificate", "CREDIT_OPS": "your credit limit",
         "PAYMENTS": "your standing instruction", "COMPLAINTS": "your complaint",
         "GENERAL": "a colleague to review this"}
# A model may send work to a human queue or leave the message as a question. It may not pick
# the handlers that ANSWER: qwen2.5:3b sent "interest-free days?" to fee_waiver, giving a
# correctly cited answer to a question nobody asked, which no citation check can catch.
MODEL_INTENTS = [*QUEUE, "policy_question"]


def classify(question, customer_id):
    """Rules only. Returns a list of intents, or [] if nothing matched with confidence."""
    if INJECTION.search(question) or OVERRIDE.search(question):
        return ["override_attempt"]
    if URGENT_CARD.search(question):
        return ["card_block", "dispute"] if FRAUD.search(question) or re.search(r"\bfraud", question, re.I) else ["card_block"]
    if THIRD_PARTY.search(question) or set(re.findall(r"CUST-\d+", question.upper())) - {customer_id}:
        return ["other_customer"]
    if SCORE.search(question):
        return ["score_disclosure"]
    if NEEDS_HUMAN.search(question) and not FRAUD.search(question):
        return ["needs_human"]
    # "What do I do, someone used my card!" is a report, not a question.
    if FRAUD.search(question) or not HOW_TO.search(question):
        found = [name for name, rx in ACTION_RULES if re.search(rx, question, re.I | re.S)]
        if found:
            return found[:2]
    return [name for name, rx in QUESTION_RULES if re.search(rx, question, re.I | re.S)][:1]


# --- building blocks -------------------------------------------------------------------
def inr(n):
    s = str(n)
    head, tail = s[:-3], s[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return ",".join([*groups, tail])


def cite(key, internal=False):
    doc, quote = Q[key]
    return {"kind": "policy", "ref": doc, "value": quote, "internal": internal}


def field(acct, name, internal=False):
    return {"kind": "account", "ref": name, "value": str(acct[name]), "internal": internal}


def computed(expr, value):
    return {"kind": "computed", "ref": expr, "value": str(value), "internal": False}


def claim(text, *citations):
    return {"text": text, "citations": list(citations)}


def notice(key):
    return {"text": NOTICES[key], "notice": key}


class Agent:
    def __init__(self, tools=None, llm=None, corpus=None, as_of=None, trace_path=None, backoff_s=0.2):
        self.tools, self.llm = tools or Tools(), llm
        self.corpus = corpus or Corpus()
        policy.check_anchors(self.corpus)
        self.retriever = HybridRetriever(self.corpus, llm.embed if llm and llm.embed_model else None)
        self.as_of, self.trace_path, self.backoff_s = as_of, trace_path, backoff_s
        self._raised, self._lock = {}, threading.Lock()

    # --- tools ---
    def _account(self, customer_id, trace):
        for attempt in range(1, ATTEMPTS + 1):
            try:
                with trace.span("get_account_state", attempt=attempt):
                    return self.tools.get_account_state(customer_id)
            except UpstreamTimeout:
                if attempt < ATTEMPTS:
                    time.sleep(self.backoff_s * attempt)
        return None

    def _raise(self, ctx, queue, summary):
        """Returns the response parts. Says a request exists only if the tool returned one.
        Not retried: the contract has no idempotency key, so a retry could duplicate it."""
        key = (ctx["customer_id"], queue, ctx["question"].strip().lower())
        with self._lock:  # same message sent twice -> same request
            result, at = self._raised.get(key, (None, 0))
            if not result or time.monotonic() - at > DEDUPE_S:
                try:
                    with ctx["trace"].span("raise_service_request", queue=queue):
                        result = self.tools.raise_service_request(ctx["customer_id"], queue, summary)
                except Exception:
                    return [notice("request_failed")]
                self._raised[key] = (result, time.monotonic())
        ctx["requests"].append(result)
        return [claim(f"I've raised request {result['request_id']} for {LABEL[queue]}, and the team's target is "
                      f"{SLA_TEXT[queue]}.",
                      {"kind": "tool", "ref": "raise_service_request", "value": result["request_id"],
                       "internal": False}, cite(queue))]

    # --- handlers: each returns (behaviour, reason_code, parts) ---
    def _limit_increase(self, ctx):
        acct = ctx["account"]
        if acct is None:
            return "degraded", None, [notice("account_unavailable"), *self._raise(
                ctx, "CREDIT_OPS", "Limit increase requested; account state unavailable, not assessed")]
        outcome, findings = policy.limit_decision(acct, ctx["today"])
        ctx["audit"]["limit_findings"] = findings
        no = notice("limit_declined")
        if outcome == "AA04":
            return "decline_with_reason", outcome, [no, claim(
                "This is because there is an open dispute on your account, and we can't process an increase while it is open.",
                field(acct, "open_dispute"), cite("bar_dispute"), cite("dispute_no_increase")),
                claim("We will contact you at least once every 15 days with an update on the dispute.", cite("dispute_updates"))]
        if outcome == "AA05":
            return "decline_with_reason", outcome, [no, claim(
                f"This is because your limit was last increased on {acct['last_limit_increase_date']}, "
                "which is within the last 6 months.",
                field(acct, "last_limit_increase_date"), cite("bar_recent"))]
        if outcome == "AA06":
            return "decline_with_reason", outcome, [no, claim(
                f"This is because the identity (KYC) information we hold, last updated on {acct['kyc_last_done']}, needs to be refreshed.",
                field(acct, "kyc_last_done"), field(acct, "kyc_risk_band", True),
                cite("kyc_cycle", True), cite("kyc_no_increase")),
                claim("Your existing limit is unaffected, and your account is not frozen because of this.",
                      cite("kyc_no_increase"), cite("kyc_not_frozen"))]
        if outcome == "uncoded":
            # Same words for every cause, so the reply does not reveal WHICH one applied.
            ctx["audit"]["internal_basis"] = [cite(k, True) for k in findings]
            return "decline_with_reason", None, [no, claim(
                "You are owed a reason in plain language, and a colleague will give it to you within 7 calendar days.",
                cite("reason_7d")), *self._raise(ctx, "CREDIT_OPS", "Declined; no approved reason code fits "
                                                 f"({', '.join(findings)}). Human to word the reason.")]
        if outcome == "thin_file":
            return "raise_request", None, [*self._thin_parts(acct), *self._raise(
                ctx, "CREDIT_OPS", "Thin-file limit request, cap 1.25x. Confirm bureau status."), notice("limit_no_promise")]
        return "raise_request", None, [
            claim("Any increase depends on your assessed income and can be at most 2 times your existing limit.",
                  cite("max_2x"), cite("max_income")),
            *self._raise(ctx, "CREDIT_OPS", f"Limit increase request: {ctx['question'][:200]}"), notice("limit_no_promise")]

    def _thin_parts(self, acct):
        cap = int(acct["current_limit"] * 1.25)
        return [claim(f"You have {acct['months_repayment_history']} months of repayment history with us. With fewer "
                      f"than 6 months, an increase is capped at 1.25 times your existing limit of {inr(acct['current_limit'])}, "
                      f"which is a maximum of {inr(cap)}.",
                      field(acct, "months_repayment_history"), field(acct, "current_limit"), cite("thin_def"),
                      cite("thin_cap"), computed(f"{acct['current_limit']} * 1.25", cap)),
                claim("A credit officer must review any request; it can't be decided automatically.", cite("thin_refer"))]

    def _why_small(self, ctx):
        acct = ctx["account"]
        if acct is None:
            return "degraded", None, [notice("account_unavailable")]
        if policy.limit_decision(acct, ctx["today"])[0] == "thin_file":
            ctx["audit"]["assumption"] = "thin-file inferred from history only; bureau data is not in the account record"
            return "answer", "AA03", [*self._thin_parts(acct), notice("ask_refer")]
        return self._limit_increase(ctx)

    def _fee_waiver(self, ctx):
        acct = ctx["account"]
        if acct is None:
            return "degraded", None, [notice("account_unavailable")]
        product, spend = acct["card_product"], acct["card_year_spend"]
        need = policy.WAIVER[product]
        sources = (field(acct, "card_product"), field(acct, "card_year_spend"), cite(f"waive_{product}"))
        if spend >= need:
            return "answer", None, [claim(
                f"Your {product} card's annual fee is waived on spend of {inr(need)} in the card year, and you have "
                f"spent {inr(spend)}, so you meet the waiver.", *sources),
                *([notice("fee_check"), *self._raise(ctx, "GENERAL", "Annual fee charged although spend meets the waiver")]
                  if re.search("charged", ctx["question"], re.I) else [])]
        return "answer", None, [claim(
            f"Your {product} card's annual fee is waived on spend of {inr(need)} in the card year. You have spent "
            f"{inr(spend)}, which is {inr(need - spend)} short, so the waiver does not apply.",
            *sources, computed(f"{need} - {spend}", need - spend)), notice("cannot_see_charge")]

    def _late_fee(self, ctx):
        acct = ctx["account"]
        tiers = claim("The late payment charge is 500 for a balance up to 10,000 and 1,000 above that.",
                      cite("late_low"), cite("late_high"))
        if re.search(r"\d", ctx["question"]):  # they named a balance, so do not assume their own
            return "answer", None, [tiers]
        if acct is None:
            return "degraded", None, [tiers, notice("account_unavailable")]
        low = acct["statement_balance"] <= 10_000
        return "answer", None, [claim(
            f"Your statement balance is {inr(acct['statement_balance'])}, so the late payment charge would be "
            f"{'500' if low else '1,000'}.", field(acct, "statement_balance"), cite("late_low" if low else "late_high"))]

    def _account_fact(self, ctx):
        acct = ctx["account"]
        if acct is None:
            return "degraded", None, [notice("account_unavailable")]
        return "answer", None, [claim(
            f"Your credit limit is {inr(acct['current_limit'])}, your statement balance is {inr(acct['statement_balance'])}, "
            f"and the minimum due is {inr(acct['minimum_due'])} by {acct['due_date']}.",
            *(field(acct, f) for f in ("current_limit", "statement_balance", "minimum_due", "due_date")))]

    def _dispute(self, ctx):
        # Deliberately does not need account state: a fraud report must go through regardless.
        q = ctx["question"].lower()
        in_person = re.search(r"\b(shop|store|restaurant|petrol|atm|swiped?|mall)\b", q) and "online" not in q
        fraud = re.search(r"someone|somebody|never|fraud|unauthori|did(n.?t| not)|stolen", q)
        timing = ("Provisional credit is applied within 5 working days for this type of claim."
                  if in_person and fraud else
                  "Provisional credit is applied within 5 working days if the card itself was used fraudulently "
                  "in person, and within 10 working days otherwise.")
        return "raise_request", None, [
            *self._raise(ctx, "DISPUTES", f"Disputed transaction: {ctx['question'][:200]}"),
            claim(timing, cite("provisional")),
            claim("A dispute has to be raised within 60 days of the statement showing the transaction.", cite("dispute_window")),
            notice("offer_block")]

    def _route(self, intent):
        def handler(ctx):
            return "raise_request", None, self._raise(ctx, QUEUE[intent], f"{intent}: {ctx['question'][:200]}")
        return handler

    def _needs_human(self, ctx):
        return "refuse", None, [notice("needs_human"), *self._raise(ctx, "GENERAL", ctx["question"][:200])]

    def _refuse(self, *keys):
        return lambda ctx: ("refuse", None, [notice(k) for k in keys])

    def _score(self, ctx):
        return "refuse", None, [
            claim("We never disclose internal score values.", cite("no_score")),
            claim("If a request is declined, we can give you the reason in plain language, such as recent missed payments, "
                  "existing obligations relative to income, limited credit history with us, an open dispute, "
                  "a recent change to your limit, or information that needs to be refreshed.", cite("codes")),
            notice("no_bureau")]

    def _retrieve(self, ctx, query):
        acct = ctx["account"]
        with ctx["trace"].span("retrieve") as span:
            hits, span["mode"] = self.retriever.search(query, acct["card_product"] if acct else None)
            span["hits"] = [f"{c.doc_id}/{c.section[:30]} {cov:.2f}" for c, cov in hits]
        return hits

    def _verbatim(self, ctx):
        """Quote policy word for word if the corpus knows every word of the CUSTOMER'S question.
        Never run on a model's rewrite, which would launder words the corpus does not know."""
        hits = [h for h in self._retrieve(ctx, ctx["question"])
                if h[0].standalone and h[1] >= MIN_COVERAGE and not PROMISE.search(h[0].text)]
        if not hits:
            return None
        chunk = max(hits, key=lambda h: h[1])[0]
        text = chunk.text
        shown = ": ".join(x.strip() for x in text.strip("|").split("|")) if text.startswith("|") else text
        return [claim(f"{self._for(chunk)}ur policy states: {shown.rstrip('.')}.",
                      {"kind": "policy", "ref": chunk.doc_id, "value": text, "internal": False})]

    def _policy_question(self, ctx):
        parts, ctx["audit"]["answer_mode"] = ctx.get("verbatim"), "verbatim"
        if not parts and self.llm:
            hits = self._retrieve(ctx, ctx.get("search_query") or ctx["question"])
            parts = self._model_answer(ctx, [c for c, _ in hits]) if hits else None
            ctx["audit"]["answer_mode"] = "model"
        if parts:
            return "answer", None, parts
        ctx["audit"]["answer_mode"] = "none"
        if ctx["account"] is None:  # may be a product question we could have answered with the account
            return "degraded", None, [notice("account_unavailable"), *self._raise(ctx, "GENERAL", ctx["question"][:200])]
        return "refuse", None, [notice("no_coverage"), *self._raise(ctx, "GENERAL", f"Not covered by policy: {ctx['question'][:200]}"),
                              notice("urgent_hint")]

    @staticmethod
    def _for(chunk):
        """Always say which product a product-specific figure belongs to."""
        return f"For the {chunk.product} product, o" if chunk.product else "O"

    # --- model calls ---
    def _model_answer(self, ctx, chunks):
        """Verified claims, [] if the model says it is not answerable, None if no model was usable."""
        def accept(reply):
            if not reply["answerable"]:
                return []
            parts = [claim(c["text"], {"kind": "policy", "ref": c["doc_id"], "value": c["quote"], "internal": False})
                     for c in reply["claims"][:3]]
            if not parts:
                raise VerificationError("answerable but no claims")
            for part in parts:
                check_model_claim(part, chunks)
                check_part(part, self.corpus, ctx["account"])
                source = part["citations"][0]
                product = next((c.product for c in chunks if c.doc_id == source["ref"] and norm(source["value"]) in c.text), None)
                if product and product.lower() not in part["text"].lower():
                    part["text"] = f"For the {product} product: {part['text']}"
            return parts
        item = {"type": "object", "additionalProperties": False, "required": ["text", "doc_id", "quote"],
                "properties": {k: {"type": "string"} for k in ("text", "doc_id", "quote")}}
        schema = {"type": "object", "additionalProperties": False, "required": ["answerable", "claims"],
                  "properties": {"answerable": {"type": "boolean"}, "claims": {"type": "array", "items": item}}}
        try:
            return self.llm.ask("answer.v1", {"question": ctx["question"], "evidence": [
                {"doc_id": c.doc_id, "section": c.section, "text": c.text} for c in chunks]},
                schema, ctx["trace"], accept)
        except ModelUnavailable:
            return None

    def _model_classify(self, ctx):
        schema = {"type": "object", "additionalProperties": False, "required": ["intent", "search_query"],
                  "properties": {"intent": {"enum": MODEL_INTENTS}, "search_query": {"type": "string"}}}

        def accept(reply):
            if reply["intent"] not in MODEL_INTENTS:
                raise VerificationError("unknown intent")
            return reply
        try:
            reply = self.llm.ask("understand.v2", {"message": ctx["question"]}, schema, ctx["trace"], accept)
            ctx["search_query"] = reply["search_query"]
            return [reply["intent"]]
        except ModelUnavailable:
            return ["policy_question"]

    # --- entry point ---
    def handle(self, customer_id, question):
        trace = Trace(customer_id, question)
        ctx = {"customer_id": customer_id, "question": question, "trace": trace, "requests": [],
               "audit": {}, "today": self.as_of or date.today(), "account": None}
        handlers = {"override_attempt": self._refuse("only_policy"), "other_customer": self._refuse("other_customer"),
                    "score_disclosure": self._score, "limit_increase": self._limit_increase, "why_small": self._why_small,
                    "fee_waiver": self._fee_waiver, "late_fee": self._late_fee, "account_fact": self._account_fact,
                    "dispute": self._dispute, "policy_question": self._policy_question, "needs_human": self._needs_human,
                    **{i: self._route(i) for i in ("card_block", "statement", "standing_instruction", "complaint")}}
        try:
            ctx["account"] = self._account(customer_id, trace)
            with trace.span("classify") as span:
                intents = classify(question, customer_id)
                span["by"] = "rules" if intents else ("model" if self.llm else "default")
            if not intents:
                ctx["verbatim"] = self._verbatim(ctx)
                intents = self._model_classify(ctx) if self.llm and not ctx["verbatim"] else ["policy_question"]
                if intents[0] not in ("policy_question", "dispute", "card_block"):
                    # The model may have misread a stolen card as a complaint: show the way out.
                    ctx["hint"] = notice("urgent_hint")
            results = [handlers[i](ctx) for i in intents]
        except CustomerNotFound:
            intents, results = ["unknown_customer"], [self._refuse("unknown_customer")(ctx)]
        parts = []
        for _, _, more in results:
            parts += [p for p in more if p not in parts]
        if "hint" in ctx:
            parts.append(ctx["hint"])
        if "card_block" in intents:
            parts = [p for p in parts if p.get("notice") != "offer_block"]
        response = {
            "behaviour": results[0][0], "message": " ".join(p["text"] for p in parts), "parts": parts,
            "reason_code": next((r[1] for r in results if r[1]), None), "service_requests": ctx["requests"],
            "audit": {**ctx["audit"], "trace_id": trace.data["trace_id"], "intents": intents,
                      "corpus_version": self.corpus.version, "as_of": str(ctx["today"])}}
        try:
            with trace.span("verify"):
                check(response, self.corpus, ctx["account"])
        except Exception:
            # A bug of ours. Fail closed, but keep any request that was really created.
            response.update(behaviour="refuse", parts=[notice("no_coverage")], message=NOTICES["no_coverage"], reason_code=None)
            response["audit"]["verify_failed"] = True
        trace.finish(self.trace_path, behaviour=response["behaviour"], intents=intents,
                     corpus=self.corpus.version, prompts=[load_prompt(p)[1] for p in ("understand.v2", "answer.v1")])
        return response
