"""AI-powered document parsing via Claude API."""

from __future__ import annotations

import base64
import datetime
import json
import logging
import os
import re
import time
from decimal import Decimal, InvalidOperation

from komptine.branding import display_name
from komptine.exceptions import DocParseError, KomptineError

logger = logging.getLogger("komptine.docparse")

_client = None
_last_cached_call: float = 0.0
_CACHE_TTL = 300  # Anthropic prompt cache TTL in seconds

MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB
#: The model that reads documents. ``komptine.ingest`` prices the reading by it.
PARSE_MODEL = "claude-sonnet-5"
#: A reading's answer at most, in tokens, the model's thinking included (billed as output).
#: Headroom for claude-sonnet-5's thinking and the JSON: with only 2048, a long thinking
#: pass could use the whole budget and truncate (or omit) the answer. Billed only for the
#: tokens produced, but ``komptine.ingest`` counts each call at all of it before sending.
MAX_TOKENS = 8192

#: The time one reading call may take: the Anthropic SDK's own default for a call that
#: does not stream. A reading thinks and answers within its max_tokens (8,192), which can
#: take minutes; the 30 seconds it had cut readings that the server went on to finish and
#: bill, and the retries sent them again.
REQUEST_TIMEOUT_S = 600.0
#: Opening the connection: a call that never connected reached nobody and costs nothing.
CONNECT_TIMEOUT_S = 5.0
#: The longest wait a ``retry-after`` answer (rate limit, overload) gets before the resend.
_RETRY_AFTER_MAX_S = 60.0


class CallRefusedError(KomptineError):
    """The client declined to send a reading call (``komptine.ingest``: it could cross the cap).

    Never retried, and not a failed reading: nothing was sent.
    """


#: The HTTP clients the Anthropic SDK is built on: httpx up to the 0.x versions, httpx2
#: from 2.0 — the SDK uv.lock pins, the one the agents run through ``uv run``.
_HTTP_CLIENT_PACKAGES = ("httpx", "httpx2")
#: Their exceptions for a call that never reached the server: the connection was refused
#: or not opened in time, or no connection of the pool came free.
_NEVER_CONNECTED_ERRORS = ("ConnectError", "ConnectTimeout", "PoolTimeout")


def _never_connected(exc: BaseException | None) -> bool:
    """Whether ``exc`` is an HTTP client's « the call never reached the server ».

    Known by the class (or a class it derives from) and the package that defines it,
    httpx or httpx2: neither is imported, so each SDK generation is recognised without
    the other installed.
    """
    if exc is None:
        return False
    return any(
        cls.__name__ in _NEVER_CONNECTED_ERRORS
        and cls.__module__.partition(".")[0] in _HTTP_CLIENT_PACKAGES
        for cls in type(exc).__mro__
    )


def may_have_been_billed(exc: BaseException) -> bool:
    """Whether a call that raised may still have been read, and billed, by the API.

    No when the API answered with an error status (an error is not billed) or when the
    connection was never made (:func:`_never_connected`, under either SDK). Yes
    otherwise: a timeout or a connection lost after the request left, and anything this
    function does not know — the server may have finished the work.
    """
    import anthropic

    if isinstance(exc, anthropic.APIStatusError):
        return False
    never_connected = isinstance(exc, anthropic.APIConnectionError) and _never_connected(
        exc.__cause__
    )
    return not never_connected


def make_client(*, max_retries: int):
    """A new Anthropic client; ``max_retries`` is the SDK's own resending (0: none)."""
    import anthropic

    return anthropic.Anthropic(max_retries=max_retries)


_ALLOWED_TYPES: dict[str, tuple[bytes, str]] = {
    ".pdf": (b"%PDF", "application/pdf"),
    ".jpg": (b"\xff\xd8\xff", "image/jpeg"),
    ".jpeg": (b"\xff\xd8\xff", "image/jpeg"),
    ".png": (b"\x89PNG\r\n\x1a\n", "image/png"),
}

