"""AI-assisted random review of document<->entry bookings (Sanity tab).

An independent *second read*: for a random sample of document<->entry links
(``allocations`` and ``entry_document_links``), Sonnet re-reads the original
source document from R2 and reconciles it against how the booking was actually
recorded -- amount, provider, addressee, date, VAT, account, document type --
and returns a structured verdict. Suspect pairs are surfaced for a human to
confirm; nothing is auto-corrected.

This is purely a control surface. It reads the ledger read-only and writes only
to ``ai_document_check_runs`` / ``ai_document_check_results``. It complements the
mechanical ``audit.py`` checks (which only tie out amounts) with a *semantic*
check that catches the AI/matching false positives ``audit.py`` cannot see
(mis-parses, wrong attachment, wrong addressee in an intercompany structure).

The document already goes to the Anthropic API at import (``docparse.py``), so
re-sending it for review crosses no new data boundary.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import random
from concurrent.futures import ThreadPoolExecutor, as_completed

from komptine.branding import display_name
from komptine.exercise import exercise_end, exercise_start

logger = logging.getLogger("komptine.ai_review")

MODEL = "claude-sonnet-5"
MAX_SAMPLE = 50  # hard cap of pairs per run (bounds cost + request time)
CONCURRENCY = 6  # concurrent model calls
MAX_FILE_BYTES = 10 * 1024 * 1024

VERDICTS = ("ok", "suspect", "wrong", "unverifiable")

ERROR_TYPES = (
    "amount_mismatch",
    "wrong_provider",
    "wrong_addressee",
    "date_mismatch",
    "vat_mismatch",
    "account_implausible",
    "not_an_invoice",
    "wrong_sign",
    "other",
)

_CHECK_FIELDS = ("amount", "provider", "addressee", "date", "vat", "account", "doc_type")

_SUPPORTED_MEDIA = {"application/pdf", "image/jpeg", "image/png"}

_EXT_MEDIA = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}

_REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "checks": {
            "type": "object",
            "properties": {
                field: {
                    "type": "object",
                    "properties": {
                        # Plain strings, not nullable: the Anthropic structured-output
                        # compiler caps union-typed parameters at 16, and 7 fields x 3
                        # nullable values would be 21. The model uses "" when N/A.
                        "status": {"type": "string", "enum": ["match", "mismatch", "unknown"]},
                        "document_value": {"type": "string"},
                        "booked_value": {"type": "string"},
                        "note": {"type": "string"},
                    },
                    "required": ["status", "document_value", "booked_value", "note"],
                    "additionalProperties": False,
                }
                for field in _CHECK_FIELDS
            },
            "required": list(_CHECK_FIELDS),
            "additionalProperties": False,
        },
        "error_types": {"type": "array", "items": {"type": "string", "enum": list(ERROR_TYPES)}},
        "summary": {"type": "string"},
    },
    "required": ["verdict", "confidence", "checks", "error_types", "summary"],
    "additionalProperties": False,
}

_SYSTEM_TEMPLATE = """\
You are an independent second reviewer auditing a Belgian accounting booking for \
"{company}"{vat_clause}. You are given (1) the ORIGINAL SOURCE DOCUMENT (attached: \
an invoice, credit note, or receipt) and (2) a JSON description of HOW IT WAS BOOKED \
in the accounts. Read the document yourself and judge whether the booking is genuinely \
supported by it. Do NOT trust the booked fields — read the document independently and \
compare against them.

Check each of:
- amount: does the document total (montant TTC / total due) match the booked amount?
- provider: is the document issued by the booked supplier/counterparty (name, VAT number)?
- addressee: is the document actually addressed / billed to "{company}"? Flag hard if it \
is billed to a DIFFERENT company or to a private individual: a document addressed to \
someone else does not support this company's booking.
- date: is the document date consistent with the booking date/period?
- vat: do the VAT rate(s), amount(s) and treatment (normal / reverse-charge / intra-EU / \
exempt) agree with what was booked?
- account: is the booked GL account plausible for the nature of this document?
- doc_type: is this really an invoice / credit note / receipt (not a quote, order form, \
delivery note, or statement), and is a credit note booked with the correct sign?

