"""Read the selected company's reviewed VAT claim and its cited PDF copies."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field, field_validator

from komptine.company import belgian_identity, load_company
from komptine.db import Connection
from komptine.exceptions import ValidationError

PdfName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,119}\.pdf$")]
Amount = Annotated[Decimal, Field(max_digits=18, decimal_places=2, allow_inf_nan=False)]


class Scenario(BaseModel):
    label: str
    deduction: Amount | None
    principal: Amount | None
    adjusted_principal: Amount | None

    @field_validator("deduction", "principal", "adjusted_principal", mode="before")
    @classmethod
    def exact_euros(cls, value):
        if value is not None and not isinstance(value, str):
            raise ValueError("write euro amounts as decimal strings")
        return value


class Question(BaseModel):
    question: str
    owner: str
    action: str


class Evidence(BaseModel):
    period: str
    source: str
    finding: str
    file: PdfName | None = None


class Step(BaseModel):
    when: str
    owner: str
    action: str
    file: PdfName | None = None


class Review(BaseModel):
    enterprise_number: str
    year: int
    reviewed_on: date
    objective: str
    scenarios: list[Scenario]
    adjustment: str
    cash_note: str
    questions: list[Question]
    evidence: list[Evidence]
    steps: list[Step]


@dataclass
class Dossier:
    review: Review
    pdfs: dict[str, Path]


class DossierUnavailableError(Exception):
    """An installed review could not be verified against the current books."""


def load_dossier(conn: Connection, year: int) -> Dossier | None:
    """Only the directory set for this instance can supply evidence, even if its books change."""
    configured = os.environ.get("KOMPTINE_VAT_CLAIM_DIR", "").strip()
    if not configured:
        return None
    root = Path(configured)
    folder = root / str(year)
    manifest = folder / "dossier.json"
    try:
        if (
            not root.is_absolute()
            or not root.is_dir()
            or folder.is_symlink()
            or manifest.is_symlink()
        ):
            raise DossierUnavailableError
        try:
            content = manifest.read_bytes()
        except FileNotFoundError:
            return None
        settings = load_company(conn)
        _, number = belgian_identity(settings["vat_number"], settings["enterprise_number"])
        review = Review.model_validate_json(content)
        if review.enterprise_number != number or review.year != year:
            raise DossierUnavailableError

        pdfs = {}
        for item in [*review.evidence, *review.steps]:
            if item.file:
                path = folder / item.file
                if not path.is_symlink() and path.is_file():
                    pdfs[item.file] = path
        return Dossier(review, pdfs)
    except (ValidationError, ValueError, OSError) as exc:
        raise DossierUnavailableError from exc