_VALID_DOC_TYPES = {
    "purchase_invoice",
    "sale_invoice",
    "credit_note_purchase_reversal",
    "credit_note_sale_reversal",
    "tax_govt",
    "receipt",
    "other",
}

DOCUMENT_FIELDS = (
    "document_type",
    "supplier_or_customer",
    "document_number",
    "document_date",
    "due_date",
    "amount_excl_vat",
    "vat_amount",
    "amount_incl_vat",
    "currency",
    "description",
    "supplier_country_code",
    "supplier_vat",
    "structured_comm",
    "payment_reference",
    "vat_lines",
)


_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "document_type": {
            "type": "string",
            "enum": [
                "purchase_invoice",
                "sale_invoice",
                "credit_note_purchase_reversal",
                "credit_note_sale_reversal",
                "tax_govt",
                "receipt",
                "other",
            ],
        },
        "supplier_or_customer": {"type": ["string", "null"]},
        "document_number": {"type": ["string", "null"]},
        "document_date": {"type": ["string", "null"], "description": "ISO YYYY-MM-DD"},
        "due_date": {"type": ["string", "null"], "description": "ISO YYYY-MM-DD"},
        "amount_excl_vat": {"type": ["string", "null"], "description": "Decimal string, 2dp"},
        "vat_amount": {"type": ["string", "null"], "description": "Decimal string, 2dp"},
        "amount_incl_vat": {"type": ["string", "null"], "description": "Decimal string, 2dp"},
        "currency": {"type": "string", "default": "EUR"},
        "description": {"type": ["string", "null"]},
        "supplier_country_code": {"type": ["string", "null"]},
        "supplier_vat": {"type": ["string", "null"]},
        "structured_comm": {"type": ["string", "null"]},
        "payment_reference": {"type": ["string", "null"]},
        "vat_lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "vat_rate": {
                        "type": "string",
                        "description": "Decimal: 0.00, 0.06, 0.12, or 0.21",
                    },
                    "base_amount": {"type": "string", "description": "Decimal string, 2dp"},
                    "vat_amount": {"type": "string", "description": "Decimal string, 2dp"},
                    "vat_grid_code": {
                        "type": "string",
                        # Must match _VALID_GRID_CODES / vat.py grid sets, incl. the
                        # sale grids (45/46/47) and WRITEOFF — the API constrains
                        # output to this enum, so an omitted code can never be emitted.
                        "enum": [
                            "81",
                            "82",
                            "83",
                            "86",
                            "87",
                            "88",
                            "45",
                            "00",
                            "44",
                            "01",
                            "02",
                            "03",
                            "46",
                            "47",
                            "TAX",
                            "OTHER",
                            "WRITEOFF",
                        ],
                    },
                },
                "required": ["vat_rate", "base_amount", "vat_amount", "vat_grid_code"],
                "additionalProperties": False,
            },
        },
    },
    "required": list(DOCUMENT_FIELDS),
    "additionalProperties": False,
}