Verdicts:
- "ok": the document clearly supports the booking on all material points.
- "suspect": a plausible but non-certain concern a human should look at.
- "wrong": a clear, material mismatch (wrong amount, wrong provider, wrong addressee, ...).
- "unverifiable": the document is unreadable or lacks the information needed to judge.

For each check, set status match/mismatch/unknown with the document_value you read vs the \
booked_value, and a short note; use an empty string "" for any value that does not apply. \
List concrete error_types only for real problems. Keep \
"summary" to one factual sentence in French. Be precise and conservative: use "wrong" only \
when the mismatch is clear from the document itself."""

_USER_TEMPLATE = (
    "Voici l'écriture telle qu'enregistrée dans les comptes. Compare-la à la pièce "
    "jointe et rends ton verdict structuré.\n\n{booked}"
)


# --------------------------------------------------------------------------- #
# Configuration / client
# --------------------------------------------------------------------------- #
def is_configured() -> bool:
    """True when both the model API key and R2 storage are available."""
    from komptine import storage

    return bool(os.environ.get("ANTHROPIC_API_KEY")) and storage.is_configured()


def _get_client():
    import anthropic

    return anthropic.Anthropic()


# --------------------------------------------------------------------------- #
# Universe + sampling
# --------------------------------------------------------------------------- #
def count_documented_pairs(conn, year: int) -> int:
    """Number of non-void document<->entry links whose entry falls in ``year``."""
    lo, hi = exercise_start(conn, year), exercise_end(conn, year)
    row = conn.execute(
        "SELECT "
        "(SELECT COUNT(*) FROM allocations a "
        "   JOIN documents d ON d.id = a.document_id "
        "   JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id "
        "   WHERE d.is_void = 0 AND je.entry_date >= ? AND je.entry_date <= ?) "
        "+ "
        "(SELECT COUNT(*) FROM entry_document_links e "
        "   JOIN documents d ON d.id = e.document_id "
        "   JOIN journal_entries je ON je.id = e.entry_id "
        "   WHERE d.is_void = 0 AND je.entry_date >= ? AND je.entry_date <= ?) AS n",
        (lo, hi, lo, hi),
    ).fetchone()
    return int(row["n"]) if row and row["n"] is not None else 0


def count_entries(conn, year: int) -> int:
    """Total posted (non-opening) journal entries in ``year`` — shown as FYI."""
    lo, hi = exercise_start(conn, year), exercise_end(conn, year)
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM journal_entries "
        "WHERE journal_code != 'OUV' AND entry_date >= ? AND entry_date <= ?",
        (lo, hi),
    ).fetchone()
    return int(row["n"]) if row and row["n"] is not None else 0


def _universe(conn, year: int) -> list[dict]:
    lo, hi = exercise_start(conn, year), exercise_end(conn, year)
    rows = conn.execute(
        "SELECT 'alloc' AS link_type, a.id AS link_id, a.document_id AS document_id, "
        "  a.bank_transaction_id AS bank_transaction_id, a.allocated_amount AS allocated_amount, "
        "  je.id AS entry_id, je.entry_date AS entry_date "
        "FROM allocations a "
        "JOIN documents d ON d.id = a.document_id "
        "JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        "JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id "
        "WHERE d.is_void = 0 AND je.entry_date >= ? AND je.entry_date <= ? "
        "UNION ALL "
        "SELECT 'edl', e.id, e.document_id, NULL, e.allocated_amount, je.id, je.entry_date "
        "FROM entry_document_links e "
        "JOIN documents d ON d.id = e.document_id "
        "JOIN journal_entries je ON je.id = e.entry_id "
        "WHERE d.is_void = 0 AND je.entry_date >= ? AND je.entry_date <= ?",
        (lo, hi, lo, hi),
    ).fetchall()
    out = [
        {
            "link_type": r["link_type"],
            "link_id": int(r["link_id"]),
            "document_id": r["document_id"],
            "bank_transaction_id": (
                int(r["bank_transaction_id"]) if r["bank_transaction_id"] is not None else None
            ),
            "allocated_amount": r["allocated_amount"],
            "entry_id": int(r["entry_id"]) if r["entry_id"] is not None else None,
            "entry_date": r["entry_date"],
        }
        for r in rows
    ]
    # Deterministic order so (seed, universe) -> reproducible draw.
    out.sort(key=lambda p: (p["link_type"], p["link_id"]))
    return out


def _sample(universe: list[dict], n: int, seed: int) -> list[dict]:
    k = max(0, min(n, len(universe)))
    return random.Random(seed).sample(universe, k)


# --------------------------------------------------------------------------- #
# Context assembly (main thread — no DB access happens inside worker threads)
# --------------------------------------------------------------------------- #
def _in_clause(ids: list) -> str:
    return ",".join("?" for _ in ids)


def _build_contexts(conn, sample: list[dict], company_name: str) -> list[dict]:
    doc_ids = list({p["document_id"] for p in sample})
    entry_ids = list({p["entry_id"] for p in sample if p["entry_id"] is not None})
    bank_ids = list(
        {p["bank_transaction_id"] for p in sample if p["bank_transaction_id"] is not None}
    )

    docs: dict[str, dict] = {}
    doc_vat: dict[str, list] = {}
    if doc_ids:
        for r in conn.execute(
            "SELECT d.id, d.supplier_or_customer, d.document_number, d.document_date, "
            "  d.document_type, d.amount_incl_vat, d.amount_excl_vat, d.vat_amount, d.currency, "
            "  d.file_key, d.source_file, df.content_type, df.filename, e.name AS addressee_name "
            "FROM documents d "
            "LEFT JOIN document_files df ON df.id = d.file_key "
            "LEFT JOIN entities e ON e.id = d.addressee_entity_id "
            f"WHERE d.id IN ({_in_clause(doc_ids)})",
            doc_ids,
        ).fetchall():
            docs[r["id"]] = dict(r)
        for r in conn.execute(
            "SELECT document_id, vat_rate, base_amount, vat_amount, vat_grid_code "
            f"FROM document_vat_lines WHERE document_id IN ({_in_clause(doc_ids)})",
            doc_ids,
        ).fetchall():
            doc_vat.setdefault(r["document_id"], []).append(
                {
                    "vat_rate": r["vat_rate"],
                    "base_amount": r["base_amount"],
                    "vat_amount": r["vat_amount"],
                    "vat_grid_code": r["vat_grid_code"],
                }
            )

    entries: dict[int, dict] = {}
    lines: dict[int, list] = {}
    if entry_ids:
        for r in conn.execute(
            "SELECT id, entry_date, journal_code, description FROM journal_entries "
            f"WHERE id IN ({_in_clause(entry_ids)})",
            entry_ids,
        ).fetchall():
            entries[int(r["id"])] = dict(r)
        for r in conn.execute(
            "SELECT jel.entry_id, jel.account_code, jel.debit, jel.credit, a.label "
            "FROM journal_entry_lines jel "
            "LEFT JOIN accounts a ON a.code = jel.account_code "
            f"WHERE jel.entry_id IN ({_in_clause(entry_ids)})",
            entry_ids,
        ).fetchall():
            lines.setdefault(int(r["entry_id"]), []).append(
                {
                    "account_code": r["account_code"],
                    "label": r["label"],
                    "debit": r["debit"],
                    "credit": r["credit"],
                }
            )

    banks: dict[int, dict] = {}
    if bank_ids:
        for r in conn.execute(
            "SELECT id, tx_date, counterparty_name, amount, currency, free_comm, structured_comm "
            f"FROM bank_transactions WHERE id IN ({_in_clause(bank_ids)})",
            bank_ids,
        ).fetchall():
            banks[int(r["id"])] = dict(r)

    contexts: list[dict] = []
    for p in sample:
        doc = docs.get(p["document_id"], {})
        ent = entries.get(p["entry_id"], {}) if p["entry_id"] is not None else {}
        bt = banks.get(p["bank_transaction_id"]) if p["bank_transaction_id"] is not None else None
        booked = {
            "company": company_name,
            "entry_id": p["entry_id"],
            "entry_date": ent.get("entry_date"),
            "journal_code": ent.get("journal_code"),
            "entry_description": ent.get("description"),
            "accounts": lines.get(p["entry_id"], []),
            "allocated_amount": p["allocated_amount"],
            "bank_transaction": (
                {
                    "tx_date": bt["tx_date"],
                    "counterparty_name": bt["counterparty_name"],
                    "amount": bt["amount"],
                    "currency": bt["currency"],
                    "free_comm": bt["free_comm"],
                    "structured_comm": bt["structured_comm"],
                }
                if bt
                else None
            ),
            "document_as_recorded": {
                "supplier_or_customer": doc.get("supplier_or_customer"),
                "document_number": doc.get("document_number"),
                "document_date": doc.get("document_date"),
                "document_type": doc.get("document_type"),
                "amount_incl_vat": doc.get("amount_incl_vat"),
                "amount_excl_vat": doc.get("amount_excl_vat"),
                "vat_amount": doc.get("vat_amount"),
                "currency": doc.get("currency"),
                "vat_lines": doc_vat.get(p["document_id"], []),
                "filename": doc.get("filename") or doc.get("source_file"),
            },
            "addressee_recorded": doc.get("addressee_name"),
        }
        contexts.append(
            {
                "pair": p,
                "file_key": doc.get("file_key") or None,
                "content_type": doc.get("content_type"),
                "filename": doc.get("filename") or doc.get("source_file"),
                "supplier": doc.get("supplier_or_customer"),
                "booked_amount": doc.get("amount_incl_vat"),
                "booked": booked,
            }
        )
    return contexts


# --------------------------------------------------------------------------- #
# Per-pair review
# --------------------------------------------------------------------------- #
def _media_type(content_type: str | None, filename: str | None) -> str | None:
    if content_type and content_type.split(";")[0].strip() in _SUPPORTED_MEDIA:
        return content_type.split(";")[0].strip()
    if filename:
        dot = filename.rfind(".")
        if dot >= 0:
            return _EXT_MEDIA.get(filename[dot:].lower())
    return None


def _res(
    ctx: dict, verdict: str, confidence: str, error_types: list, summary: str, checks: dict
) -> dict:
    p = ctx["pair"]
    return {
        "link_type": p["link_type"],
        "link_id": p["link_id"],
        "entry_id": p["entry_id"],
        "entry_date": p["entry_date"],
        "document_id": p["document_id"],
        "bank_transaction_id": p["bank_transaction_id"],
        "supplier": ctx.get("supplier"),
        "booked_amount": ctx.get("booked_amount"),
        "verdict": verdict,
        "confidence": confidence,
        "error_types": error_types,
        "summary": summary,
        "checks": checks,
    }


def _system_prompt(company_name: str, company_vat: str | None) -> str:
    vat_clause = f" (numéro de TVA {company_vat})" if company_vat else ""
    return _SYSTEM_TEMPLATE.format(company=company_name, vat_clause=vat_clause)


def _parse_response(resp) -> dict | None:
    import re

    # Find the text block: with some models a thinking block can precede it, so
    # never assume content[0] is the answer.
    text = next((b.text for b in (resp.content or []) if getattr(b, "type", None) == "text"), None)
    if not text or not text.strip():
        return None
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or parsed.get("verdict") not in VERDICTS:
        return None
    return parsed


def _review_pair(client, company_name: str, company_vat: str | None, ctx: dict) -> dict:
    """Fetch the document, ask the model, return a result dict. Never raises —
    any failure degrades to an ``unverifiable`` verdict with a reason."""
    from komptine import storage

    file_key = ctx["file_key"]
    if not file_key:
        return _res(ctx, "unverifiable", "low", [], "Pièce absente : aucun fichier attaché.", {})

    media = _media_type(ctx["content_type"], ctx["filename"])
    try:
        data, filename, real_ctype = storage.download_file(file_key)
    except Exception as exc:  # noqa: BLE001 — degrade, don't fail the whole run
        logger.warning("ai_review: download failed for %s: %s", file_key, exc)
        return _res(ctx, "unverifiable", "low", [], "Fichier introuvable dans le stockage.", {})

    media = _media_type(real_ctype, filename) or media
    if media not in _SUPPORTED_MEDIA:
        return _res(
            ctx,
            "unverifiable",
            "low",
            [],
            f"Format non pris en charge ({real_ctype or filename}).",
            {},
        )
    if len(data) > MAX_FILE_BYTES:
        return _res(ctx, "unverifiable", "low", [], "Fichier trop volumineux pour le contrôle.", {})

    b64 = base64.standard_b64encode(data).decode("ascii")
    block_type = "document" if media == "application/pdf" else "image"
    content_block = {
        "type": block_type,
        "source": {"type": "base64", "media_type": media, "data": b64},
    }
    booked_text = _USER_TEMPLATE.format(
        booked=json.dumps(ctx["booked"], ensure_ascii=False, indent=2)
    )
    try:
        resp = client.messages.create(
            model=MODEL,
            max_tokens=2048,
            # Disable extended thinking: claude-sonnet-5 thinks by default and would
            # otherwise spend the whole token budget reasoning and never emit the JSON.
            thinking={"type": "disabled"},
            system=_system_prompt(company_name, company_vat),
            messages=[
                {
                    "role": "user",
                    "content": [content_block, {"type": "text", "text": booked_text}],
                }
            ],
            output_config={"format": {"type": "json_schema", "schema": _REVIEW_SCHEMA}},
            timeout=90.0,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "ai_review: model call failed for doc %s: %s", ctx["pair"]["document_id"], exc
        )
        return _res(ctx, "unverifiable", "low", [], "Échec de l'appel au modèle.", {})

    parsed = _parse_response(resp)
    if parsed is None:
        return _res(ctx, "unverifiable", "low", [], "Réponse du modèle illisible.", {})

    error_types = [t for t in parsed.get("error_types", []) if t in ERROR_TYPES]
    confidence = (
        parsed.get("confidence")
        if parsed.get("confidence") in ("high", "medium", "low")
        else "medium"
    )
    return _res(
        ctx,
        parsed["verdict"],
        confidence,
        error_types,
        (parsed.get("summary") or "").strip(),
        parsed.get("checks") or {},
    )


# --------------------------------------------------------------------------- #
# Run orchestration
# --------------------------------------------------------------------------- #
def _company_identity(conn) -> tuple[str, str | None]:
    # Positional access: the production libsql row raises KeyError when indexed by
    # the column named "key" (in-memory sqlite tolerates it, hence the test gap).
    # Mirrors dashboard.py's positional read of company_info.
    rows = conn.execute("SELECT key, value FROM company_info").fetchall()
    ci = {row[0]: row[1] for row in rows}
    return ci.get("name", display_name()), ci.get("vat_number")


def run_review(
    conn,
    year: int,
    n: int,
    *,
    seed: int | None = None,
    created_by: str | None = None,
) -> int:
    """Draw a random sample of document<->entry pairs, review each with the model,
    persist the findings, and return the run id. Runs the model calls
    concurrently (bounded); no DB access happens inside worker threads."""
    if not is_configured():
        from komptine.exceptions import ValidationError

        raise ValidationError(
            "Contrôle IA indisponible : clé API Anthropic ou stockage R2 non configuré."
        )

    if n < 1:
        from komptine.exceptions import ValidationError

        raise ValidationError("Le nombre de paires à contrôler doit être au moins 1.")
    n = min(n, MAX_SAMPLE)

    company_name, company_vat = _company_identity(conn)
    universe = _universe(conn, year)
    if seed is None:
        seed = random.randrange(1, 2**31)
    sample = _sample(universe, n, seed)

    cur = conn.execute(
        "INSERT INTO ai_document_check_runs "
        "(year, requested_n, universe_size, sampled_n, seed, model, status, created_by) "
        "VALUES (?, ?, ?, ?, ?, ?, 'running', ?)",
        (year, n, len(universe), len(sample), seed, MODEL, created_by),
    )
    run_id = int(cur.lastrowid)
    conn.commit()

    counts = {v: 0 for v in VERDICTS}
    try:
        if sample:
            contexts = _build_contexts(conn, sample, company_name)
            client = _get_client()
            results: list = [None] * len(contexts)
            with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
                futures = {
                    pool.submit(_review_pair, client, company_name, company_vat, ctx): i
                    for i, ctx in enumerate(contexts)
                }
                for fut in as_completed(futures):
                    i = futures[fut]
                    try:
                        results[i] = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("ai_review: worker crashed: %s", exc)
                        results[i] = _res(
                            contexts[i],
                            "unverifiable",
                            "low",
                            [],
                            "Erreur interne du contrôle.",
                            {},
                        )
            for res in results:
                counts[res["verdict"]] += 1
                conn.execute(
                    "INSERT INTO ai_document_check_results "
                    "(run_id, link_type, link_id, entry_id, entry_date, document_id, "
                    " bank_transaction_id, supplier, booked_amount, verdict, confidence, "
                    " error_types, checks_json, summary) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        res["link_type"],
                        res["link_id"],
                        res["entry_id"],
                        res["entry_date"],
                        res["document_id"],
                        res["bank_transaction_id"],
                        res["supplier"],
                        res["booked_amount"],
                        res["verdict"],
                        res["confidence"],
                        json.dumps(res["error_types"]),
                        json.dumps(res["checks"], ensure_ascii=False),
                        res["summary"],
                    ),
                )
        conn.execute(
            "UPDATE ai_document_check_runs SET status = 'completed', "
            "completed_at = datetime('now'), ok_count = ?, suspect_count = ?, "
            "wrong_count = ?, unverifiable_count = ? WHERE id = ?",
            (counts["ok"], counts["suspect"], counts["wrong"], counts["unverifiable"], run_id),
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        logger.exception("ai_review: run %s failed", run_id)
        conn.execute(
            "UPDATE ai_document_check_runs SET status = 'failed', "
            "completed_at = datetime('now'), error = ? WHERE id = ?",
            (str(exc)[:500], run_id),
        )
        conn.commit()
        raise

    return run_id


# --------------------------------------------------------------------------- #
# Read-back
# --------------------------------------------------------------------------- #
def _run_row(row) -> dict:
    d = dict(row)
    for k in ("id", "year", "requested_n", "universe_size", "sampled_n", "seed"):
        if d.get(k) is not None:
            d[k] = int(d[k])
    for k in ("ok_count", "suspect_count", "wrong_count", "unverifiable_count"):
        d[k] = int(d.get(k) or 0)
    return d


def get_run(conn, run_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM ai_document_check_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    run = _run_row(row)
    results = []
    _verdict_rank = {"wrong": 0, "suspect": 1, "unverifiable": 2, "ok": 3}
    for r in conn.execute(
        "SELECT * FROM ai_document_check_results WHERE run_id = ? ORDER BY id", (run_id,)
    ).fetchall():
        d = dict(r)
        d["id"] = int(d["id"])
        d["error_types"] = json.loads(d["error_types"]) if d.get("error_types") else []
        d["checks"] = json.loads(d["checks_json"]) if d.get("checks_json") else {}
        d.pop("checks_json", None)
        results.append(d)
    results.sort(key=lambda x: (_verdict_rank.get(x["verdict"], 9), x["id"]))
    return {"run": run, "results": results}


def list_runs(conn, year: int, limit: int = 10) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM ai_document_check_runs WHERE year = ? ORDER BY id DESC LIMIT ?",
        (year, limit),
    ).fetchall()
    return [_run_row(r) for r in rows]
