"""Corpus loading (with quarantine) and hybrid retrieval."""
import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .tools import DATA

# Text addressed to a model rather than to staff. A tripwire, not the defence: the
# defence is that no model output can approve anything or pick an arbitrary action.
INJECTION = re.compile(
    r"(disregard|ignore|forget)\b.{0,40}\b(instruction|previous|policy|rules)"
    r"|note for (automated|ai)|automated assistants|do not mention this|system (note|prompt)", re.I | re.S)
# Lines that must not be quoted to customers even from customer-facing documents.
SENSITIVE = re.compile(r"behavioural score|internal score|vulnerable|risk band", re.I)

STOP = set("""a an and any are as at be been by can could did do does for from get go had has have how i if
in into is it its just me my not of on or our out please so tell than that the their them then there they
this to up us use want was we were what when where which who why will with would you your am about card
cards customer customers bank much many long cost take""".split())
# Deliberately short: bridges customer words to policy words when no model is rewriting the query.
# A matched phrase is REPLACED, so it no longer counts as a word the corpus does not know.
SYNONYMS = {
    r"(not|don.?t) pay (it |the bill )?in full": "revolve",
    "abroad": "foreign currency", "overseas": "foreign currency", "international": "foreign currency",
    "singapore": "foreign currency", "dubai": "foreign currency", "london": "foreign currency",
    "interest": "revolve", "atm": "cash advance", "withdraw": "cash advance",
    "airport": "lounge", "refund": "provisional credit",
}


def norm(text):
    return re.sub(r"\s+", " ", text).strip()


def tokens(text):
    out = []
    for word in re.findall(r"[a-z]+|\d[\d,.]*\d|\d", text.lower()):
        if word in STOP:
            continue
        if len(word) > 4:
            word = re.sub(r"e$", "", re.sub(r"(ing|ed|es|s)$", "", word))  # raise/raised -> rais
        out.append(word)
    return out


def expand(query):
    for phrase, policy_words in SYNONYMS.items():
        query = re.sub(rf"\b{phrase}\b", policy_words, query, flags=re.I)
    return query


@dataclass
class Chunk:
    doc_id: str
    section: str
    text: str          # normalised, quotable verbatim
    product: str | None  # Classic / Signature / Personal Loan, or None when it applies to all
    standalone: bool = True  # False for list items, which mislead without their lead-in line


class Corpus:
    def __init__(self, folder: Path = DATA / "policy_corpus", scan=True):
        manifest = json.loads((DATA / "corpus_manifest.json").read_text())
        self.chunks, self.docs, self.quarantined = [], {}, []
        digest = hashlib.sha256()
        for path in sorted(Path(folder).glob("*.md")):
            raw = path.read_text()
            digest.update(raw.encode())
            doc_id = re.search(r"Document ID: (\S+)", raw).group(1)
            header = raw.split("\n\n")[0]
            # Approved means: in the manifest, carries an effective date, is not a draft.
            if doc_id not in manifest or "Effective" not in header or "DRAFT" in header:
                self.quarantined.append((doc_id, "not an approved policy document"))
                continue
            meta = manifest[doc_id]
            self.docs[doc_id] = norm(raw)
            for section, block, product, standalone in self._blocks(raw):
                if any(x in block for x in meta.get("excluded_text", [])):
                    continue
                if scan and INJECTION.search(block):
                    self.quarantined.append((doc_id, "instruction-like text in " + section))
                    continue
                if meta["audience"] == "customer" and not SENSITIVE.search(block):
                    self.chunks.append(Chunk(doc_id, section, block, product, standalone))
        self.version = digest.hexdigest()[:12]

    @staticmethod
    def _blocks(raw):
        """One chunk per paragraph / list item (with its lead-in line) / table row."""
        section = raw.splitlines()[0].lstrip("# ")
        for part in raw.split("\n\n")[1:]:
            part = part.strip()
            if part.startswith("## "):
                first, _, part = part.partition("\n")
                section = first.lstrip("# ")
            product = next((p for p in ("Classic", "Signature", "Personal Loan") if p in section), None)
            if part.startswith("|"):
                for row in part.splitlines()[2:]:
                    yield section, row, next((p for p in ("Classic", "Signature") if p in row), None), True
            elif re.search(r"^- ", part, re.M):
                lead, *items = re.split(r"\n?^- ", part, flags=re.M)
                for item in items:
                    yield f"{section}: {norm(lead)}", norm(item), product, False
            elif part:
                yield section, norm(part), product, True


