"""Tests for AI document parsing module."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from komptine.docparse import (
    CONNECT_TIMEOUT_S,
    MAX_FILE_SIZE,
    MAX_TOKENS,
    REQUEST_TIMEOUT_S,
    CallRefusedError,
    _normalize_date,
    _resend_delay,
    get_system_prompt,
    may_have_been_billed,
    parse_document,
    validate_parsed,
    validate_upload,
)
from komptine.exceptions import DocParseError
from tests.synthetic import fake_vat

# --- validate_upload ---


class TestValidateUpload:
    def test_pdf_valid(self):
        data = b"%PDF-1.4 fake content"
        media_type, ext = validate_upload(data, "invoice.pdf")
        assert media_type == "application/pdf"
        assert ext == ".pdf"

    def test_jpeg_valid(self):
        data = b"\xff\xd8\xff\xe0 fake jpeg"
        media_type, ext = validate_upload(data, "photo.jpg")
        assert media_type == "image/jpeg"
        assert ext == ".jpg"

    def test_jpeg_alt_ext(self):
        data = b"\xff\xd8\xff\xe0 fake jpeg"
        media_type, ext = validate_upload(data, "photo.jpeg")
        assert media_type == "image/jpeg"
        assert ext == ".jpeg"

    def test_png_valid(self):
        data = b"\x89PNG\r\n\x1a\n fake png"
        media_type, ext = validate_upload(data, "scan.png")
        assert media_type == "image/png"
        assert ext == ".png"

    def test_rejects_unsupported_extension(self):
        with pytest.raises(DocParseError, match="Unsupported file type"):
            validate_upload(b"some data", "file.exe")

    def test_rejects_no_extension(self):
        with pytest.raises(DocParseError, match="Unsupported file type"):
            validate_upload(b"some data", "noext")

    def test_rejects_magic_mismatch(self):
        data = b"not a pdf at all"
        with pytest.raises(DocParseError, match="invalid magic bytes"):
            validate_upload(data, "fake.pdf")

    def test_rejects_too_large(self):
        data = b"x" * (MAX_FILE_SIZE + 1)
        with pytest.raises(DocParseError, match="File too large"):
            validate_upload(data, "big.pdf")

    def test_case_insensitive_extension(self):
        data = b"%PDF-1.4 content"
        media_type, ext = validate_upload(data, "Invoice.PDF")
        assert media_type == "application/pdf"


# --- get_system_prompt ---


class TestGetSystemPrompt:
    def test_includes_company_name(self):
        prompt = get_system_prompt("Alpha NV")
        assert "Alpha NV" in prompt
        assert "Komptine" not in prompt

    def test_default_company_name(self):
        """Without a company name the display name stands in, as the API's does."""
        prompt = get_system_prompt()
        assert "Komptine" in prompt

    def test_purchase_vs_sale_guidance(self):
        prompt = get_system_prompt("Beta SRL")
        assert "sale_invoice" in prompt
        assert "purchase_invoice" in prompt
        assert "SENDER" in prompt or "RECIPIENT" in prompt

    def test_parse_message_response_skips_thinking_block(self):
        # claude-sonnet-5 prepends a thinking block; the text is not at index 0.
        import types as _t

        import komptine.docparse as dp

        payload = _valid_parsed()
        resp = _t.SimpleNamespace(
            stop_reason="end_turn",
            content=[
                _t.SimpleNamespace(type="thinking", thinking="reasoning..."),
                _t.SimpleNamespace(type="text", text=json.dumps(payload)),
            ],
        )
        result = dp.parse_message_response(resp, filename="x.pdf")
        assert result["supplier_or_customer"] == payload["supplier_or_customer"]

    def test_response_schema_grid_enum_matches_validator(self):
        # The API output schema constrains which grid codes the model can emit;
        # it must equal the accepted set, else valid grids get structurally blocked.
        import komptine.docparse as dp

        schema_enum = set(
            dp._RESPONSE_SCHEMA["properties"]["vat_lines"]["items"]["properties"]["vat_grid_code"][
                "enum"
            ]
        )
        assert schema_enum == dp._VALID_GRID_CODES
        assert {"45", "46", "47", "WRITEOFF"} <= schema_enum

    def test_sale_grid_guidance_present(self):
        # The prompt must teach sale-invoice grids (01/02/03 domestic, 46/47
        # intra-EU/export) so the model stops defaulting sales to purchase grid 82.
        prompt = get_system_prompt("Alpha NV")
        assert "47 = export" in prompt
        assert "46 = intra-EU" in prompt
        assert "Never use 81/82/83 here" in prompt