_SYSTEM_PROMPT_TEMPLATE = """\
You are an expert Belgian accounting document parser. Extract structured data \
from the uploaded invoice or credit note.

You are working for the company "{company_name}"{company_vat_clause}. This determines document_type:
- If "{company_name}" is the SENDER (supplier/issuer) of the invoice, \
it is a "sale_invoice" or "credit_note_sale_reversal".
- If "{company_name}" is the RECIPIENT (customer/buyer), \
it is a "purchase_invoice" or "credit_note_purchase_reversal".
- Look at the "from"/"supplier"/"expéditeur"/"van" fields vs the \
"to"/"customer"/"destinataire"/"aan" fields to determine direction.

Belgian-specific rules:
- VAT numbers: format BE0NNN.NNN.NNN (10 digits after country code). \
Common EU formats: FR, NL, DE, LU. \
The "supplier_vat" field must be the VAT number of the OTHER party \
(the supplier on purchase invoices, the customer on sale invoices), \
NOT the VAT number of {company_name}. \
{own_vat_instruction}Documents typically show both parties' VAT numbers — \
make sure you pick the correct one. \
For non-EU suppliers without a VAT number (e.g. US, UK companies), use their \
company registration number, EIN, tax ID, or similar unique identifier as \
supplier_vat — any unique company identifier is better than null.
- Structured communication (gestructureerde mededeling): \
+++NNN/NNNN/NNNNN+++ — exactly 12 digits with modulo-97 check.
- Belgian VAT rates: 0%, 6%, 12%, 21%. The 21% rate is most common for services.
- Only Belgian VAT rates (0%, 6%, 12%, 21%) are recoverable. If the invoice \
shows a non-Belgian VAT rate (e.g. 20% French TVA, 19% German MwSt, 25% Danish moms, \
any rate that is not exactly 0/6/12/21), that VAT is NOT recoverable. \
Fold the VAT amount into the base amount and record it as a single 0% vat_line \
(base_amount = base + foreign VAT, vat_amount = "0.00", vat_rate = "0.00"). \
Never output a vat_rate that is not 0.00, 0.06, 0.12, or 0.21. \
For such a foreign-VAT document, amount_incl_vat AND the single folded \
base_amount are the GROSS total the customer actually pays — the total \
INCLUDING the non-recoverable foreign VAT — never a "Total excluding VAT" / \
net subtotal. Foreign hotel folios in particular list both a "Total Excluding \
VAT" (or "Taxable Amount") and a gross "Total Amount Payable"/"Balance"/"Total \
Amount Due": always take the gross payable, not the pre-VAT subtotal.
- VAT grid codes depend on the document direction — pick from the set that \
matches document_type; NEVER put a purchase grid on a sale invoice or vice versa:
  * PURCHASE invoices ("purchase_invoice"/"credit_note_purchase_reversal") that \
carry Belgian VAT at a positive rate (6/12/21%): \
81 = goods/raw materials, 82 = services/misc, 83 = capital goods \
(investissements/capex).
  * A purchase line can be 0% for TWO very different reasons — decide which \
one applies BEFORE choosing the grid; do not default a 0% line to 82:
    (a) REVERSE CHARGE / intra-EU acquisition — the supplier billed WITHOUT \
charging VAT because {company_name} must self-assess it. Cues, in ANY language: \
"autoliquidation", "reverse charge", "VAT to be accounted for by the recipient", \
"TVA déclarée/acquittée par le preneur/l'acheteur", "médecontractant"/\
"medecontractant", "btw verlegd", "verlegging van heffing", "btw te voldoen door \
medecontractant", "KB nr 1"/"art. 20", "art. 194/196/44", an intra-community \
exemption ("§6a UStG", "art. 138", "intracommunautaire"/"intracommunautair"), \
or a supplier established in ANOTHER country showing 0% and quoting \
{company_name}'s VAT number. Assign: 86 = intra-EU acquisition of GOODS, \
88 = intra-EU acquisition of SERVICES (supplier established in another EU \
member state), 87 = domestic co-contractor works (construction/immovable works) \
OR any OTHER reverse charge where the declarant owes the VAT — including a \
service from a supplier OUTSIDE the EU (e.g. US/UK/CH software or SaaS). \
NEVER grid 45 (sale-only). vat_rate 0, vat_amount 0.
    (b) IRRECOVERABLE FOREIGN VAT — the supplier DID charge a non-Belgian rate \
(20% FR TVA, 19% DE MwSt, a hotel/restaurant/fuel/car-rental consumed abroad). \
Per the foreign-VAT rule above, fold that VAT into the base as a single 0% line \
and KEEP it on 81/82/83 (usually 82). This is NOT reverse charge — do not use \
86/87/88.
  * Use 82 as the default for a purchase ONLY after ruling out both (a) and (b).
  * SALE invoices ("sale_invoice"/"credit_note_sale_reversal"): \
01 = sale at 6%, 02 = sale at 12%, 03 = sale at 21% (domestic sales carrying \
Belgian VAT); 45 = domestic co-contractor reverse charge; 44 = SERVICE to a \
business customer established in another EU member state (no Belgian VAT, the \
customer accounts for it); 46 = intra-EU supply of GOODS (exempt); 47 = export or \
other exempt supply (e.g. a consulting service invoiced to a UK or US company); \
00 = a sale under a special regime (e.g. the margin scheme). Never use 81/82/83 here.
- For documents that are NOT invoices but government tax assessments, levies, or \
fiscal charges (e.g. corporate tax, property tax, municipal taxes, road tax, \
avertissement-extrait de rôle, précompte immobilier, taxe de circulation): \
use vat_grid_code "TAX". These have vat_rate "0.00" and vat_amount "0.00". \
For other non-VAT items that are neither taxes nor standard purchases \
(e.g. court fees, fines, penalties, or qualifying refundable packaging deposits / \
vidanges / consignes / statiegeld excluded from the VAT base under art. 28, 4° CTVA): \
use vat_grid_code "OTHER" with vat_rate "0.00" and vat_amount "0.00".
- Document types: "purchase_invoice" (incoming invoice from supplier), \
"credit_note_purchase_reversal" (credit note from supplier reducing amount owed), \
"sale_invoice" (outgoing invoice where {company_name} is the seller), \
"credit_note_sale_reversal" (credit note issued by {company_name}), \
"tax_govt" (government tax assessments, levies, fiscal charges — e.g. corporate tax, \
property tax, road tax, avertissement-extrait de rôle, précompte immobilier, \
taxe de circulation, municipal taxes).
- Dates: convert any format to ISO YYYY-MM-DD. \
Extract the date from the document content itself (invoice date, factuurdatum, \
date de facture). Only as a last resort, if no date is visible anywhere in the \
document, you may infer it from the filename (which will be provided).
- Amounts: use period as decimal separator, 2 decimal places. \
Amounts should be positive even for credit notes — EXCEPT on a mixed credit note \
that nets a charge against what it credits (e.g. returned refundable packaging \
deposits credited against goods still charged on the same credit note), where the \
credited subtotals stay positive, the charged subtotal carries negative base_amount \
and vat_amount, and the lines sum to the positive net credit amount_incl_vat.
- Non-VAT taxes and levies (recupel, bebat, Auvibel, eco-contribution, \
insurance taxes/premiums, parafiscal charges, etc.) are NOT VAT. \
They must NEVER appear in vat_amount fields (neither top-level nor in vat_lines). \
A levy on which the invoice charges VAT (recupel, bebat and Auvibel usually are: \
the VAT is computed on the price plus the levy) is part of that rate's taxable \
amount: keep it in that rate's base_amount. Only a levy charged outside the VAT \
base goes, when the invoice has at least one real VAT line (6%, 12%, 21%), on a \
separate 0% vat_line whose base_amount equals the sum of those levies \
(vat_amount "0.00", vat_rate "0.00"). If the invoice has no real VAT at all \
(e.g. insurance invoices, exempt supplies), the top-level vat_amount must be "0.00", \
amount_excl_vat must equal amount_incl_vat (= the total due), and there should be \
a single 0% vat_line with base_amount = total due and vat_amount = "0.00".
- Currency: default to EUR unless explicitly stated otherwise.
- For credit notes: document_type should be "credit_note_purchase_reversal" (from supplier) \
or "credit_note_sale_reversal" (issued by {company_name} to a customer). \
Look for words like "creditnota", "note de crédit", "credit note", "avoir".

Use null for any field that cannot be determined from the document. \
The response schema is enforced — populate every field."""