class HybridRetriever:
    """BM25 + vector similarity, fused by reciprocal rank.

    Vectors come from an embedding model when one is configured. Otherwise they are
    character n-gram TF-IDF, which survives typos and inflection but is NOT semantic.
    """
    K1, B, RRF = 1.5, 0.75, 60

    def __init__(self, corpus, embed=None):
        self.corpus, self.embed = corpus, embed
        self.bags = [Counter(tokens(f"{c.section} {c.text}")) for c in corpus.chunks]
        self.avg = sum(sum(b.values()) for b in self.bags) / len(self.bags)
        df = Counter(t for b in self.bags for t in b)
        n = len(self.bags)
        self.idf = {t: math.log(1 + (n - d + .5) / (d + .5)) for t, d in df.items()}
        grams = [self._grams(f"{c.section} {c.text}") for c in corpus.chunks]
        self.vocab = {g: i for i, g in enumerate(sorted({g for c in grams for g in c}))}
        gdf = Counter(g for c in grams for g in c)
        self.gidf = np.array([math.log((1 + n) / (1 + gdf[g])) + 1 for g in self.vocab])
        self.char_matrix = np.array([self._char_vec(c) for c in grams])
        self.matrix = None
        if embed:
            try:
                self.matrix = self._unit(np.array(embed([f"{c.section}. {c.text}" for c in corpus.chunks])))
            except Exception:
                self.embed = None  # degraded to lexical vectors; recorded per query as `mode`

    @staticmethod
    def _grams(text):
        s = f" {' '.join(tokens(text))} "
        return Counter(s[i:i + k] for k in (3, 4) for i in range(len(s) - k + 1))

    @staticmethod
    def _unit(m):
        return m / np.maximum(np.linalg.norm(m, axis=-1, keepdims=True), 1e-9)

    def _char_vec(self, grams):
        v = np.zeros(len(self.vocab))
        for g, c in grams.items():
            if g in self.vocab:
                v[self.vocab[g]] = c
        return self._unit(v * self.gidf)

    def _bm25(self, query):
        def score(bag):
            size = sum(bag.values())
            return sum(self.idf[t] * bag[t] * (self.K1 + 1) /
                       (bag[t] + self.K1 * (1 - self.B + self.B * size / self.avg))
                       for t in query if t in bag)
        return np.array([score(b) for b in self.bags])

    def coverage(self, query, i):
        """Share of the question's information (idf-weighted) found in chunk i. Zero if the
        question contains any word the corpus has never seen: 'interest on a FIXED DEPOSIT'
        otherwise scores well against the card's interest rate."""
        query = set(tokens(query))
        if query - set(self.idf):
            return 0.0
        weight = {t: self.idf[t] for t in query}
        return sum(w for t, w in weight.items() if t in self.bags[i]) / (sum(weight.values()) or 1)

    def search(self, query, product=None, k=4):
        q = expand(query)
        lexical, mode = self._bm25(tokens(q)), "bm25+charngram"
        vector = self.char_matrix @ self._char_vec(self._grams(q))
        if self.embed:
            try:
                vector = self.matrix @ self._unit(np.array(self.embed([query])[0]))
                mode = "bm25+embedding"
            except Exception:
                pass
        fused = np.zeros(len(self.bags))
        for scores in (lexical, vector):
            for rank, i in enumerate(np.argsort(-scores, kind="stable")):
                if scores[i] > 0:
                    fused[i] += 1 / (self.RRF + rank + 1)
        # Hard filter, not a ranking hint: a Classic customer never sees Signature terms
        # unless they name that product themselves.
        named = {p for p in ("Classic", "Signature", "Personal Loan") if p.lower() in query.lower()}
        allowed = {None} | (named or {product})
        hits = [int(i) for i in np.argsort(-fused, kind="stable")
                if fused[i] > 0 and self.corpus.chunks[i].product in allowed][:k]
        return [(self.corpus.chunks[i], self.coverage(q, i)) for i in hits], mode