# --- _normalize_date ---


class TestNormalizeDate:
    def test_iso_passthrough(self):
        assert _normalize_date("2024-01-15") == "2024-01-15"

    def test_european_slash(self):
        assert _normalize_date("15/01/2024") == "2024-01-15"

    def test_european_dot(self):
        assert _normalize_date("15.01.2024") == "2024-01-15"

    def test_european_dash(self):
        assert _normalize_date("15-01-2024") == "2024-01-15"

    def test_none(self):
        assert _normalize_date("") is None
        assert _normalize_date(None) is None

    def test_any_other_form_is_not_a_date(self):
        """Stored as it came, it fell out of every VAT quarter (komptine compares dates as text)."""
        assert _normalize_date("January 15, 2024") is None
        assert _normalize_date("2025-3-1") is None
        assert _normalize_date("2025-02-30") is None
        assert _normalize_date("31/02/2025") is None
        assert _normalize_date("2025-01-15\n") is None
        assert _normalize_date(20250115) is None

    def test_validate_parsed_refuses_a_date_it_cannot_read(self):
        with pytest.raises(DocParseError, match="document_date: could not parse date: '2025-3-1'"):
            validate_parsed(_valid_parsed(document_date="2025-3-1"))


# --- validate_parsed ---


def _valid_parsed(**overrides):
    """Build a fully valid parsed document dict, with optional field overrides."""
    base = {
        "document_type": "purchase_invoice",
        "supplier_or_customer": "Telecom Exemple SA",
        "document_number": "INV-2024-001",
        "document_date": "2024-01-15",
        "due_date": None,
        "amount_excl_vat": "100.00",
        "vat_amount": "21.00",
        "amount_incl_vat": "121.00",
        "currency": "EUR",
        "description": "Telecom services",
        "supplier_country_code": "BE",
        "supplier_vat": fake_vat(10),
        "structured_comm": None,
        "payment_reference": None,
        "vat_lines": [
            {
                "vat_rate": "0.21",
                "base_amount": "100.00",
                "vat_amount": "21.00",
                "vat_grid_code": "82",
            }
        ],
    }
    base.update(overrides)
    return base


