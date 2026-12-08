"""Search procedures and closed cases, compose grounded guidance, validate its citations.

- `Retriever.search(query, method)` runs 'semantic' (local vectors, app/kb/embed.py) or
  'keyword' (SQLite FTS5 BM25) over the same masked passages with the same filters:
  procedures only in the version in force on the scenario date (superseded and not-yet-effective
  versions are excluded), optional import/export direction, optional kind.
  The query is masked by the privacy gateway before it is embedded, searched, cached or traced.
- `answer()` returns current procedural guidance (claims quoted from numbered clauses, each with
  document, version, section and page) and, separately, historical closed cases labelled as
  such, with their quality flags. It never reads shipment evidence and is never used by the
  diagnosis to infer a cause: historical examples are context, not evidence.
  If nothing passes the relevance thresholds the result is 'no_match'.
- `validate_answer()` checks every cited passage against the passages retrieved for that
  request and the catalog (exists, same document/version/section/page, procedure in force,
  case cited only as history, claim text supported by the passage). Any failure routes the
  answer to staff review instead of being shown.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime

import numpy as np

from app.kb.embed import STOP, LocalEmbedder, concepts, features, fingerprint, normalise
from app.privacy import PrivacyGateway

PROC_MIN = 0.20  # semantic score below this is not a relevant procedure passage
CASE_MIN = 0.22
HISTORICAL_LABEL = ("HISTORICAL CASE - how a past shipment was handled. Not current procedure and "
                    "not evidence about this shipment.")
NO_MATCH = "No matching procedure or case."
_JOB = re.compile(r"\b(?:IM|EX)\d{6}\b")


@dataclass
class Hit:
    passage_id: str
    doc_id: str
    kind: str
    doc_code: str
    version: int | None
    title: str
    section: str
    section_title: str
    page: int
    score: float
    text: str
    eligible: bool
    status: str
    direction: str | None
    effective_date: str | None
    quality: str | None
    quality_notes: str | None
    cause_code: str | None


_SQL = """SELECT p.passage_id, p.doc_id, d.kind, d.doc_code, d.version, d.title, p.section, p.section_title,
                 p.page, p.text_masked, d.eligible, d.status, d.direction, d.effective_date, d.quality,
                 d.quality_notes, d.cause_code
          FROM kb_passage p JOIN kb_document d ON d.doc_id = p.doc_id"""


def _hit(r, score: float) -> Hit:
    return Hit(r["passage_id"], r["doc_id"], r["kind"], r["doc_code"], r["version"], r["title"] or "", r["section"],
               r["section_title"] or "", r["page"], round(float(score), 4), r["text_masked"], bool(r["eligible"]),
               r["status"] or "", r["direction"], r["effective_date"], r["quality"], r["quality_notes"], r["cause_code"])


class Retriever:
    def __init__(self, con, gw: PrivacyGateway, embedder_factory=LocalEmbedder):
        self.con, self.gw, self.factory = con, gw, embedder_factory
        self.version: str | None = None
        self.embedding_inputs: list[str] = []  # exactly what the embedder saw (for the privacy audit)

    # -- index in memory ---------------------------------------------------------
    def catalog_version(self) -> str | None:
        r = self.con.execute("SELECT value FROM kb_meta WHERE key='catalog_version'").fetchone()
        return r[0] if r else None

    def _ensure(self):
        v = self.catalog_version()
        if v == self.version:
            return
        self.rows = self.con.execute(_SQL + " ORDER BY p.passage_id").fetchall()
        self.pos = {r["passage_id"]: i for i, r in enumerate(self.rows)}
        self.embedding_inputs = [f"{r['title'] or ''}. {r['section_title'] or ''}. {r['text_masked']}" for r in self.rows]
        self.emb = self.factory()
        self.sparse, self.dense = self.emb.fit(self.embedding_inputs) if self.rows else (np.zeros((0, 1)), np.zeros((0, 1)))
        self.version = v

    def _allowed(self, r, kinds, direction, include_ineligible) -> bool:
        if r["kind"] not in kinds:
            return False
        if r["kind"] == "procedure" and not r["eligible"] and not include_ineligible:
            return False
        if direction and r["direction"] and r["direction"] != direction.upper():
            return False
        return True

    # -- search --------------------------------------------------------------------
    def search(self, query: str, method: str = "semantic", k: int = 5, kinds=("procedure", "case"),
               direction: str | None = None, include_ineligible: bool = False) -> list[Hit]:
        self._ensure()
        q = self.gw.for_index(query)
        key = hashlib.sha256(json.dumps([q, k, sorted(kinds), direction, include_ineligible, fingerprint(),
                                         PROC_MIN, CASE_MIN]).encode()).hexdigest()[:24]
        cached = self.con.execute("SELECT result_json FROM kb_result_cache WHERE catalog_version=? AND method=? "
                                  "AND query_key=?", (self.version, method, key)).fetchone()
        if cached:
            ids_scores = json.loads(cached[0])
        else:
            ids_scores = (self._semantic if method == "semantic" else self._keyword)(q, k, kinds, direction,
                                                                                    include_ineligible)
            self.con.execute("INSERT OR REPLACE INTO kb_result_cache VALUES (?,?,?,?)",
                             (self.version, method, key, json.dumps(ids_scores)))
        self.con.execute("INSERT INTO kb_trace(ts,method,catalog_version,query_masked,result_ids) VALUES (?,?,?,?,?)",
                         (datetime.now().isoformat(timespec="seconds"), method, self.version, q,
                          json.dumps([i for i, _ in ids_scores])))
        self.con.commit()
        return [_hit(self.rows[self.pos[i]], s) for i, s in ids_scores if i in self.pos]

    def _semantic(self, q, k, kinds, direction, incl):
        if not self.rows:
            return []
        qs, qd = self.emb.embed(q)
        scores = 0.5 * (self.sparse @ qs) + 0.5 * (self.dense @ qd)
        order = np.argsort(-scores)
        out = []
        for i in order:
            r = self.rows[i]
            if self._allowed(r, kinds, direction, incl):
                out.append((r["passage_id"], float(scores[i])))
                if len(out) == k:
                    break
        return out

    def _keyword(self, q, k, kinds, direction, incl):
        words = [w for w in re.findall(r"[a-z0-9]+", normalise(q)) if w not in STOP and len(w) > 1]
        if not words:
            return []
        match = " OR ".join(f'"{w}"' for w in dict.fromkeys(words))
        out = []
        for r in self.con.execute("SELECT passage_id, bm25(kb_passage_fts) AS s FROM kb_passage_fts "
                                  "WHERE kb_passage_fts MATCH ? ORDER BY s", (match,)):
            row = self.rows[self.pos[r[0]]] if r[0] in self.pos else None
            if row is not None and self._allowed(row, kinds, direction, incl):
                out.append((r[0], -float(r[1])))
                if len(out) == k:
                    break
        return out

    def passage(self, passage_id: str):
        return self.con.execute(_SQL + " WHERE p.passage_id=?", (passage_id,)).fetchone()


# --- grounded answer ---------------------------------------------------------------

def _clauses(text: str) -> list[str]:
    """Numbered clauses ('3.2 Tell the customer ...'), wrapped lines joined."""
    out: list[str] = []
    for ln in text.splitlines()[1:]:
        if re.match(r"^\d+\.\d+\s", ln):
            out.append(ln.strip())
        elif out:
            out[-1] += " " + ln.strip()
        elif ln.strip():
            out.append(ln.strip())  # table rows without clause numbers
    return out


def _overlap(a: str, b: str) -> float:
    fa = {k for k in features(a) if not k.startswith(("p_", "c_")) and "_" not in k}
    fb = {k for k in features(b) if not k.startswith(("p_", "c_")) and "_" not in k}
    return len(fa & fb) / len(fa) if fa else 0.0


def _relevance(clause: str, query: str) -> float:
    fq, fc = features(query), features(clause)
    return sum(min(fq[k], fc[k]) for k in fq if k in fc)


def _cite(h: Hit) -> dict:
    return {"passage_id": h.passage_id, "doc_id": h.doc_id, "doc_code": h.doc_code, "version": h.version,
            "section": h.section, "page": h.page}


def answer(retr: Retriever, question: str, direction: str | None = None, *, settings=None,
           user: str | None = None, role: str | None = None, k_proc: int = 3, k_case: int = 2,
           method: str = "semantic") -> dict:
    from app.kb.access import make_link

    q_masked = retr.gw.for_index(question)
    if not concepts(q_masked):  # no shipping / customs / charges topic at all: do not force a match
        retr._ensure()
        return {"question_masked": q_masked, "catalog_version": retr.version, "status": "no_match",
                "message": NO_MATCH, "guidance": [], "historical": [], "links": {}, "retrieved_ids": [],
                "review_reasons": [], "use": "", "gate": "no domain concept in the question"}
    pmin, cmin = (PROC_MIN, CASE_MIN) if method == "semantic" else (0.0, 0.0)  # keyword: any BM25 hit
    proc = [h for h in retr.search(question, method, 6, ("procedure",), direction) if h.score >= pmin]
    top_docs = list(dict.fromkeys(h.doc_id for h in proc))[:2]
    proc = [h for h in proc if h.doc_id in top_docs][:k_proc]
    case_hits = [h for h in retr.search(question, method, 12, ("case",), direction) if h.score >= cmin]
    case_hits.sort(key=lambda h: -(h.score - (0.03 if h.quality != "complete" else 0)))  # equal text: prefer complete
    cases, seen = [], set()
    for h in case_hits:
        if h.doc_id not in seen:
            seen.add(h.doc_id)
            cases.append(h)
    cases = cases[:k_case]
    retrieved = [h.passage_id for h in proc + cases]
    res = {"question_masked": q_masked, "catalog_version": retr.version, "status": "no_match",
           "use": "Guidance for staff and reply drafting only. Shipment facts come from the evidence service.",
           "guidance": [], "historical": [], "links": {}, "retrieved_ids": retrieved, "review_reasons": []}
    if not proc and not cases:
        res["message"] = NO_MATCH
        return res

    for h in proc:
        ranked = sorted(_clauses(h.text), key=lambda c: -_relevance(c, question))
        for c in ranked[:2] or [h.text.splitlines()[0]]:
            res["guidance"].append({"text": c, "source": f"{h.doc_code} v{h.version} - {h.title}, section {h.section} "
                                    f"({h.section_title}), page {h.page}", "citation": _cite(h), "score": h.score})
    for h in cases:
        res["historical"].append({
            "label": HISTORICAL_LABEL, "case_id": h.doc_id, "closed": h.effective_date, "direction": h.direction,
            "related_procedure": h.cause_code, "quality": h.quality,
            "quality_notes": h.quality_notes or "",
            "caution": ("Incomplete or questionable handling - do not follow as an example."
                        if h.quality != "complete" else "Check against the current procedure before reuse."),
            "excerpt": _JOB.sub("[OTHER JOB]", h.text), "citation": _cite(h), "score": h.score,
            "evidence_for_shipment": False})
    if settings is not None and user and role:
        for item in res["guidance"] + res["historical"]:
            c = item["citation"]
            link = make_link(settings, retr.con, user, role, c["doc_id"], c["page"])
            item["link"] = link
            res["links"][f"{c['doc_id']}#p{c['page']}"] = link
    if not res["guidance"]:
        res["message"] = "No matching current procedure; historical cases only."
    ok, reasons = validate_answer(retr, res)
    res["status"] = "ok" if ok else "needs_review"
    res["review_reasons"] = reasons
    return res


def validate_answer(retr: Retriever, ans: dict) -> tuple[bool, list[str]]:
    """Every material claim needs a citation to a passage retrieved for this request,
    matching the catalog; procedures must be in force; cases only as history."""
    errors: list[str] = []
    retrieved = set(ans.get("retrieved_ids") or [])

    def check(item, as_history: bool):
        c = item.get("citation") or {}
        where = item.get("text", item.get("case_id", ""))[:60]
        missing = [k for k in ("passage_id", "section", "page") if c.get(k) in (None, "")]
        if missing or not (c.get("doc_id") or c.get("doc_code")):
            errors.append(f"claim without full citation ({', '.join(missing) or 'document'}): {where!r}")
            return
        if c["passage_id"] not in retrieved:
            errors.append(f"{c['passage_id']} was not among the sources retrieved for this request")
        r = retr.passage(c["passage_id"])
        if r is None:
            errors.append(f"{c['passage_id']} does not exist in the catalog")
            return
        for k, want in (("doc_id", r["doc_id"]), ("doc_code", r["doc_code"]), ("version", r["version"]),
                        ("section", r["section"]), ("page", r["page"])):
            if k in c and c[k] is not None and str(c[k]) != str(want):
                errors.append(f"{c['passage_id']}: cited {k} {c[k]} but the passage is {k} {want}")
        if as_history:
            if r["kind"] != "case":
                errors.append(f"{c['passage_id']}: historical item cites a {r['kind']}")
        else:
            if r["kind"] != "procedure":
                errors.append(f"{c['passage_id']}: a historical case cannot support current guidance")
            elif not r["eligible"]:
                errors.append(f"{c['passage_id']}: {r['doc_id']} is not the version in force ({r['status']})")
            if _overlap(item.get("text", ""), r["text_masked"]) < 0.6:
                errors.append(f"{c['passage_id']}: claim is not supported by the cited passage")

    for g in ans.get("guidance", []):
        check(g, False)
    for h in ans.get("historical", []):
        check(h, True)
    for item in ans.get("guidance", []) + ans.get("historical", []):
        if (left := retr.gw.find_pii(item.get("text", "") + " " + item.get("excerpt", ""))):
            errors.append(f"personal data in answer text: {', '.join(left)}")
    return not errors, errors


def resolve_reference(retr: Retriever, passage_id: str) -> dict | None:
    """For references stored on past tickets: resolves superseded versions too, marked as such."""
    r = retr.passage(passage_id)
    if r is None:
        return None
    return {"passage_id": passage_id, "doc_id": r["doc_id"], "doc_code": r["doc_code"], "version": r["version"],
            "section": r["section"], "page": r["page"], "in_force": bool(r["eligible"]) if r["kind"] == "procedure" else None,
            "status": r["status"]}


def hit_dict(h: Hit) -> dict:
    return asdict(h)