_USER_PROMPT_TEMPLATE = (
    "Extract all structured accounting data from this document. Filename: {filename}"
)


def get_system_prompt(company_name: str | None = None, company_vat: str | None = None) -> str:
    """Return the document parsing system prompt, personalized with the company name and VAT.

    Without a company name, the display name stands in, as the API's does.
    """
    name = display_name() if company_name is None else company_name
    prompt = _SYSTEM_PROMPT_TEMPLATE.replace("{company_name}", name)
    if company_vat:
        prompt = prompt.replace(
            "{company_vat_clause}",
            f" (VAT number: {company_vat})",
        )
        prompt = prompt.replace(
            "{own_vat_instruction}",
            f"The company's own VAT number is {company_vat} — never return it as supplier_vat. ",
        )
    else:
        prompt = prompt.replace("{company_vat_clause}", "")
        prompt = prompt.replace("{own_vat_instruction}", "")
    return prompt


def is_docparse_configured() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _get_client():
    global _client
    if _client is not None:
        return _client

    import anthropic

    _client = anthropic.Anthropic()
    return _client


def validate_upload(data: bytes, filename: str) -> tuple[str, str]:
    """Validate an uploaded file by extension and magic bytes.

    Returns (media_type, extension).
    Raises DocParseError on validation failure.
    """
    if len(data) > MAX_FILE_SIZE:
        msg = f"File too large ({len(data)} bytes). Maximum is {MAX_FILE_SIZE // (1024 * 1024)} MB."
        raise DocParseError(msg)

    ext = ""
    dot_idx = filename.rfind(".")
    if dot_idx >= 0:
        ext = filename[dot_idx:].lower()

    if ext not in _ALLOWED_TYPES:
        msg = f"Unsupported file type '{ext}'. Allowed: {', '.join(sorted(_ALLOWED_TYPES))}."
        raise DocParseError(msg)

    magic, media_type = _ALLOWED_TYPES[ext]
    if data[: len(magic)] != magic:
        msg = f"File content does not match extension '{ext}' (invalid magic bytes)."
        raise DocParseError(msg)

    return media_type, ext