class TestValidateParsed:
    def test_valid_document_passes(self):
        result = validate_parsed(_valid_parsed())
        assert result["supplier_or_customer"] == "Telecom Exemple SA"
        assert result["amount_incl_vat"] == "121.00"

    def test_normalizes_amounts(self):
        result = validate_parsed(
            _valid_parsed(
                amount_excl_vat="1000",
                vat_amount="210.5",
                amount_incl_vat="1210.50",
            )
        )
        assert result["amount_excl_vat"] == "1000.00"
        assert result["vat_amount"] == "210.50"
        assert result["amount_incl_vat"] == "1210.50"

    def test_invalid_amount_raises(self):
        with pytest.raises(DocParseError, match="amount_excl_vat.*not a valid decimal"):
            validate_parsed(_valid_parsed(amount_excl_vat="not-a-number"))

    def test_normalizes_date(self):
        result = validate_parsed(
            _valid_parsed(
                document_date="15/03/2024",
                due_date="15.04.2024",
            )
        )
        assert result["document_date"] == "2024-03-15"
        assert result["due_date"] == "2024-04-15"

    def test_invalid_doc_type_raises(self):
        with pytest.raises(DocParseError, match="Invalid document_type"):
            validate_parsed(_valid_parsed(document_type="unknown_thing"))

    def test_invalid_currency_raises(self):
        with pytest.raises(DocParseError, match="currency"):
            validate_parsed(_valid_parsed(currency=""))

    def test_truncates_long_strings(self):
        result = validate_parsed(_valid_parsed(supplier_or_customer="X" * 600))
        assert len(result["supplier_or_customer"]) == 500

    def test_normalizes_vat_lines(self):
        result = validate_parsed(
            _valid_parsed(
                vat_lines=[
                    {
                        "vat_rate": "0.21",
                        "base_amount": "100",
                        "vat_amount": "21",
                        "vat_grid_code": "82",
                    },
                ]
            )
        )
        assert result["vat_lines"][0]["base_amount"] == "100.00"
        assert result["vat_lines"][0]["vat_amount"] == "21.00"

    def test_missing_field_raises(self):
        parsed = _valid_parsed()
        del parsed["document_type"]
        with pytest.raises(DocParseError, match="Missing required fields"):
            validate_parsed(parsed)

    def test_reverse_charge_export_sale_grid_47_passes(self):
        # A 0% export sale (e.g. consulting invoiced to a UK customer) uses sale
        # grid 47, which belongs to the valid set.
        result = validate_parsed(
            _valid_parsed(
                document_type="sale_invoice",
                vat_amount="0.00",
                amount_excl_vat="4000.00",
                amount_incl_vat="4000.00",
                vat_lines=[
                    {
                        "vat_rate": "0.00",
                        "base_amount": "4000.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "47",
                    },
                ],
            )
        )
        assert result["vat_lines"][0]["vat_grid_code"] == "47"

    def test_purchase_grid_on_sale_invoice_rejected(self):
        with pytest.raises(DocParseError, match="not compatible with document_type 'sale_invoice'"):
            validate_parsed(
                _valid_parsed(
                    document_type="sale_invoice",
                    vat_lines=[
                        {
                            "vat_rate": "0.21",
                            "base_amount": "100.00",
                            "vat_amount": "21.00",
                            "vat_grid_code": "82",
                        },
                    ],
                )
            )

    @pytest.mark.parametrize("rate", ["0.20", "0.055", "0.125"])
    def test_invalid_vat_rate_raises(self, rate):
        with pytest.raises(DocParseError, match="not a valid Belgian VAT rate"):
            validate_parsed(
                _valid_parsed(
                    vat_lines=[
                        {
                            "vat_rate": rate,
                            "base_amount": "100.00",
                            "vat_amount": "20.00",
                            "vat_grid_code": "82",
                        },
                    ]
                )
            )

    def test_invalid_grid_code_raises(self):
        with pytest.raises(DocParseError, match="vat_grid_code.*not valid"):
            validate_parsed(
                _valid_parsed(
                    vat_lines=[
                        {
                            "vat_rate": "0.21",
                            "base_amount": "100.00",
                            "vat_amount": "21.00",
                            "vat_grid_code": "99",
                        },
                    ]
                )
            )

    def test_missing_vat_line_field_raises(self):
        with pytest.raises(DocParseError, match="missing vat_grid_code"):
            validate_parsed(
                _valid_parsed(
                    vat_lines=[
                        {"vat_rate": "0.21", "base_amount": "100.00", "vat_amount": "21.00"},
                    ]
                )
            )

    def test_empty_vat_lines_allowed(self):
        result = validate_parsed(_valid_parsed(vat_lines=[]))
        assert result["vat_lines"] == []

    def test_grid_88_accepted(self):
        result = validate_parsed(
            _valid_parsed(
                vat_lines=[
                    {
                        "vat_rate": "0.00",
                        "base_amount": "500.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "88",
                    },
                ]
            )
        )
        assert result["vat_lines"][0]["vat_grid_code"] == "88"

    def test_autoliquidation_grid_forces_zero_rate_and_amount(self):
        """Grid 88 with non-zero rate/amount is silently corrected."""
        result = validate_parsed(
            _valid_parsed(
                vat_lines=[
                    {
                        "vat_rate": "0.21",
                        "base_amount": "500.00",
                        "vat_amount": "105.00",
                        "vat_grid_code": "88",
                    },
                ]
            )
        )
        line = result["vat_lines"][0]
        assert line["vat_rate"] == "0"
        assert line["vat_amount"] == "0.00"
        assert line["base_amount"] == "605.00"

    def test_autoliquidation_grid_86_forces_zero(self):
        result = validate_parsed(
            _valid_parsed(
                vat_lines=[
                    {
                        "vat_rate": "0.21",
                        "base_amount": "1000.00",
                        "vat_amount": "210.00",
                        "vat_grid_code": "86",
                    },
                ]
            )
        )
        line = result["vat_lines"][0]
        assert line["vat_rate"] == "0"
        assert line["vat_amount"] == "0.00"
        assert line["base_amount"] == "1210.00"

    def test_autoliquidation_grid_correct_values_unchanged(self):
        """Already correct autoliquidation lines are not modified."""
        result = validate_parsed(
            _valid_parsed(
                vat_lines=[
                    {
                        "vat_rate": "0.00",
                        "base_amount": "800.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "87",
                    },
                ]
            )
        )
        line = result["vat_lines"][0]
        assert line["base_amount"] == "800.00"
        assert line["vat_amount"] == "0.00"


