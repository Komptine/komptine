"""The case review and its supporting copies belong to one company and one year."""

import json

import pytest
from fastapi.testclient import TestClient

from komptine.api import create_app
from komptine.auth import hash_password, save_users
from komptine.company import set_company
from komptine.db import get_connection
from tests.dbtemplate import apply_schema
from tests.synthetic import valid_vat

PAGE = "/dashboard/vat/reclamation"
REVIEW = f"{PAGE}?year=2023"
PDF = f"{PAGE}/2023/pieces/receipt.pdf"
ADMIN = ("admin", "test")


@pytest.fixture
def review(tmp_path, monkeypatch):
    (tmp_path / "books.db").touch()
    monkeypatch.setenv("KOMPTINE_DB_PATH", str(tmp_path / "books.db"))
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
    monkeypatch.setenv("KOMPTINE_AUTH", "1")
    save_users(
        {
            role: {"password": hash_password("test"), "role": role}
            for role in ("fiscaliste", "lecteur", "user")
        }
        | {"admin": {"password": hash_password("test"), "role": "superuser"}}
    )
    conn = get_connection()
    apply_schema(conn)
    number = valid_vat(1)[2:]
    set_company(conn, {"name": "Alpha NV", "enterprise_number": number}, username="admin")
    conn.commit()
    conn.close()
    root = tmp_path / "private"
    monkeypatch.setenv("KOMPTINE_VAT_CLAIM_DIR", str(root))
    folder = root / "2023"
    folder.mkdir(parents=True)
    manifest = {
        "enterprise_number": number,
        "year": 2023,
        "reviewed_on": "2026-07-01",
        "objective": "Revoir la taxe sur les achats de matériel.",
        "scenarios": [
            {
                "label": "Usage à confirmer",
                "deduction": "84.15",
                "principal": "-35.60",
                "adjusted_principal": None,
            }
        ],
        "adjustment": "Effet après correction des ventes.",
        "cash_note": "Imputation à confirmer.",
        "questions": [
            {
                "question": "Quelle quote-part professionnelle ?",
                "owner": "Conseil",
                "action": "Obtenir le relevé des usages.",
            }
        ],
        "steps": [
            {
                "when": "Avant signature",
                "owner": "Mandataire",
                "action": "Vérifier le canal et conserver l’accusé.",
            }
        ],
        "evidence": [
            {
                "period": "2023 T1",
                "source": "Extrait MyMinFin",
                "finding": "Grille 59 illisible <OCR>.",
                "file": "receipt.pdf",
            }
        ],
    }
    (folder / "dossier.json").write_text(json.dumps(manifest), encoding="utf-8")
    (folder / "receipt.pdf").write_bytes(b"%PDF-1.7\nsynthetic proof")
    with TestClient(create_app(), base_url="http://localhost") as client:
        yield client, manifest, folder


def test_review_reaches_the_page_and_only_listed_pdfs_download(review):
    client, _, folder = review
    response = client.get(REVIEW, auth=ADMIN)
    assert response.status_code == 200
    for text in (
        "84,15",
        "35,60",
        "to the company&#39;s detriment",
        "To be established",
        "Usage à confirmer",
        "relevé des usages",
        "Extrait MyMinFin",
        "illisible &lt;OCR&gt;",
        PDF,
    ):
        assert text in response.text
    # A fall in principal is not an amount payable: a credit of 100 that drops to 80.
    assert "à payer" not in response.text
    pdf = client.get(PDF, auth=ADMIN)
    assert pdf.status_code == 200
    assert pdf.content == (folder / "receipt.pdf").read_bytes()
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["cache-control"] == "no-store"
    # Served like every stored file (utils.stored_file_headers): a PDF opens inline.
    assert pdf.headers["content-disposition"].startswith('inline; filename="receipt.pdf"')
    (folder / "unlisted.pdf").write_bytes(b"private")
    assert client.get(PDF.replace("receipt", "unlisted"), auth=ADMIN).status_code == 404
    assert client.get(PDF.replace("2023", "2024"), auth=ADMIN).status_code == 404
    assert "Usage à confirmer" not in client.get(f"{PAGE}?year=2024", auth=ADMIN).text


@pytest.mark.parametrize(
    "key,value",
    [
        ("enterprise_number", valid_vat(2)[2:]),
        ("year", 2022),
        ("scenarios", [{}]),
    ],
)
def test_unusable_dossier_preserves_ledger_and_withholds_attachments(review, key, value):
    client, manifest, folder = review
    manifest[key] = value
    (folder / "dossier.json").write_text(json.dumps(manifest), encoding="utf-8")
    response = client.get(REVIEW, auth=ADMIN)
    assert response.status_code == 200
    assert "File unavailable" in response.text
    assert "Usage à confirmer" not in response.text
    assert "Time-bar status by document" in response.text
    assert client.get(PDF, auth=ADMIN).status_code == 404


def test_unavailable_attachment_preserves_its_source_finding(review):
    client, _, folder = review
    (folder / "receipt.pdf").unlink()
    page = client.get(REVIEW, auth=ADMIN).text
    assert "Grille 59 illisible" in page and "Copy unavailable" in page
    assert PDF not in page
    assert client.get(PDF, auth=ADMIN).status_code == 404


def test_a_review_cannot_link_a_file_outside_its_year(review):
    client, manifest, folder = review
    manifest["evidence"][0]["file"] = "../receipt.pdf"
    (folder / "dossier.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert "File unavailable" in client.get(REVIEW, auth=ADMIN).text
    assert client.get(PDF, auth=ADMIN).status_code == 404


@pytest.mark.parametrize("role", ["fiscaliste", "lecteur", "user"])
def test_private_review_and_copies_follow_existing_vat_dashboard_access(review, role):
    client, _, _ = review
    for path in (REVIEW, PDF):
        response = client.get(path, auth=(role, "test"))
        assert response.status_code == 403
        assert "Usage à confirmer" not in response.text