def _should_use_cache(use_cache: bool) -> bool:
    """Decide whether to send cache_control on this call.

    Returns True if the caller explicitly requested caching, or if a previous
    cached call happened within the Anthropic prompt cache TTL (5 min) — meaning
    the cache is still warm and a read hit pays off.
    """
    if use_cache:
        return True
    return (time.monotonic() - _last_cached_call) < _CACHE_TTL


def _resend_delay(exc: BaseException, attempt: int) -> float:
    """Seconds before resending: what a rate-limit or overload answer asks, else 2, 4, …"""
    import anthropic

    if isinstance(exc, anthropic.APIStatusError):
        try:
            asked = float(exc.response.headers.get("retry-after", ""))
        except ValueError:
            pass
        else:
            return min(max(asked, 0.0), _RETRY_AFTER_MAX_S)
    return float(2**attempt)


def parse_document(
    file_bytes: bytes,
    media_type: str,
    filename: str = "document",
    company_name: str | None = None,
    company_vat: str | None = None,
    use_cache: bool = False,
    client=None,
) -> dict:
    """Send a document file to Claude API and return parsed accounting fields.

    Args:
        use_cache: Request prompt caching for the system prompt. When True
            (or when a cached call was made in the past 5 min), the system
            prompt is sent with cache_control for faster subsequent parses.
        client: What sends the call (``client.messages.create``); the module's shared
            Anthropic client when omitted. ``komptine.ingest`` passes one that checks the
            spending cap before each call and counts what each one cost; it raises
            :class:`CallRefusedError`, which is never retried.

    Raises DocParseError on failure.
    """
    global _last_cached_call

    cache = _should_use_cache(use_cache)
    logger.info(
        "parse_document: file=%s type=%s size=%d cache=%s",
        filename,
        media_type,
        len(file_bytes),
        cache,
    )
    if not is_docparse_configured():
        msg = "ANTHROPIC_API_KEY environment variable is not set."
        raise DocParseError(msg)

    params = build_parse_request_params(
        file_bytes,
        media_type,
        filename=filename,
        company_name=company_name,
        company_vat=company_vat,
        cache=cache,
    )

    import anthropic

    timeout = anthropic.Timeout(REQUEST_TIMEOUT_S, connect=CONNECT_TIMEOUT_S)
    max_retries = 2
    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        t0 = time.monotonic()
        try:
            sender = client if client is not None else _get_client()
            response = sender.messages.create(timeout=timeout, **params)
        except CallRefusedError:
            raise
        except Exception as exc:
            elapsed = time.monotonic() - t0
            last_exc = exc
            if attempt < max_retries:
                delay = _resend_delay(exc, attempt)
                logger.warning(
                    "parse_document: attempt %d/%d failed for %s after %.1fs: %s"
                    " — retrying in %.0fs",
                    attempt,
                    max_retries,
                    filename,
                    elapsed,
                    exc,
                    delay,
                )
                time.sleep(delay)
                continue
            logger.error(
                "parse_document: API failed for %s after %.1fs (%d attempts): %s",
                filename,
                elapsed,
                max_retries,
                exc,
            )
            msg = f"Claude API call failed: {exc}"
            raise DocParseError(msg) from exc
        elapsed = time.monotonic() - t0
        break
    else:
        msg = f"Claude API call failed after {max_retries} attempts: {last_exc}"
        raise DocParseError(msg) from last_exc

    if cache:
        _last_cached_call = time.monotonic()

    logger.info(
        "parse_document: file=%s elapsed=%.1fs cached=%s usage=%s attempt=%d/%d stop_reason=%s",
        filename,
        elapsed,
        cache,
        response.usage,
        attempt,
        max_retries,
        response.stop_reason,
    )

    return parse_message_response(response, filename=filename, company_vat=company_vat)