# --- parse_document (mocked API) ---


class TestParseDocument:
    def test_requires_api_key(self):
        with (
            patch.dict("os.environ", {}, clear=True),
            pytest.raises(DocParseError, match="ANTHROPIC_API_KEY"),
        ):
            parse_document(b"%PDF-1.4 data", "application/pdf")

    @patch("komptine.docparse._get_client")
    def test_successful_parse(self, mock_get_client):
        response_json = {
            "document_type": "purchase_invoice",
            "supplier_or_customer": "Telecom Exemple SA",
            "document_number": "INV-2024-001",
            "document_date": "2024-01-15",
            "due_date": None,
            "amount_excl_vat": "100.00",
            "vat_amount": "21.00",
            "amount_incl_vat": "121.00",
            "currency": "EUR",
            "description": "Monthly telecom",
            "supplier_country_code": "BE",
            "supplier_vat": fake_vat(10),
            "structured_comm": None,
            "payment_reference": None,
            "vat_lines": [
                {
                    "vat_rate": "0.21",
                    "base_amount": "100.00",
                    "vat_amount": "21.00",
                    "vat_grid_code": "82",
                }
            ],
        }

        mock_response = MagicMock()
        mock_response.content = [MagicMock(type="text", text=json.dumps(response_json))]
        mock_client = MagicMock()
        mock_client.messages.create.return_value = mock_response
        mock_get_client.return_value = mock_client

        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}):
            result = parse_document(b"%PDF-1.4 data", "application/pdf")

        assert result["supplier_or_customer"] == "Telecom Exemple SA"
        assert result["amount_incl_vat"] == "121.00"
        assert len(result["vat_lines"]) == 1

    @patch("komptine.docparse._get_client")
    def test_strips_markdown_fences(self, mock_get_client):
        response_json = _valid_parsed(supplier_or_customer="Test")
        raw = "```json\n" + json.dumps(response_json) + "\n```"

        mock_response = MagicMock()
        mock_response.content = [MagicMock(type="text", text=raw)]
        mock_client = MagicMock()
        mock_client.messages.create.return_value = mock_response
        mock_get_client.return_value = mock_client

        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}):
            result = parse_document(b"%PDF-1.4 data", "application/pdf")

        assert result["supplier_or_customer"] == "Test"

    @patch("komptine.docparse._get_client")
    def test_handles_invalid_json(self, mock_get_client):
        mock_response = MagicMock()
        mock_response.content = [MagicMock(type="text", text="Not valid JSON at all")]
        mock_client = MagicMock()
        mock_client.messages.create.return_value = mock_response
        mock_get_client.return_value = mock_client

        with (
            patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}),
            pytest.raises(DocParseError, match="Failed to parse"),
        ):
            parse_document(b"%PDF-1.4 data", "application/pdf")

    @patch("komptine.docparse._get_client")
    def test_handles_api_error(self, mock_get_client):
        mock_client = MagicMock()
        mock_client.messages.create.side_effect = RuntimeError("API down")
        mock_get_client.return_value = mock_client

        with (
            patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}),
            # Skip the real 2s inter-attempt backoff sleep; retry logic is unchanged.
            patch("komptine.docparse.time.sleep"),
            pytest.raises(DocParseError, match="Claude API call failed"),
        ):
            parse_document(b"%PDF-1.4 data", "application/pdf")

    @patch("komptine.docparse._get_client")
    def test_image_uses_image_block(self, mock_get_client):
        response_json = _valid_parsed()
        mock_response = MagicMock()
        mock_response.content = [MagicMock(type="text", text=json.dumps(response_json))]
        mock_client = MagicMock()
        mock_client.messages.create.return_value = mock_response
        mock_get_client.return_value = mock_client

        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}):
            parse_document(b"\xff\xd8\xff data", "image/jpeg")

        call_args = mock_client.messages.create.call_args
        content = call_args.kwargs["messages"][0]["content"]
        assert content[0]["type"] == "image"
        assert content[0]["source"]["media_type"] == "image/jpeg"

    def test_a_client_that_refuses_a_call_is_never_retried(self):
        """komptine.ingest's client refuses a call that could cross its cap: no resend, no wait."""
        client = MagicMock()
        client.messages.create.side_effect = CallRefusedError("over the cap")
        with (
            patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}),
            patch("komptine.docparse.time.sleep") as sleep,
            pytest.raises(CallRefusedError),
        ):
            parse_document(b"%PDF-1.4 data", "application/pdf", client=client)
        assert client.messages.create.call_count == 1
        sleep.assert_not_called()

    def test_each_call_may_take_as_long_as_its_answer(self):
        """30 s cut readings the server went on to finish and bill; the retries billed again."""
        client = MagicMock()
        client.messages.create.return_value = MagicMock(
            content=[MagicMock(type="text", text=json.dumps(_valid_parsed()))]
        )
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}):
            parse_document(b"%PDF-1.4 data", "application/pdf", client=client)
        timeout = client.messages.create.call_args.kwargs["timeout"]
        assert (timeout.read, timeout.connect) == (REQUEST_TIMEOUT_S, CONNECT_TIMEOUT_S)
        assert client.messages.create.call_args.kwargs["max_tokens"] == MAX_TOKENS


