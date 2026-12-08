"""Phase 2: import evidence (tracker rows, e-mails, PDFs), link it to shipments, compare documents.

    python -m app.cli evidence

Order of work:
1. Collect the people named in the sources (e-mail senders/recipients, tracker PIC and
   customer contacts) into the restricted name list, so the privacy gateway can mask them.
2. Read each source, mask its text through the gateway and store it as evidence with its
   source location (sheet+row, e-mail file, PDF page range). Raw text goes only to the
   restricted store.
3. Link evidence to jobs by job number, B/L, invoice or container number (container by date,
   reusing Phase 1's lookup). Conflicting or ambiguous links are queued for staff review.
4. Compare consignee, weight and quantity across the linked documents (app/compare.py).
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import date
from pathlib import Path

from app.config import Settings
from app.db import connect_app, connect_restricted
from app.ingest.documents import Document, identifiers, load_pages, repair_ids, split_bundle
from app.ingest.emails import Mail, read_mail
from app.ingest.normalise import normalise_job
from app.ingest.tracker import contact_name, read_tracker, remark_language, remark_tags
from app.privacy import PrivacyGateway, PrivacyViolation, install_log_filter
from app.search import choose_job_for_container

log = logging.getLogger("app")

_ORG = re.compile(
    r"(?i)\b(SDN|BHD|BERHAD|LTD|LIMITED|LLC|INC|GMBH|CO\.?|CORP|PTE|PLC|AB|KK|PTY|PT|CV|JSC|TBK|SRL|SPA|BV|NV|AG|SA|"
    r"TRADING|INDUSTRIES|LOGISTICS|SHIPPING|LINES?|MANUFACTURING|INTERNATIONAL|ENTERPRISE|AGENCY|TEAM|DEPT|"
    r"DEPARTMENT|CUSTOMS|PORT|TERMINAL|SERVICES?|SUPPORT|ACCOUNTS|OPERATIONS|NOREPLY|NO-REPLY|SYSTEM|ADMIN)\b")

PHASE2_KINDS = ("evidence_link", "evidence_extract", "doc_mismatch", "doc_uncertain", "privacy")


class EvidenceImporter:
    def __init__(self, settings: Settings):
        self.s = settings
        self.con = connect_app(settings)
        self.rcon = connect_restricted(settings)
        self.counts: dict[str, int] = {}
        self.carriers = {r[0] for r in self.con.execute("SELECT DISTINCT carrier_code FROM ref_tariff")}
        self.carriers |= {r[0][:4] for r in self.con.execute("SELECT bl_no FROM job WHERE bl_no IS NOT NULL")}
        self.gw: PrivacyGateway | None = None

    # -- helpers ------------------------------------------------------------------
    def bump(self, k, n=1):
        self.counts[k] = self.counts.get(k, 0) + n

    def rel(self, p: Path) -> str:
        root = self.s.exports_dir.parent
        try:
            return str(p.resolve().relative_to(root.resolve()))
        except ValueError:
            return p.name

    def review(self, kind, severity, src_file, src_line, ref, detail):
        self.con.execute(
            "INSERT OR IGNORE INTO review_item(kind,severity,src_file,src_line,ref,detail) VALUES (?,?,?,?,?,?)",
            (kind, severity, src_file, src_line, ref, self.gw.mask_text(detail) if self.gw else detail),
        )

    def remember_people(self, names, source):
        for n in names:
            n = re.sub(r"\s+", " ", (n or "")).strip()
            if source != "party:personal" and _ORG.search(n):
                continue  # a company or team name, not a person
            if len(n) >= 3:
                self.rcon.execute("INSERT OR IGNORE INTO known_person(name_key,name,source) VALUES (?,?,?)",
                                  (n.upper(), n, source))

    def store(self, source_type, src_file, src_loc, raw_text, *, doc_type=None, doc_no=None, doc_date=None,
              title=None, tags=None, extraction, confidence=None, needs_review=False) -> int:
        """Mask through the gateway and store; raw text only in the restricted store."""
        self.rcon.execute("INSERT OR REPLACE INTO raw_text(src_file,src_loc,text) VALUES (?,?,?)",
                          (src_file, src_loc, raw_text))
        try:
            text = self.gw.for_index(raw_text)
            title_m = self.gw.for_index(title) if title else None
        except PrivacyViolation as e:
            text, title_m = "[WITHHELD: personal data could not be masked reliably]", None
            needs_review = True
            self.review("privacy", "warning", src_file, None, src_loc, str(e))
            self.bump("withheld")
        self.con.execute(
            """INSERT INTO evidence(source_type,src_file,src_loc,doc_type,doc_no,doc_date,title,text_masked,tags,
                                    extraction,confidence,needs_review)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(src_file,src_loc) DO UPDATE SET source_type=excluded.source_type,
                 doc_type=excluded.doc_type, doc_no=excluded.doc_no, doc_date=excluded.doc_date,
                 title=excluded.title, text_masked=excluded.text_masked, tags=excluded.tags,
                 extraction=excluded.extraction, confidence=excluded.confidence,
                 needs_review=excluded.needs_review""",
            (source_type, src_file, src_loc, doc_type, doc_no, doc_date, title_m, text, tags, extraction,
             confidence, int(needs_review)),
        )
        eid = self.con.execute("SELECT evidence_id FROM evidence WHERE src_file=? AND src_loc=?",
                               (src_file, src_loc)).fetchone()[0]
        for t in ("evidence_link", "evidence_page", "doc_field"):
            self.con.execute(f"DELETE FROM {t} WHERE evidence_id=?", (eid,))
        self.con.execute("DELETE FROM evidence_fts WHERE rowid=?", (eid,))
        self.con.execute("INSERT INTO evidence_fts(rowid, title, body) VALUES (?,?,?)", (eid, title_m or "", text))
        return eid

    def link(self, eid, job, method, status="linked", detail=None):
        self.con.execute(
            """INSERT INTO evidence_link(evidence_id,job_no,method,status,detail) VALUES (?,?,?,?,?)
               ON CONFLICT(evidence_id,job_no) DO UPDATE SET
                 status=CASE WHEN evidence_link.status='review' THEN excluded.status ELSE evidence_link.status END,
                 method=CASE WHEN evidence_link.status='review' THEN excluded.method ELSE evidence_link.method END,
                 detail=COALESCE(excluded.detail, evidence_link.detail)""",
            (eid, job, method, status, detail),
        )

    # -- linking ---------------------------------------------------------------------
    def resolve(self, ids: dict[str, set[str]], on_date: str | None, invoice_jobs: dict[str, set[str]] | None = None):
        """Jobs the identifiers point to: {job: method} for safe links, [(job, why)] for review."""
        known = lambda j: self.con.execute("SELECT 1 FROM job WHERE job_no=?", (j,)).fetchone()  # noqa: E731
        links: dict[str, str] = {}
        review: list[tuple[str | None, str]] = []
        for j in sorted(ids.get("job", ())):
            if known(j):
                links[j] = "job"
            else:
                review.append((None, f"mentions job {j}, which is not in the job list"))
        for table, key, method in (("job", "bl", "bl"), ("customs_decl", "form", "customs_form"),
                                   ("permit", "permit", "permit")):
            col = {"bl": "bl_no", "form": "form_no", "permit": "permit_no"}[key]
            for v in sorted(ids.get(key, ())):
                jobs = [r[0] for r in self.con.execute(f"SELECT job_no FROM {table} WHERE {col}=?", (v,))]
                if len(jobs) == 1:
                    links.setdefault(jobs[0], method)
                elif len(jobs) > 1:
                    review += [(j, f"{method} {v} is on several jobs") for j in jobs]
        if not links:  # an invoice number only links a document that has no reference of its own
            for inv in sorted(ids.get("invoice", ())):
                jobs = sorted((invoice_jobs or {}).get(inv, ()))
                if len(jobs) == 1:
                    links[jobs[0]] = "invoice"
                elif jobs:
                    review += [(j, f"invoice {inv} is linked to several jobs ({', '.join(jobs)})") for j in jobs]
        today = date.fromisoformat(on_date) if on_date else self.s.scenario_date
        cntr_jobs: dict[str, str] = {}
        for c in sorted(ids.get("container", ())):
            jobs, chosen, note = choose_job_for_container(self.con, c, today)
            if chosen and (len(jobs) == 1 or chosen in links or "chose the one active" in (note or "")):
                cntr_jobs.setdefault(chosen, f"container {c}")
            elif chosen:
                review.append((chosen, f"container {c} is on {len(jobs)} jobs; chose {chosen} by date ({note})"))
            elif jobs:
                review += [(j, f"container {c} on several jobs; cannot choose by date") for j in jobs]
        for j, why in cntr_jobs.items():
            if j in links:
                continue
            if links:  # container points somewhere else than the job/B/L references
                review.append((j, f"{why} points to {j}, but other references point to {', '.join(sorted(links))}"))
            else:
                links[j] = "container"
        strong = {j for j, m in links.items() if m in ("job", "bl", "customs_form", "permit")}
        if len(strong) > 1 and not ids.get("job"):
            # several jobs from B/L/form numbers alone: likely a mix-up, ask staff
            for j in strong:
                review.append((j, f"references point to several jobs: {', '.join(sorted(strong))}"))
                links.pop(j, None)
        return links, review

    def apply_links(self, eid, src_file, src_line, ids, on_date, invoice_jobs=None):
        links, review = self.resolve(ids, on_date, invoice_jobs)
        for j, method in links.items():
            self.link(eid, j, method)
        for j, why in review:
            if j and j not in links:
                self.link(eid, j, "review", "review", why)
            self.review("evidence_link", "warning", src_file, src_line, j or "", why)
        self.bump("links", len(links))
        self.bump("links_for_review", len([j for j, _ in review if j not in links]))
        return links

    def suggest_job(self, d: Document) -> list[str]:
        """Jobs whose customer is named in the document and whose ETA/ETD is near the document date."""
        from app.ingest.documents import normalise_party
        text = " " + normalise_party(d.text) + " "
        m = re.search(r"scan_(\d{4})(\d{2})(\d{2})", d.src_file)
        when = d.doc_date or (f"{m[1]}-{m[2]}-{m[3]}" if m else None)
        if not when:
            return []
        parties = [r for r in self.con.execute("SELECT party_id, name FROM party")
                   if len(normalise_party(r["name"])) >= 8 and f" {normalise_party(r['name'])} " in text]
        jobs = set()
        for p in parties:
            for j in self.con.execute(
                "SELECT job_no FROM job WHERE party_id=? AND eta_etd IS NOT NULL "
                "AND abs(julianday(eta_etd) - julianday(?)) <= 45", (p["party_id"], when)):
                jobs.add(j[0])
        return sorted(jobs)

    # -- sources ------------------------------------------------------------------------
    def harvest_people(self, tracker_path: Path | None, mails: list[Mail]):
        if tracker_path and tracker_path.exists():
            rows, _ = read_tracker(tracker_path, self.s.scenario_date.year)
            self.remember_people([r.pic for r in rows], "tracker:pic")
            self.remember_people([contact_name(r.contact) for r in rows], "tracker:contact")
        for m in mails:
            self.remember_people(m.people, "email")
        personal = [r[0] for r in self.con.execute("SELECT name FROM party WHERE name_personal=1")]
        self.remember_people(personal, "party:personal")

    def import_tracker(self, path: Path):
        f = self.rel(path)
        rows, problems = read_tracker(path, self.s.scenario_date.year)
        for sheet, row, detail in problems:
            self.review("evidence_extract", "warning", f, row, f"sheet={sheet}", detail)
        for r in rows:
            self.rcon.execute("INSERT OR REPLACE INTO tracker_person(src_file,src_loc,pic,contact) VALUES (?,?,?,?)",
                              (f, r.loc, r.pic, r.contact))
            text = "\n".join(x for x in [
                f"Job: {r.job or r.job_raw}", f"Customer/shipper: {r.party}" if r.party else "",
                f"B/L: {r.bl}" if r.bl else "", f"Containers: {', '.join(r.containers)}" if r.containers else "",
                f"Date (ETA/ETD): {r.date}" if r.date else "", f"Status: {r.status}" if r.status else "",
                f"Remarks: {r.remarks}" if r.remarks and r.remarks != r.status else "",
            ] if x)
            tags = remark_tags(f"{r.status} {r.remarks}")
            lang = remark_language(r.remarks)
            eid = self.store("tracker_row", f, r.loc, text, doc_date=r.date,
                             title=f"Tracker {r.sheet} row {r.row}",
                             tags=json.dumps({"tags": tags, "lang": lang}) if tags or lang else None,
                             extraction="cells")
            self.bump("tracker_rows")
            if r.bad_containers:
                self.review("evidence_extract", "warning", f, r.row, r.job or "",
                            f"sheet {r.sheet}: {len(r.bad_containers)} container number(s) fail the check digit")
            ids = {"job": {r.job} if r.job else set(), "bl": {r.bl} if r.bl else set(),
                   "container": set(r.containers)}
            links = self.apply_links(eid, f, r.row, ids, r.date)
            if r.job and r.job in links:
                # the row's own job wins; other columns disagreeing is worth a look
                job = self.con.execute("SELECT bl_no FROM job WHERE job_no=?", (r.job,)).fetchone()
                if r.bl and job and job["bl_no"] != r.bl:
                    self.review("evidence_link", "warning", f, r.row, r.job,
                                f"sheet {r.sheet}: B/L in tracker differs from the job list")
                moves = {m[0] for m in self.con.execute("SELECT cntr_no FROM container_move WHERE job_no=?", (r.job,))}
                extra = set(r.containers) - moves
                if moves and extra:
                    self.review("evidence_link", "info", f, r.row, r.job,
                                f"sheet {r.sheet}: {len(extra)} container(s) not in the job's movements")

    def import_mail(self, m: Mail):
        f = self.rel(m.path)
        raw = f"Subject: {m.subject}\nFrom: {m.from_name} ({m.from_domain})\nTo: {', '.join(m.to_names)}\n" \
              f"Date: {m.sent_at}\n\n{m.body}"
        eid = self.store("email", f, "message", raw, doc_date=m.date, title=m.subject, extraction="email",
                         tags=json.dumps({"tags": remark_tags(m.subject + " " + m.body)}))
        ids = identifiers(m.subject + "\n" + m.body, self.carriers)
        self.apply_links(eid, f, None, ids, m.date, self.invoice_jobs)
        self.bump("emails")

    def import_pdf(self, path: Path) -> list[tuple[int, Document]]:
        f = self.rel(path)
        pages = load_pages(path, self.rcon)
        docs = split_bundle(f, pages, self.carriers)
        name_ids = identifiers(path.stem.replace("_", " "), self.carriers)
        out = []
        for d in docs:
            if len(docs) == 1:  # the file name describes a single document (BL_<b/l>, K1_<job>, ...)
                for k, v in name_ids.items():
                    d.ids.setdefault(k, set()).update(v)
            eid = self.store("document", f, d.page_range, d.text, doc_type=d.doc_type, doc_no=d.doc_no,
                             doc_date=d.doc_date, title=f"{d.doc_type} {d.doc_no or ''}".strip(),
                             extraction=d.extraction, confidence=d.confidence, needs_review=d.needs_review)
            for p in d.pages:
                self.con.execute("INSERT INTO evidence_page VALUES (?,?,?,?,?)",
                                 (eid, p.number, p.extraction, p.rotation, p.confidence))
            self.rcon.execute("DELETE FROM field_raw WHERE evidence_id=?", (eid,))
            for fl in d.fields.values():
                self.rcon.execute("INSERT INTO field_raw VALUES (?,?,?,?)", (eid, fl.name, fl.raw, fl.norm))
                raw = self.gw.mask_text(fl.raw)
                norm = fl.norm if fl.name != "consignee" else self.gw.mask_text(fl.norm)
                self.con.execute("INSERT INTO doc_field VALUES (?,?,?,?,?,?,?)",
                                 (eid, fl.name, raw, norm, fl.unit, fl.page, int(fl.certain)))
            for why in d.review_reasons:
                self.review("evidence_extract", "warning", f, d.pages[0].number, d.page_range, why)
            self.bump(f"docs_{d.extraction}")
            self.bump("pages_rotated", sum(1 for p in d.pages if p.rotation))
            out.append((eid, d))
        return out

    # -- run --------------------------------------------------------------------------------
    def run(self) -> dict:
        ex = self.s.exports_dir
        tracker = ex / "Ops_Tracker.xlsx"
        mail_paths = sorted((ex / "emails").glob("*.eml")) if (ex / "emails").is_dir() else []
        pdf_paths = sorted((ex / "documents").glob("*.pdf")) if (ex / "documents").is_dir() else []
        mails = [read_mail(p) for p in mail_paths]

        self.rcon.execute("DELETE FROM known_person WHERE source IN ('email','tracker:pic','tracker:contact','party:personal')")
        self.harvest_people(tracker, mails)
        self.rcon.commit()
        self.gw = PrivacyGateway.from_settings(self.s, self.rcon)
        install_log_filter(self.gw)

        self.con.execute(f"DELETE FROM review_item WHERE kind IN ({','.join('?' * len(PHASE2_KINDS))})", PHASE2_KINDS)
        self.con.execute("DELETE FROM doc_comparison")

        if tracker.exists():
            self.import_tracker(tracker)
        docs: list[tuple[int, Document]] = []
        for p in pdf_paths:
            docs += self.import_pdf(p)
            log.info("read %s", p.name)
        # OCR may misread numbers: repair them against numbers known from the job list and native documents
        known = {
            "bl": {r[0] for r in self.con.execute("SELECT bl_no FROM job WHERE bl_no IS NOT NULL")},
            "container": {r[0] for r in self.con.execute("SELECT DISTINCT cntr_no FROM container_move")},
            "invoice": {i for _, d in docs if d.extraction == "native" for i in d.ids.get("invoice", ())},
        }
        for _, d in docs:
            if d.extraction != "native":
                for k, v in repair_ids(d.text, known).items():
                    d.ids.setdefault(k, set()).update(v)
                if not d.doc_no and d.doc_type in ("INV", "PL") and len(d.ids.get("invoice", ())) == 1:
                    d.doc_no = next(iter(d.ids["invoice"]))
                    self.con.execute("UPDATE evidence SET doc_no=? WHERE src_file=? AND src_loc=?",
                                     (d.doc_no, d.src_file, d.page_range))
        # documents first by their own references, then invoices through documents that carry them
        # invoice -> job, from documents that carry both an invoice number and a B/L/job reference;
        # native documents decide, OCR reads only fill invoices no native document covers
        self.invoice_jobs: dict[str, set[str]] = {}
        pending = []
        for native in (True, False):
            for eid, d in docs:
                if (d.extraction == "native") != native:
                    continue
                ids = {k: v for k, v in d.ids.items() if k != "invoice"}
                links = self.resolve(ids, d.doc_date)[0] if any(ids.values()) else {}
                for inv in d.ids.get("invoice", ()):
                    if native or inv not in self.invoice_jobs or not any(
                            x.extraction == "native" and inv in x.ids.get("invoice", ()) for _, x in docs):
                        for j in links:
                            self.invoice_jobs.setdefault(inv, set()).add(j)
                pending.append((eid, d))
        unlinked = []
        for eid, d in pending:
            links = self.apply_links(eid, d.src_file, d.pages[0].number, d.ids, d.doc_date, self.invoice_jobs)
            if not links and not self.con.execute("SELECT 1 FROM evidence_link WHERE evidence_id=?", (eid,)).fetchone():
                unlinked.append((eid, d))
        for eid, d in unlinked:
            # a page of a scanned bundle without its own reference belongs to the bundle's shipment,
            # if the other documents in the same file agree on one job
            sib = {r[0] for r in self.con.execute(
                "SELECT DISTINCT l.job_no FROM evidence e JOIN evidence_link l USING(evidence_id) "
                "WHERE e.src_file=? AND e.evidence_id<>? AND l.status='linked'", (d.src_file, eid))}
            if len(sib) == 1 and d.doc_type != "UNKNOWN":
                self.link(eid, sib.pop(), "bundle", "linked", "no own reference; same scan bundle as linked documents")
                self.bump("links_bundle")
                continue
            sugg = self.suggest_job(d) if d.doc_type != "UNKNOWN" else []
            if len(sugg) == 1:
                self.link(eid, sugg[0], "suggested", "review",
                          "no shipment reference; party name and date fit this job only: confirm")
                self.review("evidence_link", "warning", d.src_file, d.pages[0].number, sugg[0],
                            f"{d.doc_type} {d.page_range} has no shipment reference; suggested job {sugg[0]} "
                            f"(party and date match): confirm")
                self.bump("links_suggested")
            else:
                self.review("evidence_link", "warning", d.src_file, d.pages[0].number, d.page_range,
                            f"{d.doc_type} document could not be linked to a shipment"
                            + (f" ({len(sugg)} candidate jobs by party and date)" if sugg else ""))
                self.bump("docs_unlinked")
        for m in mails:
            self.import_mail(m)

        from app.compare import compare_all
        self.counts.update(compare_all(self.con, self.gw, self.rcon))
        self.con.commit()
        self.rcon.commit()
        return dict(sorted(self.counts.items()))


def run_evidence_import(settings: Settings) -> dict:
    return EvidenceImporter(settings).run()