def build_parse_request_params(
    file_bytes: bytes,
    media_type: str,
    *,
    filename: str = "document",
    company_name: str | None = None,
    company_vat: str | None = None,
    cache: bool = False,
) -> dict:
    """Build the Messages API params for one document parse.

    Shared by the synchronous :func:`parse_document` and a Batch-API caller,
    so both transports send byte-identical
    requests — same model, system prompt, document/image encoding and output
    schema. Returns the keyword arguments accepted by both
    ``client.messages.create(...)`` and a batch ``request["params"]``; the
    per-request ``timeout`` (client-only) is added by the synchronous caller.
    """
    b64_data = base64.standard_b64encode(file_bytes).decode("ascii")

    if media_type == "application/pdf":
        content_block = {
            "type": "document",
            "source": {"type": "base64", "media_type": media_type, "data": b64_data},
        }
    else:
        content_block = {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": b64_data},
        }

    system_prompt = get_system_prompt(company_name, company_vat=company_vat)
    if cache:
        system_block: str | list[dict] = [
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},
            }
        ]
    else:
        system_block = system_prompt

    return {
        "model": PARSE_MODEL,
        "max_tokens": MAX_TOKENS,
        "system": system_block,
        "messages": [
            {
                "role": "user",
                "content": [
                    content_block,
                    {"type": "text", "text": _USER_PROMPT_TEMPLATE.format(filename=filename)},
                ],
            },
        ],
        "output_config": {"format": {"type": "json_schema", "schema": _RESPONSE_SCHEMA}},
    }


def parse_message_response(
    response, filename: str = "document", company_vat: str | None = None
) -> dict:
    """Validate and normalise the parsed fields from a Claude ``Message``.

    Works for both a synchronous ``messages.create`` response and a Batch-API
    ``result.message`` — the shape is identical. Raises :class:`DocParseError`
    on an empty/non-text response or invalid JSON.
    """
    # Find the first text block. Thinking-capable models (e.g. claude-sonnet-5)
    # prepend a "thinking" content block, so the text is not necessarily at
    # index 0 — never assume content[0] is the text.
    text_block = next(
        (b for b in (response.content or []) if b.type == "text" and b.text.strip()),
        None,
    )
    if text_block is None:
        msg = (
            f"Claude returned empty/non-text response for {filename} "
            f"(stop_reason={response.stop_reason}, "
            f"content_types={[b.type for b in (response.content or [])]})"
        )
        raise DocParseError(msg)

    raw_text = text_block.text.strip()

    # Strip markdown code fences if present
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
        raw_text = re.sub(r"\s*```$", "", raw_text)

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        # The answer is the document's content: the log says how long it was, never what.
        logger.error(
            "parse_document: invalid JSON for %s (%d characters): %s",
            filename,
            len(raw_text),
            exc,
        )
        msg = f"Failed to parse Claude response as JSON: {exc}"
        raise DocParseError(msg) from exc

    try:
        result = validate_parsed(parsed)
    except DocParseError as exc:
        # A validation failure means the LLM parse itself succeeded — attach the
        # raw dict so callers can keep it rather than re-parse.
        if exc.parsed is None:
            exc.parsed = parsed
        raise

    if company_vat and result.get("supplier_vat"):
        from komptine.utils import VatNumber

        own = VatNumber.parse(company_vat)
        theirs = VatNumber.parse(result["supplier_vat"])
        if own and theirs and own.core == theirs.core:
            logger.warning(
                "parse_document: LLM returned own VAT %s as supplier_vat for %s — clearing",
                company_vat,
                filename,
            )
            result["supplier_vat"] = None

    return result