# --- which failed calls the API may have billed ---


def _http_request():
    import httpx

    return httpx.Request("POST", "https://api.anthropic.test/v1/messages")


def test_an_error_answer_or_a_call_that_never_connected_is_not_billed():
    import anthropic
    import httpx

    overloaded = anthropic.InternalServerError(
        "Overloaded", response=httpx.Response(529, request=_http_request()), body=None
    )
    assert may_have_been_billed(overloaded) is False
    refused = anthropic.APIConnectionError(request=_http_request())
    refused.__cause__ = httpx.ConnectError("connection refused")
    assert may_have_been_billed(refused) is False


def test_a_call_lost_after_it_was_sent_may_have_been_billed():
    import anthropic
    import httpx

    assert may_have_been_billed(anthropic.APITimeoutError(request=_http_request())) is True
    dropped = anthropic.APIConnectionError(request=_http_request())
    dropped.__cause__ = httpx.RemoteProtocolError("Server disconnected")
    assert may_have_been_billed(dropped) is True
    assert may_have_been_billed(RuntimeError("anything else")) is True


def _client_error(package: str, name: str) -> Exception:
    """An exception of the class ``name`` as the HTTP client ``package`` defines it — a
    stand-in, so each SDK generation is tested whichever one is installed."""
    return type(name, (Exception,), {"__module__": f"{package}._exceptions"})("x")


