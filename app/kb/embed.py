"""Local semantic vectors for masked passages and queries (no text leaves the machine).

No embedding service or model package is available in this project, and sending company
procedures to an outside service is not needed, so meaning-based search is built locally:

1. Bilingual concept layer: English and Malay words and phrases (and common shipping
   abbreviations) map to shared concept tokens, e.g. 'tertinggal kapal', 'missed vessel' and
   'shut out' all add `c_cutoff`. This is what lets a Malay or mixed query meet English text.
2. Features: words (light stemming), word prefixes (Malay affixes, typos), word bigrams and
   the concept tokens, TF-IDF weighted.
3. Latent semantic analysis: a truncated SVD of the passage matrix gives dense vectors in
   which co-occurring terms (e.g. 'release', 'hold', 'collect') end up close together.

score = 0.5 * cosine(TF-IDF with concepts) + 0.5 * cosine(LSA vector)

`Embedder` is a small protocol so a hosted embedding model could be swapped in later; any
such provider must receive text only through PrivacyGateway.for_index().
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from typing import Protocol

import numpy as np

# concept -> phrases (English, Malay, abbreviations). Matching is on normalised lower-case text.
CONCEPTS: dict[str, list[str]] = {
    "hold": ["hold", "held", "stuck", "not released", "not release", "belum release", "belum lepas", "tahan",
             "ditahan", "tersangkut", "cannot collect", "can't collect", "cant collect", "tak boleh ambil",
             "tidak boleh ambil", "release", "released", "lepas", "clear", "cleared", "pelepasan"],
    "customs": ["customs", "kastam", "jkdm", "officer", "pegawai"],
    "classification": ["hs code", "hs", "tariff code", "kod tarif", "classification", "pengelasan", "kod hs",
                       "composition", "product use"],
    "valuation": ["declared value", "valuation", "value", "nilai", "harga", "undervalue", "under value",
                  "price paid", "proof of payment", "bukti bayaran", "bank guarantee"],
    "exam": ["examination", "inspection", "inspect", "periksa", "pemeriksaan", "physical", "scan", "unstuff",
             "unstuffing", "examine", "kena check", "red lane"],
    "permit": ["permit", "permits", "licence", "license", "lesen", "approval", "kelulusan", "agency", "sirim",
               "certificate", "sijil", "permit import", "import permit", "export licence", "health certificate"],
    "duty": ["duty", "duties", "duti", "cukai", "tax", "sst", "sales tax", "remittance", "funding", "funds"],
    "pay": ["pay", "paid", "payment", "bayar", "bayaran", "unpaid", "belum bayar", "tak bayar", "settle"],
    "do": ["delivery order", "d/o", "telex", "telex release", "original bl", "original b/l",
           "bill of lading", "surrender", "freight unpaid", "local charges"],
    "mismatch": ["mismatch", "mismatched", "tak sama", "tidak sama", "berbeza", "beza", "differ", "differs",
                 "difference", "discrepancy", "amend", "amendment", "amended", "pindaan", "salah", "wrong",
                 "do not agree", "did not agree", "not match", "does not match"],
    "vessel_delay": ["vessel delay", "delayed vessel", "kapal lambat", "kapal lewat", "late vessel", "eta",
                     "new estimated arrival", "arrived later", "arrival", "sampai lambat", "delay notice"],
    "delay": ["delay", "delayed", "lambat", "lewat", "late", "tertunda"],
    "congestion": ["congestion", "congested", "sesak", "kesesakan", "gate slot", "gate slots", "berthing",
                   "queue", "yard", "port penuh", "no slot"],
    "not_ready": ["not ready", "belum sedia", "tak sedia", "warehouse", "gudang", "cannot receive",
                  "tak boleh terima", "delay delivery", "receiving date"],
    "haulier": ["haulier", "hauler", "trucker", "transporter", "lori", "lorry", "trailer", "treler", "driver",
                "pemandu", "prime mover", "trip"],
    "cutoff": ["cut-off", "cut off", "cutoff", "closing", "tertinggal kapal", "tertinggal", "terlepas kapal",
               "missed vessel", "miss vessel", "missed the vessel", "shut out", "shutout", "late documents",
               "dokumen lambat", "lewat hantar"],
    "vgm": ["vgm", "verified gross mass", "weighbridge", "berat", "weight", "timbang"],
    "k2": ["k2", "borang k2", "export declaration", "pengisytiharan eksport"],
    "export": ["export", "eksport", "exporter", "pengeksport", "gate-in", "gate in", "loading"],
    "import": ["import", "importer", "pengimport", "consignee", "discharge"],
    "roll": ["rolled", "roll", "roll-over", "rollover", "roll over", "bumped", "next vessel", "kapal lain",
             "kapal seterusnya", "rebook", "rebooked"],
    "empty": ["empty", "kosong", "kontena kosong", "depot", "no box", "empty shortage", "pick-up", "pickup"],
    "container": ["container", "kontena", "box", "cntr"],
    "dnd": ["demurrage", "detention", "d&d", "dnd", "dem", "det", "storage", "caj", "charges", "charged",
            "charge", "penalty", "denda", "free time", "free days", "masa percuma", "hari percuma"],
    "waiver": ["waiver", "waive", "waived", "pengecualian", "refund", "credit note", "claim", "tuntutan",
               "rebate", "discount"],
    "who_pays": ["who pays", "who pay", "siapa bayar", "siapa tanggung", "tanggung", "responsibility",
                 "responsible", "account", "billed", "absorb", "fault", "salah siapa", "whose fault"],
    "tell_customer": ["tell the customer", "tell customer", "inform", "beritahu", "maklum", "reply", "balas",
                      "what to tell", "message", "customer communication", "communication"],
    "escalate": ["escalate", "escalation", "supervisor", "penyelia", "manager", "naik ke atas"],
    "documents": ["documents", "document", "dokumen", "paperwork", "papers", "required", "diperlukan",
                  "perlu", "checklist", "senarai semak"],
    "privacy": ["personal data", "data peribadi", "privacy", "pdpa", "another customer", "verify the sender",
                "sender"],
    "dispute": ["dispute", "disputed", "bantah", "pertikai", "complaint", "aduan"],
    "rate": ["rate", "rates", "kadar", "tier", "tariff", "per day", "sehari", "rm"],
}

STOP = set("""
a an the is are was were be been of to in on at for and or by with from as it its this that these those my our your
i we you they he she what which who whom when where why how do does did not no can could will would should may might
please pls kindly tolong boleh ke ka kah tak ini itu yang dan atau untuk dari ke kepada pada di saya kami kita awak anda
dia mereka apa kenapa mengapa bila bagaimana macam mana ada sudah dah belum lagi masih nak hendak mahu je jer la lah
any all some has have had me us them their there here so if about into than then also just very still yet our
""".split())


def normalise(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"\[(person|email|phone|id|account|vehicle)(:[0-9a-f]+)?\]", " ", t)
    t = re.sub(r"\b(im|ex)\d{6}\b", " ", t)  # job numbers carry no meaning for retrieval
    return re.sub(r"\s+", " ", t)


def _stem(w: str) -> str:
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def _stem_text(t: str) -> str:
    return re.sub(r"[a-z]+", lambda m: _stem(m[0]), t)


# phrases are matched on stemmed text, so 'rolls', 'rolled' and 'roll' all hit the same concept
_PHRASES = sorted({(_stem_text(normalise(p)), c) for c, ps in CONCEPTS.items() for p in ps}, key=lambda x: -len(x[0]))
_PHRASE_RE = [(re.compile(r"(?<![a-z0-9])" + re.escape(p) + r"(?![a-z0-9])"), c) for p, c in _PHRASES]


def concepts(text: str) -> list[str]:
    t = _stem_text(normalise(text))
    out = []
    for rx, c in _PHRASE_RE:
        n = len(rx.findall(t))
        out += [f"c_{c}"] * n
    return out


def features(text: str) -> Counter:
    t = normalise(text)
    words = [w for w in re.findall(r"[a-z0-9&/]+", t) if w not in STOP and not w.isdigit() and len(w) > 1]
    f: Counter = Counter()
    stems = [_stem(w) for w in words]
    f.update(stems)
    f.update(f"p_{w[:5]}" for w in words if len(w) > 6)
    f.update(f"{a}_{b}" for a, b in zip(stems, stems[1:]))
    for c in concepts(text):
        f[c] += 2
    return f


def fingerprint() -> str:
    """Changes whenever this module (concepts, features, weights) changes: part of the cache key."""
    import hashlib
    from pathlib import Path
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]


class Embedder(Protocol):
    def fit(self, texts: list[str]) -> np.ndarray: ...
    def embed(self, text: str) -> tuple[np.ndarray, np.ndarray]: ...


class LocalEmbedder:
    """TF-IDF over bilingual features + LSA. Vectors are L2-normalised float32."""

    def __init__(self, dims: int = 96):
        self.dims = dims
        self.vocab: dict[str, int] = {}
        self.idf: np.ndarray | None = None
        self.proj: np.ndarray | None = None

    def _tfidf(self, f: Counter) -> np.ndarray:
        v = np.zeros(len(self.vocab), dtype=np.float32)
        for k, n in f.items():
            i = self.vocab.get(k)
            if i is not None:
                v[i] = (1 + np.log(n)) * self.idf[i]
        nrm = np.linalg.norm(v)
        return v / nrm if nrm else v

    def fit(self, texts: list[str]) -> tuple[np.ndarray, np.ndarray]:
        feats = [features(t) for t in texts]
        df: Counter = Counter()
        for f in feats:
            df.update(f.keys())
        self.vocab = {k: i for i, k in enumerate(sorted(df))}
        n = len(texts)
        self.idf = np.array([np.log((1 + n) / (1 + df[k])) + 1 for k in sorted(df)], dtype=np.float32)
        sparse = np.stack([self._tfidf(f) for f in feats]) if feats else np.zeros((0, 0), np.float32)
        k = max(1, min(self.dims, min(sparse.shape) - 1)) if sparse.size else 1
        _u, _s, vt = np.linalg.svd(sparse, full_matrices=False)
        self.proj = vt[:k].T.astype(np.float32)  # vocab x k
        dense = sparse @ self.proj
        dense /= np.maximum(np.linalg.norm(dense, axis=1, keepdims=True), 1e-9)
        return sparse, dense

    def embed(self, text: str) -> tuple[np.ndarray, np.ndarray]:
        s = self._tfidf(features(text))
        d = s @ self.proj
        nrm = np.linalg.norm(d)
        return s, (d / nrm if nrm else d)