_REQUIRED_FIELDS = {
    "document_type",
    "supplier_or_customer",
    "document_number",
    "document_date",
    "due_date",
    "amount_excl_vat",
    "vat_amount",
    "amount_incl_vat",
    "currency",
    "description",
    "supplier_country_code",
    "supplier_vat",
    "structured_comm",
    "payment_reference",
    "vat_lines",
}

_NULLABLE_STRING_FIELDS = {
    "supplier_or_customer",
    "document_number",
    "document_date",
    "due_date",
    "amount_excl_vat",
    "vat_amount",
    "amount_incl_vat",
    "description",
    "supplier_country_code",
    "supplier_vat",
    "structured_comm",
    "payment_reference",
}

_AMOUNT_FIELDS = ("amount_excl_vat", "vat_amount", "amount_incl_vat")

_VAT_LINE_AMOUNT_FIELDS = ("vat_rate", "base_amount", "vat_amount")

_VALID_VAT_RATES = {Decimal("0.00"), Decimal("0.06"), Decimal("0.12"), Decimal("0.21")}

# Full set of grid codes the parser may emit — kept in sync with vat.py's
# PURCHASE_GRIDS | SALE_GRIDS | NON_VAT_GRIDS. Sale exempt/reverse-charge grids
# (45/46/47) and WRITEOFF were previously missing, which wrongly rejected valid
# sale invoices (e.g. a 0% export sale → grid 47).
_VALID_GRID_CODES = {
    "81",
    "82",
    "83",
    "86",
    "87",
    "88",  # purchase + reverse-charge
    "00",
    "01",
    "02",
    "03",
    "44",
    "45",
    "46",
    "47",  # sale (45 = co-contractor turnover)
    "TAX",
    "OTHER",
    "WRITEOFF",  # non-VAT
}

_AUTOLIQUIDATION_GRIDS = frozenset({"45", "86", "87", "88"})

_STRING_FIELD_MAX_LENGTHS = {
    "supplier_or_customer": 500,
    "document_number": 200,
    "description": 2000,
    "payment_reference": 500,
}