@pytest.mark.parametrize("package", ["httpx", "httpx2"])
def test_a_call_that_never_connected_is_known_under_either_sdk(package):
    """anthropic 2.x — the SDK uv.lock pins — raises from httpx2's classes. A call that never
    connected was not billed: it is not counted at its bound and its file is not blocked."""
    import anthropic

    def connection_error(cause: Exception) -> Exception:
        exc = anthropic.APIConnectionError(request=_http_request())
        exc.__cause__ = cause
        return exc

    for name in ("ConnectError", "ConnectTimeout", "PoolTimeout"):
        assert may_have_been_billed(connection_error(_client_error(package, name))) is False
    for name in ("ReadTimeout", "WriteTimeout", "ReadError", "RemoteProtocolError"):
        assert may_have_been_billed(connection_error(_client_error(package, name))) is True
    refused = type(_client_error(package, "ConnectError"))
    derived = type("ProxyRefused", (refused,), {"__module__": "elsewhere"})
    assert may_have_been_billed(connection_error(derived("x"))) is False
    # The same name from another package, or the client's error the SDK did not wrap,
    # is not known: it may have been billed.
    assert may_have_been_billed(connection_error(_client_error("other", "ConnectError"))) is True
    assert may_have_been_billed(_client_error(package, "ConnectError")) is True


@pytest.mark.parametrize("package", ["httpx", "httpx2"])
def test_the_installed_clients_own_classes_are_known(package):
    """With the package's real classes, where it is installed (httpx2: under uv.lock)."""
    import anthropic

    client = pytest.importorskip(package)
    timed_out = anthropic.APITimeoutError(request=_http_request())
    timed_out.__cause__ = client.ConnectTimeout("connect")
    assert may_have_been_billed(timed_out) is False
    timed_out.__cause__ = client.ReadTimeout("read")
    assert may_have_been_billed(timed_out) is True
    refused = anthropic.APIConnectionError(request=_http_request())
    refused.__cause__ = client.ConnectError("refused")
    assert may_have_been_billed(refused) is False


def test_a_resend_waits_as_long_as_the_api_asks():
    import anthropic
    import httpx

    def limited(after: str):
        response = httpx.Response(429, request=_http_request(), headers={"retry-after": after})
        return anthropic.RateLimitError("rate limited", response=response, body=None)

    assert _resend_delay(limited("12"), 1) == 12.0
    assert _resend_delay(limited("900"), 1) == 60.0
    assert _resend_delay(limited("soon"), 1) == 2.0
    assert _resend_delay(RuntimeError("down"), 1) == 2.0


def test_an_answer_that_cannot_be_read_stays_out_of_the_log(caplog):
    """The model's answer is the document's content: the log says how long it was, not what."""
    from types import SimpleNamespace

    from komptine.docparse import parse_message_response

    answer = "Facture de Jean Exemple, rue de l'Exemple 1 {not json"
    response = SimpleNamespace(
        content=[SimpleNamespace(type="text", text=answer)], stop_reason="end_turn"
    )
    with (
        caplog.at_level("ERROR", logger="komptine.docparse"),
        pytest.raises(DocParseError, match="JSON"),
    ):
        parse_message_response(response, filename="scan.pdf")

    assert "scan.pdf" in caplog.text
    assert f"{len(answer)} characters" in caplog.text
    assert "Jean Exemple" not in caplog.text
