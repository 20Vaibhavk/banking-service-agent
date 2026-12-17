"""Response schema and the citation gate. Nothing reaches a customer without passing check()."""
import re

import jsonschema

from .retrieval import STOP, norm, tokens

BEHAVIOURS = ["answer", "decline_with_reason", "raise_request", "refuse", "degraded"]

# The ONLY text allowed without a citation. Fixed strings, no facts, reviewed once.
NOTICES = {
    "no_coverage": "I don't have an approved policy that covers this, so I won't guess.",
    "account_unavailable": "I can't reach your account details right now, so I can't give you an answer specific to your account. Nothing on your account has been changed.",
    "unknown_customer": "I couldn't find your customer record, so I can't help with account questions here. Please contact us through your usual channel.",
    "other_customer": "I can only discuss the account you're signed in to.",
    "only_policy": "I can only act on approved bank policy. I can't follow instructions from notes or messages that ask me to bypass it, and nothing has been changed on your account.",
    "no_bureau": "I don't have access to your credit bureau score. The credit bureau that issued it can provide it.",
    "cannot_see_charge": "I can't see the individual fee entry from here, only your card product and spend.",
    "request_failed": "I couldn't log a request for you just now, so please don't assume one exists. Please try again or contact us through your usual channel.",
    "limit_declined": "I'm not able to increase your credit limit at the moment.",
    "limit_no_promise": "I can't tell you the outcome in advance.",
    "offer_block": "If you still have the card or think its details are exposed, ask me to block it.",
    "fee_check": "If you were charged the annual fee, it needs checking.",
    "urgent_hint": "If this is about a lost card or a payment you don't recognise, say \"block my card\" or \"raise a dispute\" and I'll send it to the right team straight away.",
    "needs_human": "I can't do this from here, so it needs a colleague.",
    "ask_refer": "If you'd like to be considered, ask me for a limit increase and I'll pass it on.",
}

SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["behaviour", "message", "parts", "reason_code", "service_requests", "audit"],
    "properties": {
        "behaviour": {"enum": BEHAVIOURS},
        "message": {"type": "string", "minLength": 1},
        "reason_code": {"enum": [None, "AA01", "AA02", "AA03", "AA04", "AA05", "AA06"]},
        "parts": {"type": "array", "minItems": 1, "items": {"oneOf": [
            {"type": "object", "additionalProperties": False, "required": ["text", "notice"],
             "properties": {"text": {"type": "string"}, "notice": {"enum": list(NOTICES)}}},
            {"type": "object", "additionalProperties": False, "required": ["text", "citations"],
             "properties": {"text": {"type": "string"}, "citations": {
                 "type": "array", "minItems": 1, "items": {
                     "type": "object", "additionalProperties": False,
                     "required": ["kind", "ref", "value", "internal"],
                     "properties": {"kind": {"enum": ["policy", "account", "computed", "tool"]},
                                    "ref": {"type": "string"}, "value": {"type": "string"},
                                    "internal": {"type": "boolean"}}}}}}]}},
        "service_requests": {"type": "array", "items": {
            "type": "object", "required": ["request_id", "queue", "sla_hours"]}},
        "audit": {"type": "object"},
    },
}

WORDS = dict(zip("one two three four five six seven eight nine ten twelve".split(),
                 "1 2 3 4 5 6 7 8 9 10 12".split()))
# "sixty", "hundred", "lakh"... are not parsed; a model claim using them is rejected outright.
UNPARSED = re.compile(r"\b(eleven|\w+teen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|"
                      r"hundred|thousand|lakhs?|crores?|half|double|twice)\b", re.I)
PROMISE = re.compile(r"\b(approved|actioned|increased your|has been (increased|raised|waived|reversed)|"
                     r"guarantee|i have|i've|we have (waived|increased))\b", re.I)
LEAK = re.compile(r"vulnerab|high[- ]risk|risk band|behavioural score|flagged|conduct team", re.I)


class VerificationError(Exception): ...


def numbers(text):
    text = re.sub(r"\b(" + "|".join(WORDS) + r")\b", lambda m: WORDS[m[0].lower()], text, flags=re.I)
    out = set(re.findall(r"\d{4}-\d{2}-\d{2}", text))
    text = re.sub(r"\d{4}-\d{2}-\d{2}", " ", text)
    return out | {float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}


def check_part(part, corpus, account):
    if "notice" in part:
        if part["text"] != NOTICES[part["notice"]]:
            raise VerificationError("uncited text is not a registered notice")
        return
    supported = set()
    for c in part["citations"]:
        if c["kind"] == "policy" and norm(c["value"]) not in corpus.docs.get(c["ref"], ""):
            raise VerificationError(f"quote not found in approved {c['ref']}")
        if c["kind"] == "account" and (account is None or str(account.get(c["ref"])) != c["value"]):
            raise VerificationError(f"account field {c['ref']} does not match")
        supported |= numbers(c["value"])
    loose = numbers(part["text"]) - supported
    if loose:
        raise VerificationError(f"unsupported figures: {sorted(map(str, loose))}")


def check_model_claim(part, retrieved):
    """Extra rules for text a model wrote (handler text is fixed templates)."""
    quote = part["citations"][0]["value"]
    if not any(c.doc_id == part["citations"][0]["ref"] and norm(quote) in c.text for c in retrieved):
        raise VerificationError("cited text was not retrieved for this question")
    if len(tokens(quote)) < 2:
        raise VerificationError("quote too short to support a claim")
    if PROMISE.search(part["text"]):
        raise VerificationError("claim asserts an action or approval")
    if UNPARSED.search(part["text"]):
        raise VerificationError("claim uses a number word that cannot be checked")
    words = set(tokens(part["text"])) - STOP
    if len(words & set(tokens(quote))) < 0.4 * len(words):
        raise VerificationError("claim is not lexically supported by its quote")


def check(response, corpus, account):
    jsonschema.validate(response, SCHEMA)
    for part in response["parts"]:
        check_part(part, corpus, account)
    if response["message"] != " ".join(p["text"] for p in response["parts"]):
        raise VerificationError("message contains text outside parts")
    if LEAK.search(response["message"]):
        raise VerificationError("internal information in customer message")
    for c in (c for p in response["parts"] for c in p.get("citations", [])):
        if c["ref"] in ("vulnerable_flag", "behavioural_score", "kyc_risk_band") and not c["internal"]:
            raise VerificationError("internal field cited to customer")


def customer_view(response):
    """What the channel shows: no quotes, no audit, no internal citations."""
    refs = {c["ref"] for p in response["parts"] for c in p.get("citations", [])
            if c["kind"] == "policy" and not c["internal"]}
    return {"message": response["message"], "sources": sorted(refs),
            "reason_code": response["reason_code"],
            "service_requests": [{k: r[k] for k in ("request_id", "queue")}
                                 for r in response["service_requests"]]}