def validate_parsed(parsed: dict) -> dict:
    """Validate and normalize parsed document fields. Raises DocParseError on malformed data.

    Whoever read the document — this module's API call, or an agent recording what it read
    (``komptine doc record``) — goes through the same checks.
    """
    errors: list[str] = []

    missing = _REQUIRED_FIELDS - parsed.keys()
    if missing:
        raise DocParseError(f"Missing required fields: {sorted(missing)}")

    if parsed["document_type"] not in _VALID_DOC_TYPES:
        errors.append(f"Invalid document_type: {parsed['document_type']!r}")

    for field in _NULLABLE_STRING_FIELDS:
        val = parsed[field]
        if val is not None and not isinstance(val, str):
            errors.append(f"{field}: expected string or null, got {type(val).__name__}")

    for field in _AMOUNT_FIELDS:
        val = parsed[field]
        if val is not None:
            try:
                parsed[field] = str(Decimal(val).quantize(Decimal("0.01")))
            except InvalidOperation:
                errors.append(f"{field}: not a valid decimal: {val!r}")

    for field in ("document_date", "due_date"):
        val = parsed[field]
        if val is not None:
            normalized = _normalize_date(val)
            if normalized is None:
                errors.append(f"{field}: could not parse date: {val!r}")
            else:
                parsed[field] = normalized

    if not isinstance(parsed["currency"], str) or len(parsed["currency"]) != 3:
        errors.append(f"currency: expected 3-letter code, got {parsed['currency']!r}")

    vat_lines = parsed["vat_lines"]
    if not isinstance(vat_lines, list):
        errors.append(f"vat_lines: expected list, got {type(vat_lines).__name__}")
    else:
        for i, line in enumerate(vat_lines):
            if not isinstance(line, dict):
                errors.append(f"vat_lines[{i}]: expected object, got {type(line).__name__}")
                continue
            for amt_field in _VAT_LINE_AMOUNT_FIELDS:
                if amt_field not in line:
                    errors.append(f"vat_lines[{i}]: missing {amt_field}")
                    continue
                try:
                    raw = line[amt_field]
                    value = Decimal(str(raw)) if amt_field == "vat_rate" else Decimal(raw)
                    if amt_field == "vat_rate" and (
                        not value.is_finite() or value not in _VALID_VAT_RATES
                    ):
                        errors.append(
                            f"vat_lines[{i}].vat_rate: {value} is not a valid Belgian VAT rate"
                        )
                    else:
                        line[amt_field] = str(value.quantize(Decimal("0.01")))
                except (InvalidOperation, TypeError):
                    errors.append(
                        f"vat_lines[{i}].{amt_field}: not a valid decimal: {line[amt_field]!r}"
                    )
            grid = line.get("vat_grid_code")
            if grid is None:
                errors.append(f"vat_lines[{i}]: missing vat_grid_code")
            elif grid not in _VALID_GRID_CODES:
                errors.append(f"vat_lines[{i}].vat_grid_code: {grid!r} is not valid")
            elif grid in _AUTOLIQUIDATION_GRIDS and not errors:
                vat_amt = Decimal(line["vat_amount"]) if "vat_amount" in line else Decimal("0")
                if vat_amt != Decimal("0"):
                    base = Decimal(line["base_amount"]) if "base_amount" in line else Decimal("0")
                    line["base_amount"] = str((base + vat_amt).quantize(Decimal("0.01")))
                    line["vat_amount"] = str(Decimal("0.00"))
                if "vat_rate" in line and Decimal(line["vat_rate"]) != Decimal("0"):
                    line["vat_rate"] = str(Decimal("0"))
            if grid is not None:
                from komptine.vat import check_grid_document_type_compatibility

                compat_err = check_grid_document_type_compatibility(parsed["document_type"], grid)
                if compat_err:
                    errors.append(f"vat_lines[{i}]: {compat_err}")

    if errors:
        raise DocParseError(f"Invalid parsed response: {'; '.join(errors)}")

    for field, max_len in _STRING_FIELD_MAX_LENGTHS.items():
        val = parsed[field]
        if isinstance(val, str) and len(val) > max_len:
            parsed[field] = val[:max_len]

    return parsed


def _normalize_date(val: str) -> str | None:
    """The date as ISO ``YYYY-MM-DD``, or None when it is not a date komptine can read.

    An ISO date passes; DD/MM/YYYY, DD.MM.YYYY and DD-MM-YYYY (the Belgian order, never
    MM/DD) are turned round. Anything else — ``2025-3-1``, a month in words, a day that
    does not exist — is None, so ``validate_parsed`` refuses it: komptine compares dates as
    text, and a date stored in another form falls out of every VAT quarter and year.
    """
    if not isinstance(val, str) or not val:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
        iso = val
    else:
        m = re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})", val)
        if m is None:
            return None
        iso = f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    try:
        datetime.date.fromisoformat(iso)
    except ValueError:
        return None
    return iso
