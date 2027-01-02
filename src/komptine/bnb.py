"""BNB XBRL export for annual accounts (jaarrekening / comptes annuels).

Generates an XBRL 2.1 instance document conforming to the BNB CBSO taxonomy
v26.0.  Supports both kap (SA/NV avec capital) and app (SRL/BV sans capital)
legal forms, in micro and abridged schemas: MIC-kap (m07), MIC-app (m87),
VKT-kap (m01), VKT-app (m81).

The XBRL uses a dimensional model (met: metrics + dim: dimensions),
not named pfs: elements.

See DESIGN.md "BNB XBRL filing" for rationale.
"""

from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from dataclasses import field as _dataclass_field
from decimal import Decimal
from html import escape as _html_escape
from pathlib import Path

from komptine.branding import display_name
from komptine.company import require_corporate
from komptine.db import Connection, sql_money_sum
from komptine.exceptions import ValidationError
from komptine.exercise import exercise_end, exercise_start, load_closing
from komptine.i18n import M_, join_messages

ZERO = Decimal("0")

# ---------------------------------------------------------------------------
# Rubric → PCMN prefix mapping
# ---------------------------------------------------------------------------
# Each BNB rubric code aggregates one or more PCMN account prefixes.
# "sum" entries are computed from other rubrics, not directly from accounts.

# Section 3.1 — BS Assets
_BS_ASSETS_PCMN: dict[str, list[str] | str] = {
    "20": ["20"],
    "21/28": "sum",
    "21": ["21"],
    "22/27": "sum",
    "22": ["22"],
    "23": ["23"],
    "24": ["24"],
    "25": ["25"],
    "26": ["26"],
    "27": ["27"],
    "28": ["28"],
    "29/58": "sum",
    "29": ["29"],
    "290": ["290"],
    "291": ["291"],
    "3": "sum",
    "30/36": ["30", "31", "32", "33", "34", "35", "36"],
    "37": ["37"],
    "40/41": "sum",
    "40": ["40"],
    # 45x VAT/tax accounts typed as *asset* (a VAT current-account with a debit
    # balance, e.g. a 451x VAT current account with the administration) are
    # receivables → "Autres créances".  balance_sheet() only routes 45x to the
    # assets list when account_type='asset', so this prefix can't catch a payable.
    "41": ["41", "45"],
    "50/53": ["50", "51", "52", "53"],
    "54/58": ["54", "55", "56", "57", "58"],
    "490/1": ["490", "491"],
    "20/58": "sum",
}

_BS_ASSETS_SUMS: dict[str, list[str]] = {
    "22/27": ["22", "23", "24", "25", "26", "27"],
    "21/28": ["21", "22/27", "28"],
    "3": ["30/36", "37"],
    "40/41": ["40", "41"],
    "29/58": ["29", "3", "40/41", "50/53", "54/58", "490/1"],
    "20/58": ["20", "21/28", "29/58"],
}

_KAP_ONLY_PASSIVA_RUBRICS = {"10", "100", "101", "11", "1100/10", "1109/19", "130"}

# Section 3.2 — BS Passiva (NV/SA with capital, -kap variant)
_BS_PASSIVA_PCMN: dict[str, list[str] | str] = {
    "10/15": "sum",
    "10/11": "sum",
    "10": ["10"],
    "100": ["100"],
    "101": ["101"],
    "11": ["11"],
    # The PCMN splits 11 by availability — 110 disponible (1100 primes
    # d'émission, 1109 autres), 111 indisponible (1110, 1119) — and the BNB
    # sub-rubrics by nature across both: 1100/10 = 1100 + 1110, 1109/19 =
    # 1109 + 1119.  Read as ranges, 1109 and 1110 landed in both.
    "1100/10": ["1100", "1110"],
    "1109/19": ["1109", "1119"],
    "12": ["12"],
    "13": "sum",
    "130/1": "sum",
    "130": ["130"],
    "1311": ["1311"],
    "1312": ["1312"],
    "1313": ["1313"],
    "1319": ["1319"],
    "132": ["132"],
    "133": ["133"],
    "14": ["14"],
    "15": ["15"],
    "19": ["19"],
    "16": "sum",
    "160/5": "sum",
    "160": ["160"],
    "161": ["161"],
    "162": ["162"],
    "163": ["163"],
    "164/5": ["164", "165"],
    "168": ["168"],
    "17/49": "sum",
    "17": "sum",
    "170/4": "sum",
    "172/3": ["172", "173"],
    "174/0": ["174", "170"],
    "175": ["175"],
    "176": ["176"],
    "178/9": ["178", "179"],
    "42/48": "sum",
    "42": ["42"],
    "43": "sum",
    "430/8": ["430", "431", "432", "433", "434", "435", "436", "437", "438"],
    "439": ["439"],
    "44": "sum",
    "440/4": ["440", "441", "442", "443", "444"],
    "441": ["441"],
    "46": ["46"],
    "45": "sum",
    "450/3": ["450", "451", "452", "453"],
    "454/9": ["454", "455", "456", "457", "458", "459"],
    "47/48": ["47", "48"],
    "492/3": ["492", "493"],
    "10/49": "sum",
}

# Rubric 19 « Avance aux associés sur la répartition de l'actif net (-) » is a positive
# amount (met:am1) that every NBB model subtracts inside equity: 10/15 = 10/11 + 12 + 13
# + 14 + 15 − 19 (va_03.02.0_0006) and 10/49 = 10/15 + 16 + 17/49 (va_03.02.0_0017). Its
# account is in debit, so the rubric reads the balance with its sign turned, and a sum
# lists it as "-19": subtracted. Read signed, beside 10/15, a debit would make it negative,
# the XBRL would drop it (a negative am1 is never emitted) and 10/15 would keep the advance in.
_DEDUCTED_RUBRICS = frozenset({"19"})

_BS_PASSIVA_SUMS: dict[str, list[str]] = {
    "10/11": ["10", "11"],
    "130/1": ["130", "1311", "1312", "1313", "1319"],
    "13": ["130/1", "132", "133"],
    "10/15": ["10/11", "12", "13", "14", "15", "-19"],
    "160/5": ["160", "161", "162", "163", "164/5"],
    "16": ["160/5", "168"],
    "170/4": ["172/3", "174/0"],
    "17": ["170/4", "175", "176", "178/9"],
    "43": ["430/8", "439"],
    "44": ["440/4"],
    "45": ["450/3", "454/9"],
    "42/48": ["42", "43", "44", "46", "45", "47/48"],
    "17/49": ["17", "42/48", "492/3"],
    "10/49": ["10/15", "16", "17/49"],
}

# App (SRL/BV sans capital) passiva: no individual 10, 100, 101, 11, 1100/10,
# 1109/19 rubrics.  The PCMN books the apport of a company without capital
# under 11 (CNC 2019/14): 110 Apport disponible (1100, 1109) is rubric 110,
# 111 Apport indisponible (1110, 1119) is rubric 111.  Every other 11x balance
# (the header 11, a pre-CSA «11 Primes d'émission», 112–119) stays in 111, as
# it did before class 11 followed the PCMN — read nowhere, it would drop out of
# 10/11 and the deposit would not balance.  An apport still on a capital
# account 10x is read as 110, as komptine's export always read it, and gates an
# unfiled year's export until it is rebooked (`legacy_capital_apport`).
_BS_PASSIVA_PCMN_APP: dict[str, list[str] | str] = {
    k: v for k, v in _BS_PASSIVA_PCMN.items() if k not in _KAP_ONLY_PASSIVA_RUBRICS
}
_BS_PASSIVA_PCMN_APP["10/11"] = "sum"
_BS_PASSIVA_PCMN_APP["110"] = ["110", "10"]
_BS_PASSIVA_PCMN_APP["111"] = ["11", "!110"]

_BS_PASSIVA_SUMS_APP: dict[str, list[str]] = {}
_BS_PASSIVA_SUMS_APP["10/11"] = ["110", "111"]
for k, v in _BS_PASSIVA_SUMS.items():
    if k == "10/11":
        continue
    _BS_PASSIVA_SUMS_APP[k] = v
_BS_PASSIVA_SUMS_APP["130/1"] = ["1311", "1312", "1313", "1319"]

# Sections 4 and 5 — the P&L rubrics are computed by _aggregate_pnl_rows from
# the income statement's rows, the appropriation by _compute_approp_rubrics
# from the trial balance's 69x/79x balances. Those two functions are the
# mapping; no prefix table stands beside them.

# Section 6.3 — Debts maturity
# Summary rubrics
_DEBTS_MATURITY_SUMMARY = ["(42)", "8912", "8913"]
# Detail rubrics within each maturity bucket
_DEBTS_MATURITY_DETAIL = [
    "8802",
    "8862",
    "8892",
    "8902",  # 1-5yr breakdown
    "8803",
    "8863",
    "8893",
    "8903",  # >5yr breakdown
]
_DEBTS_MATURITY_CODES = _DEBTS_MATURITY_SUMMARY + _DEBTS_MATURITY_DETAIL

# Section 6.3 (continued) — Guaranteed debts
_DEBTS_GUARANTEED_CODES = [
    # Belgian public authorities
    "9061",
    "8921",
    "891",
    "901",
    "8981",
    "8991",
    "9001",
    "9011",
    "9021",
    "9051",
    # Real securities on assets
    "9062",
    "8922",
    "892",
    "902",
    "8982",
    "8992",
    "9002",
    "9012",
    "9022",
    "9032",
    "9042",
    "9052",
]

# Section 6.4 — Results detail
# The non-recurring A/B breakdowns ((66A)/(66B)/(76A)/(76B)) are folded in the
# abridged/micro models — the 66=66A+66B / 76=76A+76B checks bind the P&L lines,
# not annex rubrics — so only the totals 66/76 are disclosed here.
_RESULTS_CODES = ["9087", "76", "66", "6502"]

# Section 6.2 — Capital state (own shares)
# 8721/8731 are capital-amount rubrics — only applicable to kap (SA/NV avec capital).
# For app (SRL/BV sans capital), only the share-count rubrics 8722/8732 apply.
_CAPITAL_CODES = ["8721", "8722", "8731", "8732"]
_CAPITAL_CODES_APP = ["8722", "8732"]

# Section 6.5 — Off-balance sheet rights & commitments
_OBS_PERSONAL = ["9149", "9150"]
_OBS_REAL_OWN = [
    "91611",
    "91621",
    "91631",
    "91711",
    "91721",
    "91811",
    "91821",
    "91911",
    "91921",
    "92011",
    "92021",
]
_OBS_REAL_THIRD = [
    "91612",
    "91622",
    "91632",
    "91712",
    "91722",
    "91812",
    "91822",
    "91912",
    "91922",
    "92012",
    "92022",
]
_OBS_PENSION = ["9220"]
_OBS_CODES = _OBS_PERSONAL + _OBS_REAL_OWN + _OBS_REAL_THIRD + _OBS_PENSION
_OBS_TEXT_KEYS = ["pension_text", "obs_nature", "obs_rights"]

# Section 6.6 — Related enterprises
_RELATED_ENTERPRISES_CODES = ["9294", "9295", "9500", "9501", "9502"]

# Section 9 (M-cap 8) — CSA info: overdue debts, guaranteed debts, subsidies
_CSA_CODES = ["9072", "9076", "9061", "9078"]

# ---------------------------------------------------------------------------
# Rubric → XBRL dimension mapping (extracted from BNB taxonomy v26.0)
# ---------------------------------------------------------------------------
# Each rubric maps to a dict of {dim_namespace: member_value}.
# The prd (period) and part (document part) dimensions are added at context
# generation time — they are not stored here unless the rubric overrides them.

_BS_ASSETS_DIMS: dict[str, dict[str, str]] = {
    "20": {"bas": "bas:m1", "spu": "spu:m1"},
    "21/28": {"bas": "bas:m2"},
    "21": {"bas": "bas:m2", "ntr": "ntr:m1"},
    "22/27": {"bas": "bas:m2", "ntr": "ntr:m2"},
    "22": {"bas": "bas:m3", "ntr": "ntr:m2"},
    "23": {"bas": "bas:m4", "ntr": "ntr:m2"},
    "24": {"bas": "bas:m5", "ntr": "ntr:m2"},
    "25": {"bas": "bas:m6", "ntr": "ntr:m2"},
    "26": {"bas": "bas:m2", "ntr": "ntr:m2", "typ": "typ:m1"},
    "27": {"bas": "bas:m7", "ntr": "ntr:m2"},
    "28": {"bas": "bas:m2", "ntr": "ntr:m3"},
    "29/58": {"bas": "bas:m12"},
    "29": {"bas": "bas:m9", "rst": "rst:m1"},
    "290": {"bas": "bas:m9", "rst": "rst:m1", "typ": "typ:m3"},
    "291": {"bas": "bas:m9", "rst": "rst:m1", "typ": "typ:m1"},
    "3": {"bas": "bas:m13", "sts": "sts:m2"},
    "30/36": {"bas": "bas:m14", "sts": "sts:m2"},
    "37": {"bas": "bas:m21", "sts": "sts:m2"},
    "40/41": {"bas": "bas:m9", "rst": "rst:m2"},
    "40": {"bas": "bas:m9", "rst": "rst:m2", "typ": "typ:m3"},
    "41": {"bas": "bas:m9", "rst": "rst:m2", "typ": "typ:m1"},
    "50/53": {"bas": "bas:m22"},
    "54/58": {"bas": "bas:m23"},
    "490/1": {"bas": "bas:m24"},
    "20/58": {"bas": "bas:m25"},
}

_BS_PASSIVA_DIMS: dict[str, dict[str, str]] = {
    "10/15": {"bas": "bas:m37", "ntr": "ntr:m4"},
    "10/11": {"bas": "bas:m38", "ntr": "ntr:m4"},
    "10": {"bas": "bas:m39", "ntr": "ntr:m4"},
    "100": {"bas": "bas:m39", "ntr": "ntr:m4", "sts": "sts:m3"},
    "101": {"bas": "bas:m39", "ntr": "ntr:m4", "sts": "sts:m4"},
    "11": {"bas": "bas:m40", "ntr": "ntr:m4"},
    "1100/10": {"bas": "bas:m41", "ntr": "ntr:m4"},
    "1109/19": {"bas": "bas:m40", "ntr": "ntr:m4", "typ": "typ:m2"},
    "12": {"bas": "bas:m42", "ntr": "ntr:m4"},
    "13": {"bas": "bas:m43", "ntr": "ntr:m4"},
    "130/1": {"bas": "bas:m43", "ntr": "ntr:m4", "sts": "sts:m5"},
    "130": {"bas": "bas:m43", "ntr": "ntr:m4", "rsn": "rsn:m1", "sts": "sts:m5"},
    "1311": {"bas": "bas:m43", "ntr": "ntr:m4", "rsn": "rsn:m2", "sts": "sts:m5"},
    "1312": {"bas": "bas:m43", "ntr": "ntr:m4", "rsn": "rsn:m3", "sts": "sts:m5"},
    "1313": {"bas": "bas:m43", "ntr": "ntr:m4", "rsn": "rsn:m4", "sts": "sts:m5"},
    "1319": {"bas": "bas:m43", "ntr": "ntr:m4", "spec": "spec:m1", "sts": "sts:m5"},
    "132": {"bas": "bas:m43", "ntr": "ntr:m4", "sts": "sts:m6"},
    "133": {"bas": "bas:m43", "ntr": "ntr:m4", "sts": "sts:m7"},
    "14": {"bas": "bas:m44", "ntr": "ntr:m4", "sts": "sts:m8"},
    "15": {"bas": "bas:m45", "ntr": "ntr:m4"},
    "19": {"bas": "bas:m46", "ntr": "ntr:m4"},
    "16": {"bas": "bas:m47"},
    "160/5": {"bas": "bas:m48", "typ": "typ:m4"},
    "160": {"bas": "bas:m48", "spu": "spu:m3", "typ": "typ:m4"},
    "161": {"bas": "bas:m48", "spu": "spu:m4", "typ": "typ:m4"},
    "162": {"bas": "bas:m48", "spu": "spu:m5", "typ": "typ:m4"},
    "163": {"bas": "bas:m48", "spu": "spu:m6", "typ": "typ:m4"},
    "164/5": {"bas": "bas:m48", "spu": "spu:m7", "typ": "typ:m4"},
    "168": {"bas": "bas:m49", "sts": "sts:m9"},
    "17/49": {"bas": "bas:m50"},
    "17": {"bas": "bas:m50", "rst": "rst:m1"},
    "170/4": {"bas": "bas:m50", "ntr": "ntr:m3", "rst": "rst:m1"},
    "172/3": {"bas": "bas:m50", "ntr": "ntr:m3", "rst": "rst:m1", "spec": "spec:m94"},
    "174/0": {"bas": "bas:m51", "ntr": "ntr:m3", "rst": "rst:m1", "typ": "typ:m1"},
    "175": {"bas": "bas:m50", "rst": "rst:m1", "typ": "typ:m3"},
    "176": {"bas": "bas:m20", "rst": "rst:m1", "spec": "spec:m5"},
    "178/9": {"bas": "bas:m50", "rst": "rst:m1", "typ": "typ:m1"},
    "42/48": {"bas": "bas:m50", "rst": "rst:m2"},
    "42": {"bas": "bas:m50", "rst": "rst:m3"},
    "43": {"bas": "bas:m50", "ntr": "ntr:m3", "rst": "rst:m2"},
    "430/8": {"bas": "bas:m50", "ntr": "ntr:m3", "rst": "rst:m2", "spec": "spec:m2"},
    "439": {"bas": "bas:m51", "ntr": "ntr:m3", "rst": "rst:m2", "typ": "typ:m1"},
    "44": {"bas": "bas:m50", "rst": "rst:m2", "typ": "typ:m3"},
    "440/4": {"bas": "bas:m50", "rst": "rst:m2", "spec": "spec:m3", "typ": "typ:m3"},
    "441": {"bas": "bas:m50", "rst": "rst:m2", "spec": "spec:m4", "typ": "typ:m3"},
    "46": {"bas": "bas:m20", "rst": "rst:m2", "spec": "spec:m5"},
    "45": {"bas": "bas:m50", "rst": "rst:m2", "spec": "spec:m6"},
    "450/3": {"bas": "bas:m50", "rst": "rst:m2", "spec": "spec:m7"},
    "454/9": {"bas": "bas:m50", "rst": "rst:m2", "spec": "spec:m8"},
    "47/48": {"bas": "bas:m50", "rst": "rst:m2", "typ": "typ:m1"},
    "492/3": {"bas": "bas:m24"},
    "10/49": {"bas": "bas:m25"},
}

_BS_PASSIVA_DIMS_APP: dict[str, dict[str, str]] = {
    k: v for k, v in _BS_PASSIVA_DIMS.items() if k not in _KAP_ONLY_PASSIVA_RUBRICS
}
# 110 Apport disponible / 111 indisponible: sts:m7 "Disponible" / sts:m5
# "Indisponible" per the taxonomy template instance (Examples/87_FR) — the
# former sts:m3 "Souscrit" is a kap capital notion absent from the app
# hypercube, so Arelle flagged the 110 fact dimensionally invalid and the
# blocking legal assertion va_03.02.0_0003 (10/11 = 110 + 111) failed.
_BS_PASSIVA_DIMS_APP["110"] = {"bas": "bas:m38", "ntr": "ntr:m4", "sts": "sts:m7"}
_BS_PASSIVA_DIMS_APP["111"] = {"bas": "bas:m38", "ntr": "ntr:m4", "sts": "sts:m5"}

_PNL_DIMS: dict[str, dict[str, str]] = {
    "9900": {"bas": "bas:m118", "ntr": "ntr:m17"},
    "70": {"bas": "bas:m53", "ntr": "ntr:m17"},
    "60/61": {"bas": "bas:m119", "ntr": "ntr:m17"},
    "62": {"bas": "bas:m1", "ntr": "ntr:m7"},
    "630": {"bas": "bas:m1", "bkd": "bkd:m1", "ntr": "ntr:m6", "spec": "spec:m9"},
    "631/4": {
        "bas": "bas:m1",
        "bkd": "bkd:m2",
        "mdp": "mdp:m2",
        "ntr": "ntr:m6",
        "spec": "spec:m10",
    },
    "635/8": {"bas": "bas:m48", "typ": "typ:m4"},
    "640/8": {"bas": "bas:m1", "ntr": "ntr:m6", "typ": "typ:m2"},
    "649": {"bas": "bas:m1", "mdp": "mdp:m3", "ntr": "ntr:m6", "spec": "spec:m11"},
    "66A": {"bas": "bas:m1", "ntr": "ntr:m6", "typ": "typ:m7"},
    "76A": {"bas": "bas:m52", "ntr": "ntr:m6", "typ": "typ:m7"},
    "9901": {"bas": "bas:m44", "ntr": "ntr:m6"},
    "75/76B": {"bas": "bas:m52", "ntr": "ntr:m3"},
    "75": {"bas": "bas:m52", "ntr": "ntr:m3", "typ": "typ:m8"},
    "753": {"bas": "bas:m120", "ntr": "ntr:m3", "typ": "typ:m8"},
    "76B": {"bas": "bas:m52", "ntr": "ntr:m3", "typ": "typ:m7"},
    "65/66B": {"bas": "bas:m1", "ntr": "ntr:m3"},
    "65": {"bas": "bas:m1", "ntr": "ntr:m3", "typ": "typ:m8"},
    "66B": {"bas": "bas:m1", "ntr": "ntr:m3", "typ": "typ:m7"},
    "9903": {"bas": "bas:m59", "spec": "spec:m16"},
    "780": {"bas": "bas:m49", "mdp": "mdp:m4", "sts": "sts:m9"},
    "680": {"bas": "bas:m49", "mdp": "mdp:m5", "sts": "sts:m9"},
    "67/77": {"bas": "bas:m49", "spec": "spec:m17"},
    "9904": {"bas": "bas:m59"},
    "789": {"bas": "bas:m43", "mdp": "mdp:m4", "sts": "sts:m6"},
    "689": {"bas": "bas:m43", "mdp": "mdp:m5", "sts": "sts:m6"},
    "9905": {"bas": "bas:m59", "sts": "sts:m11"},
}

_APPROP_DIMS: dict[str, dict[str, str]] = {
    "9906": {"bas": "bas:m44", "sts": "sts:m11"},
    "14P": {"bas": "bas:m61", "sts": "sts:m8"},
    "791/2": {"bas": "bas:m37", "mdp": "mdp:m4", "ntr": "ntr:m4"},
    "691/2": {"bas": "bas:m37", "mdp": "mdp:m5", "ntr": "ntr:m4"},
    "691": {"bas": "bas:m38", "mdp": "mdp:m5", "ntr": "ntr:m4"},
    "6920": {"bas": "bas:m43", "mdp": "mdp:m5", "ntr": "ntr:m4", "rsn": "rsn:m1"},
    "6921": {"bas": "bas:m43", "mdp": "mdp:m5", "ntr": "ntr:m4", "typ": "typ:m1"},
    "794": {"bas": "bas:m62"},
    "694/7": {"bas": "bas:m63", "sts": "sts:m12"},
    "694": {"bas": "bas:m63", "bnf": "bnf:m1", "sts": "sts:m12"},
    "695": {"bas": "bas:m63", "bnf": "bnf:m2", "sts": "sts:m12"},
    "696": {"bas": "bas:m63", "bnf": "bnf:m3", "sts": "sts:m12"},
    "697": {"bas": "bas:m63", "bnf": "bnf:m4", "sts": "sts:m12"},
}

# Fixed asset movements (sections 6.1.1, 6.1.2, 6.1.3)
_FA_IVA_DIMS: dict[str, dict[str, str]] = {
    "8059P": {
        "bas": "bas:m2",
        "bkd": "bkd:m4",
        "ntr": "ntr:m1",
        "aln": "aln:m1",
        "prd": "prd:m2",
        "rut": "rut:m1",
    },
    "8029": {"bas": "bas:m2", "bkd": "bkd:m4", "ntr": "ntr:m1", "mdp": "mdp:m6"},
    "8039": {"bas": "bas:m2", "ntr": "ntr:m1", "mdp": "mdp:m8"},
    "8049": {"bas": "bas:m2", "bkd": "bkd:m4", "ntr": "ntr:m1", "mdp": "mdp:m7"},
    "8059": {"bas": "bas:m2", "bkd": "bkd:m4", "ntr": "ntr:m1"},
    "8129P": {
        "bas": "bas:m2",
        "bkd": "bkd:m1",
        "ntr": "ntr:m1",
        "aln": "aln:m1",
        "prd": "prd:m2",
        "rut": "rut:m1",
    },
    "8079": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m1", "mdp": "mdp:m6"},
    "8089": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m1", "mdp": "mdp:m10"},
    "8099": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m1", "mdp": "mdp:m11"},
    "8109": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m1", "mdp": "mdp:m12"},
    "8119": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m1", "mdp": "mdp:m9"},
    "8129": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m1"},
}

_FA_MVA_DIMS: dict[str, dict[str, str]] = {
    "8199P": {
        "bas": "bas:m2",
        "bkd": "bkd:m4",
        "ntr": "ntr:m2",
        "aln": "aln:m1",
        "prd": "prd:m2",
        "rut": "rut:m1",
    },
    "8169": {"bas": "bas:m2", "bkd": "bkd:m4", "ntr": "ntr:m2", "mdp": "mdp:m6"},
    "8179": {"bas": "bas:m2", "bkd": "bkd:m4", "ntr": "ntr:m2", "mdp": "mdp:m8"},
    "8189": {"bas": "bas:m2", "bkd": "bkd:m4", "ntr": "ntr:m2", "mdp": "mdp:m7"},
    "8199": {"bas": "bas:m2", "bkd": "bkd:m4", "ntr": "ntr:m2"},
    "8259P": {
        "bas": "bas:m2",
        "bkd": "bkd:m5",
        "ntr": "ntr:m2",
        "aln": "aln:m1",
        "prd": "prd:m2",
        "rut": "rut:m1",
    },
    "8219": {"bas": "bas:m2", "bkd": "bkd:m5", "ntr": "ntr:m2", "mdp": "mdp:m6"},
    "8229": {"bas": "bas:m2", "bkd": "bkd:m5", "ntr": "ntr:m2", "mdp": "mdp:m11"},
    "8239": {"bas": "bas:m2", "bkd": "bkd:m5", "ntr": "ntr:m2", "mdp": "mdp:m12"},
    "8249": {"bas": "bas:m2", "bkd": "bkd:m5", "ntr": "ntr:m2", "mdp": "mdp:m9"},
    "8259": {"bas": "bas:m2", "bkd": "bkd:m5", "ntr": "ntr:m2"},
    "8329P": {
        "bas": "bas:m2",
        "bkd": "bkd:m1",
        "ntr": "ntr:m2",
        "aln": "aln:m1",
        "prd": "prd:m2",
        "rut": "rut:m1",
    },
    "8279": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m2", "mdp": "mdp:m6"},
    "8289": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m2", "mdp": "mdp:m10"},
    "8299": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m2", "mdp": "mdp:m11"},
    "8309": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m2", "mdp": "mdp:m12"},
    "8319": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m2", "mdp": "mdp:m9"},
    "8329": {"bas": "bas:m2", "bkd": "bkd:m1", "ntr": "ntr:m2"},
}

_FA_FVA_DIMS: dict[str, dict[str, str]] = {
    # Financial fixed assets — section 6.1.3.  The acquisition-value column is a
    # full movement (opening + mutations = closing, reconciled by va_06.01.3_0001)
    # carried on bas:m70; the revaluations / write-downs / uncalled columns are
    # movements too (va_06.01.3_0002 / 0003 / 0004), on bas:m2.  All carry
    # psn:m1 (aggregate) + rls:m1 and split by bkd; NO ntr (that was komptine's bug).
    # Mutations carry mdp; every opening "P" key carries aln:m1 + rut:m1 and is
    # emitted with prd:m2 (hypercubes HC1 / HC2 of sect s.06.01.3.cdefhi).
    # -- acquisition value (bas:m70): opening / acq / disposals / transfers /
    #    other-mutations / closing
    "8395P": {
        "bas": "bas:m70",
        "bkd": "bkd:m4",
        "psn": "psn:m1",
        "rls": "rls:m1",
        "aln": "aln:m1",
        "rut": "rut:m1",
    },
    "8365": {"bas": "bas:m70", "bkd": "bkd:m4", "psn": "psn:m1", "rls": "rls:m1", "mdp": "mdp:m6"},
    "8375": {"bas": "bas:m70", "bkd": "bkd:m4", "psn": "psn:m1", "rls": "rls:m1", "mdp": "mdp:m8"},
    "8385": {"bas": "bas:m70", "bkd": "bkd:m4", "psn": "psn:m1", "rls": "rls:m1", "mdp": "mdp:m9"},
    "8386": {"bas": "bas:m70", "bkd": "bkd:m4", "psn": "psn:m1", "rls": "rls:m1", "mdp": "mdp:m7"},
    "8395": {"bas": "bas:m70", "bkd": "bkd:m4", "psn": "psn:m1", "rls": "rls:m1"},
    # -- revaluations / write-downs / uncalled: closing values, and the
    #    write-downs charged / written back (from the 28x9 contras)
    "8455": {"bas": "bas:m2", "bkd": "bkd:m5", "psn": "psn:m1", "rls": "rls:m1"},
    "8475": {"bas": "bas:m2", "bkd": "bkd:m2", "psn": "psn:m1", "rls": "rls:m1", "mdp": "mdp:m6"},
    "8485": {"bas": "bas:m2", "bkd": "bkd:m2", "psn": "psn:m1", "rls": "rls:m1", "mdp": "mdp:m10"},
    "8525": {"bas": "bas:m2", "bkd": "bkd:m2", "psn": "psn:m1", "rls": "rls:m1"},
    "8555": {"bas": "bas:m2", "bkd": "bkd:m6", "psn": "psn:m1", "rls": "rls:m1"},
    "8455P": {
        "bas": "bas:m2",
        "bkd": "bkd:m5",
        "psn": "psn:m1",
        "rls": "rls:m1",
        "aln": "aln:m1",
        "rut": "rut:m1",
    },
    "8525P": {
        "bas": "bas:m2",
        "bkd": "bkd:m2",
        "psn": "psn:m1",
        "rls": "rls:m1",
        "aln": "aln:m1",
        "rut": "rut:m1",
    },
    "8555P": {
        "bas": "bas:m2",
        "bkd": "bkd:m6",
        "psn": "psn:m1",
        "rls": "rls:m1",
        "aln": "aln:m1",
        "rut": "rut:m1",
    },
}

# Section 6.3 — Debts maturity dimension mapping
# (42) uses part:m3 (BS passiva — already on BS), the rest use part:m6 (notes)
_DEBTS_MATURITY_DIMS: dict[str, dict[str, str]] = {
    "(42)": {"bas": "bas:m50", "rst": "rst:m3"},
    # 1-5yr bucket
    "8912": {"bas": "bas:m50", "rst": "rst:m7"},
    "8802": {"bas": "bas:m50", "ntr": "ntr:m3", "rst": "rst:m7"},
    "8862": {"bas": "bas:m50", "typ": "typ:m3", "rst": "rst:m7"},
    "8892": {"bas": "bas:m20", "spec": "spec:m5", "rst": "rst:m7"},
    "8902": {"bas": "bas:m50", "typ": "typ:m1", "rst": "rst:m7"},
    # >5yr bucket
    "8913": {"bas": "bas:m50", "rst": "rst:m8"},
    "8803": {"bas": "bas:m50", "ntr": "ntr:m3", "rst": "rst:m8"},
    "8863": {"bas": "bas:m50", "typ": "typ:m3", "rst": "rst:m8"},
    "8893": {"bas": "bas:m20", "spec": "spec:m5", "rst": "rst:m8"},
    "8903": {"bas": "bas:m50", "typ": "typ:m1", "rst": "rst:m8"},
}

# Section 6.3 — Guaranteed debts dimension mapping
# rst:m4 = guaranteed by Belgian public authorities
# rst:m5 = guaranteed by real securities on assets
_DEBTS_GUARANTEED_DIMS: dict[str, dict[str, str]] = {
    # Belgian public authorities (rst:m4)
    "9061": {"bas": "bas:m50", "rst": "rst:m4"},
    "8921": {"bas": "bas:m50", "ntr": "ntr:m3", "rst": "rst:m4"},
    "891": {"bas": "bas:m50", "ntr": "ntr:m3", "rst": "rst:m4", "spec": "spec:m2"},
    "901": {"bas": "bas:m51", "ntr": "ntr:m3", "rst": "rst:m4", "typ": "typ:m1"},
    "8981": {"bas": "bas:m50", "typ": "typ:m3", "rst": "rst:m4"},
    "8991": {"bas": "bas:m50", "rst": "rst:m4", "spec": "spec:m3", "typ": "typ:m3"},
    "9001": {"bas": "bas:m50", "rst": "rst:m4", "spec": "spec:m4", "typ": "typ:m3"},
    "9011": {"bas": "bas:m20", "spec": "spec:m5", "rst": "rst:m4"},
    "9021": {"bas": "bas:m50", "spec": "spec:m6", "rst": "rst:m4"},
    "9051": {"bas": "bas:m50", "typ": "typ:m1", "rst": "rst:m4"},
    # Real securities on assets (rst:m5)
    "9062": {"bas": "bas:m50", "rst": "rst:m5"},
    "8922": {"bas": "bas:m50", "ntr": "ntr:m3", "rst": "rst:m5"},
    "892": {"bas": "bas:m50", "ntr": "ntr:m3", "rst": "rst:m5", "spec": "spec:m2"},
    "902": {"bas": "bas:m51", "ntr": "ntr:m3", "rst": "rst:m5", "typ": "typ:m1"},
    "8982": {"bas": "bas:m50", "typ": "typ:m3", "rst": "rst:m5"},
    "8992": {"bas": "bas:m50", "rst": "rst:m5", "spec": "spec:m3", "typ": "typ:m3"},
    "9002": {"bas": "bas:m50", "rst": "rst:m5", "spec": "spec:m4", "typ": "typ:m3"},
    "9012": {"bas": "bas:m20", "spec": "spec:m5", "rst": "rst:m5"},
    "9022": {"bas": "bas:m50", "spec": "spec:m6", "rst": "rst:m5"},
    "9032": {"bas": "bas:m50", "rst": "rst:m5", "spec": "spec:m7"},
    "9042": {"bas": "bas:m50", "rst": "rst:m5", "spec": "spec:m8"},
    "9052": {"bas": "bas:m50", "typ": "typ:m1", "rst": "rst:m5"},
}

# Section 6.5 — Off-balance sheet dimension mapping
# All rubrics use bas:m87, gtd:m3; prd and part set at emission time.
_OBS_DIMS: dict[str, dict[str, str]] = {
    # Personal guarantees
    "9149": {"bas": "bas:m87", "gtd": "gtd:m3", "ntr": "ntr:m12", "spu": "spu:m14"},
    "9150": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m12",
        "spu": "spu:m14",
        "typ": "typ:m20",
    },
    # Real guarantees — own debts (spu:m16)
    "91611": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m16",
        "typ": "typ:m22",
        "qlt": "qlt:m2",
        "spec": "spec:m60",
    },
    "91621": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m16",
        "typ": "typ:m22",
        "spec": "spec:m61",
    },
    "91631": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m16",
        "typ": "typ:m23",
        "spec": "spec:m62",
    },
    "91711": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m16",
        "typ": "typ:m24",
        "spec": "spec:m63",
    },
    "91721": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m16",
        "typ": "typ:m25",
        "spec": "spec:m64",
    },
    "91811": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m16",
        "typ": "typ:m26",
        "qlt": "qlt:m2",
        "spec": "spec:m60",
    },
    "91821": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m16",
        "typ": "typ:m26",
        "spec": "spec:m65",
    },
    "91911": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m16",
        "typ": "typ:m27",
        "spec": "spec:m66",
    },
    "91921": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m16",
        "typ": "typ:m27",
        "spec": "spec:m65",
    },
    "92011": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m16",
        "typ": "typ:m28",
        "qlt": "qlt:m2",
        "spec": "spec:m67",
    },
    "92021": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m16",
        "typ": "typ:m28",
        "spec": "spec:m68",
    },
    # Real guarantees — third-party debts (spu:m17)
    "91612": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m17",
        "typ": "typ:m22",
        "qlt": "qlt:m2",
        "spec": "spec:m60",
    },
    "91622": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m17",
        "typ": "typ:m22",
        "spec": "spec:m61",
    },
    "91632": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m17",
        "typ": "typ:m23",
        "spec": "spec:m62",
    },
    "91712": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m17",
        "typ": "typ:m24",
        "spec": "spec:m63",
    },
    "91722": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m17",
        "typ": "typ:m25",
        "spec": "spec:m64",
    },
    "91812": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m17",
        "typ": "typ:m26",
        "qlt": "qlt:m2",
        "spec": "spec:m60",
    },
    "91822": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m17",
        "typ": "typ:m26",
        "spec": "spec:m65",
    },
    "91912": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m17",
        "typ": "typ:m27",
        "spec": "spec:m66",
    },
    "91922": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m17",
        "typ": "typ:m27",
        "spec": "spec:m65",
    },
    "92012": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m17",
        "typ": "typ:m28",
        "qlt": "qlt:m2",
        "spec": "spec:m67",
    },
    "92022": {
        "bas": "bas:m87",
        "gtd": "gtd:m3",
        "ntr": "ntr:m13",
        "spu": "spu:m17",
        "typ": "typ:m28",
        "spec": "spec:m68",
    },
    # Pensions
    "9220": {"bas": "bas:m91", "sts": "sts:m20"},
}

# Section 6.5 — text fact dimension mapping
_OBS_TEXT_DIMS: dict[str, dict[str, str]] = {
    "pension_text": {"bas": "bas:m91", "sts": "sts:m20", "dcl": "dcl:m16"},
    "obs_nature": {"bas": "bas:m92", "dcl": "dcl:m16"},
    "obs_rights": {"bas": "bas:m93", "spec": "spec:m72", "dcl": "dcl:m16"},
}

# Section 6.6 — Related enterprises dimension mapping
_RELATED_ENTERPRISES_DIMS: dict[str, dict[str, str]] = {
    "9294": {"bas": "bas:m2", "rls": "rls:m1"},
    "9295": {"bas": "bas:m10", "rls": "rls:m1"},
    "9500": {"bas": "bas:m10", "rls": "rls:m3"},
    "9501": {"bas": "bas:m50", "rls": "rls:m3"},
    "9502": {"bas": "bas:m50", "rls": "rls:m3", "typ": "typ:m1"},
}

# Section 6.2 — Capital state (own shares) — all met:int2, part:m6
_CAPITAL_DIMS: dict[str, dict[str, str]] = {
    "8721": {"psn": "psn:m20", "bas": "bas:m71", "spec": "spec:m89"},
    "8722": {"psn": "psn:m20", "bas": "bas:m71", "spec": "spec:m88"},
    "8731": {"psn": "psn:m22", "bas": "bas:m71", "spec": "spec:m89"},
    "8732": {"psn": "psn:m22", "bas": "bas:m71", "spec": "spec:m88"},
}

# Section 6.4 — Results detail — mixed metrics, part:m6
_RESULTS_DIMS: dict[str, dict[str, str]] = {
    "9087": {"bas": "bas:m73", "wkr": "wkr:m1", "mmt": "mmt:m2"},
    "76": {"bas": "bas:m72"},
    "66": {"bas": "bas:m1", "typ": "typ:m7"},
    "6502": {"bas": "bas:m48", "spu": "spu:m3", "mdp": "mdp:m2"},
}

# Section 9 (M-cap 8) — CSA info — all met:am1, part:m6
_CSA_DIMS: dict[str, dict[str, str]] = {
    "9072": {"bas": "bas:m45"},
    "9076": {"bas": "bas:m74"},
    "9061": {"bas": "bas:m50", "gtd": "gtd:m1"},
    "9078": {"bas": "bas:m52", "ntr": "ntr:m3", "spec": "spec:m28", "mdp": "mdp:m16"},
}

# Metric type per rubric: am1 = positive, am2 = signed.  A negative value of an
# am1 rubric is not emitted at all, so every rubric the model signs must be
# here: 631/4 «dotations (reprises)» is met:am2 «(+)/(-)» in every model (sect
# s.04.00.0.cd/ef of the 23.0-26.0 taxonomies), and a reversal year on
# 6311/6341 makes it negative while 9901 counts it.
_SIGNED_RUBRICS = {
    "10/15",
    "14",
    "62",
    "631/4",
    "65",
    "66",
    "66A",
    "66B",
    "680",
    "780",
    "65/66B",
    "635/8",
    "6502",
    "67/77",
    "9900",
    "9901",
    "9903",
    "9904",
    "9905",
    "9906",
    "14P",
    "(14)",
    "8386",
}

# Metric type overrides for non-monetary facts (default is am1/am2)
_METRIC_OVERRIDES: dict[str, str] = {
    "8721": "int2",
    "8722": "int2",
    "8731": "int2",
    "8732": "int2",
    "9087": "int3",
}

# Part dimension overrides — rubrics that use a different part than m1
_PART_OVERRIDES: dict[str, str] = {
    "(42)": "part:m3",
}

# ---------------------------------------------------------------------------
# Bilan social — abridged/micro social balance
# ---------------------------------------------------------------------------
# The CBSO taxonomy models it as section s.11.00.0.ef (micro m07/m87) /
# s.12.00.0.cd (abridged m01/m81), imported ONLY by the -f (full) model entry
# points — never by -a.  Every cell below is a met: metric with an explicit
# dimension coordinate, verified fact-by-fact against the taxonomy's own
# template instance (nbb-cbso-23.0.8.zip, the Examples/87_FR_23.0_* instance:
# each fact's VALUE is its official rubric code, so code → (concept, dims)
# is authoritative).  Storage keys follow the official rubric numbers —
# note the official category order 130 direction / 134 employés /
# 132 ouvriers / 133 autres (the paper form prints 134 between 130 and 132).

# Table I.A — averages over the year: official cell codes rubric+column
# (column 1 = temps plein, 2 = temps partiel, 3 = total; prior = total only).
_BS11_1A_ROWS = ["100", "101", "102"]

# Table I.B — workers at closing date, rows × (_ft, _pt, _fte) columns.
_BS11_1B_ROWS = [
    "105",
    "110",
    "111",
    "112",
    "113",
    "120",
    "1200",
    "1201",
    "1202",
    "1203",
    "121",
    "1210",
    "1211",
    "1212",
    "1213",
    "130",
    "134",
    "132",
    "133",
]

# Table II — staff movements, rows × (_ft, _pt, _fte) columns.
_BS11_2_ROWS = ["205", "305"]

# Table III — training (codes already split by gender: men / men+10).
_BS11_3_CODES = [
    "5801",
    "5802",
    "5803",
    "58031",
    "58032",
    "58033",
    "5811",
    "5812",
    "5813",
    "58131",
    "58132",
    "58133",
    "5821",
    "5822",
    "5823",
    "5831",
    "5832",
    "5833",
    "5841",
    "5842",
    "5843",
    "5851",
    "5852",
    "5853",
]

# All numeric storage keys for the social section dict.
_BS11_ALL_CODES: list[str] = []
for _r in _BS11_1A_ROWS:
    _BS11_ALL_CODES += [f"{_r}1", f"{_r}2", f"{_r}3", f"{_r}3_prior"]
for _r in _BS11_1B_ROWS + _BS11_2_ROWS:
    _BS11_ALL_CODES += [f"{_r}_ft", f"{_r}_pt", f"{_r}_fte"]
_BS11_ALL_CODES += _BS11_3_CODES

# The cells of table I.A with an N-1 twin (``1003_prior`` …): the year's totals of the
# average workforce, hours worked and personnel costs.
_BS11_PRIOR_TOTALS = ("1003", "1013", "1023")

# Non-numeric social key: the commissions paritaires the company falls under,
# stored as a comma/space-separated string of CP numbers (e.g. "200").
_BS11_CP_KEY = "joint_committees"


def _bs11_build_cells() -> dict[str, tuple[str, dict[str, str]]]:
    """Storage key → (met concept, explicit dims) for every social cell."""
    cells: dict[str, tuple[str, dict[str, str]]] = {}
    base = {"wkr": "wkr:m1", "part": "part:m8"}
    cols = (("1", "wrg:m1"), ("2", "wrg:m2"), ("3", "wrg:m3"))

    # I.A — nombre moyen (dec1) / heures prestées (int4) / frais de personnel (am2)
    for col, wrg in cols:
        avg = {**base, "bas": "bas:m73", "typ": "typ:m16", "gdr": "gdr:m1", "prd": "prd:m1"}
        cells[f"100{col}"] = ("dec1", {**avg, "wrg": wrg})
        hrs = {**base, "bas": "bas:m73", "hrs": "hrs:m1", "gdr": "gdr:m1", "prd": "prd:m1"}
        cells[f"101{col}"] = ("int4", {**hrs, "wrg": wrg})
        cost = {**base, "bas": "bas:m1", "ntr": "ntr:m7", "gdr": "gdr:m1", "prd": "prd:m1"}
        cells[f"102{col}"] = ("am2", {**cost, "wrg": wrg})
    for code in _BS11_PRIOR_TOTALS:
        concept, dims = cells[code]
        cells[f"{code}_prior"] = (concept, {**dims, "prd": "prd:m2"})

    # I.B — closing date (mmt:m2); II — movements (mdp entrées/sorties, no prd)
    row_extra: dict[str, dict[str, str]] = {
        "105": {},
        "110": {"epc": "epc:m1"},
        "111": {"epc": "epc:m2"},
        "112": {"epc": "epc:m3"},
        "113": {"epc": "epc:m4"},
        "120": {"gdr": "gdr:m2"},
        "1200": {"gdr": "gdr:m2", "dgl": "dgl:m1"},
        "1201": {"gdr": "gdr:m2", "dgl": "dgl:m2"},
        "1202": {"gdr": "gdr:m2", "dgl": "dgl:m3"},
        "1203": {"gdr": "gdr:m2", "dgl": "dgl:m4"},
        "121": {"gdr": "gdr:m3"},
        "1210": {"gdr": "gdr:m3", "dgl": "dgl:m1"},
        "1211": {"gdr": "gdr:m3", "dgl": "dgl:m2"},
        "1212": {"gdr": "gdr:m3", "dgl": "dgl:m3"},
        "1213": {"gdr": "gdr:m3", "dgl": "dgl:m4"},
        "130": {"pfc": "pfc:m1"},
        "134": {"pfc": "pfc:m2"},
        "132": {"pfc": "pfc:m3"},
        "133": {"pfc": "pfc:m4"},
        "205": {"mdp": "mdp:m19"},
        "305": {"mdp": "mdp:m20"},
    }
    for rub, extra in row_extra.items():
        closing = rub not in ("205", "305")
        common = {**base, "bas": "bas:m73", **extra}
        if closing:
            common.update({"mmt": "mmt:m2", "prd": "prd:m1"})
        cells[f"{rub}_ft"] = ("int3", {**common, "wrg": "wrg:m1"})
        cells[f"{rub}_pt"] = ("int3", {**common, "wrg": "wrg:m2"})
        cells[f"{rub}_fte"] = ("dec1", {**common, "qlt": "qlt:m3", "wrg": "wrg:m3"})

    # III — formation (men / women = men+10)
    formation: tuple[tuple[str, str, str, dict[str, str]], ...] = (
        ("5801", "5811", "int3", {"bas": "bas:m73", "cvt": "cvt:m1"}),
        ("5802", "5812", "int4", {"bas": "bas:m73", "cvt": "cvt:m1", "hrs": "hrs:m2"}),
        ("5803", "5813", "am1", {"bas": "bas:m1", "cvt": "cvt:m1", "ntr": "ntr:m9"}),
        (
            "58031",
            "58131",
            "am1",
            {"bas": "bas:m1", "cvt": "cvt:m1", "ntr": "ntr:m17", "spec": "spec:m84"},
        ),
        (
            "58032",
            "58132",
            "am1",
            {"bas": "bas:m1", "bnf": "bnf:m5", "cvt": "cvt:m1", "ntr": "ntr:m9", "typ": "typ:m31"},
        ),
        (
            "58033",
            "58133",
            "am1",
            {"bas": "bas:m112", "cvt": "cvt:m1", "mdp": "mdp:m21", "ntr": "ntr:m9"},
        ),
        ("5821", "5831", "int3", {"bas": "bas:m73", "cvt": "cvt:m2"}),
        ("5822", "5832", "int4", {"bas": "bas:m73", "cvt": "cvt:m2", "hrs": "hrs:m2"}),
        ("5823", "5833", "am1", {"bas": "bas:m1", "cvt": "cvt:m2", "ntr": "ntr:m9"}),
        ("5841", "5851", "int3", {"bas": "bas:m73", "cvt": "cvt:m3"}),
        ("5842", "5852", "int4", {"bas": "bas:m73", "cvt": "cvt:m3", "hrs": "hrs:m2"}),
        ("5843", "5853", "am1", {"bas": "bas:m1", "cvt": "cvt:m3", "ntr": "ntr:m9"}),
    )
    for men, women, concept, extra in formation:
        cells[men] = (concept, {**base, **extra, "gdr": "gdr:m2"})
        cells[women] = (concept, {**base, **extra, "gdr": "gdr:m3"})
    return cells


_BS11_CELLS = _bs11_build_cells()

# Valid jcc (commission paritaire) enum members in the CBSO taxonomy —
# extracted from fws/23.0/enum/jcc-enum-definition.xml (identical in 25.0 and
# 26.0).  A CP number in this set is additionally emitted as a typed
# jcc-enum:list1 fact (value ``jcc:m<code>``); any other number (sub-CPs the
# enum omits, e.g. 218) is carried by the met:str2 fact alone, exactly like
# the taxonomy's own template instance does.
_JCC_ENUM_MEMBERS = frozenset(
    """
    100 101 102 104 105 106 107 109 110 111 112 113 114 115 116 117 118 119
    120 121 124 125 126 127 128 129 130 132 133 136 139 140 142 143 144 145
    146 148 149 152 200 201 202 203 205 207 209 210 211 214 215 216 217 219
    220 221 222 223 224 225 226 227 300 301 302 303 304 306 307 309 310 311
    312 313 314 315 316 317 318 319 320 321 322 323 324 325 326 327 328 329
    330 331 332 333 334 335 336 337 339 340 341
    10201 10202 10203 10204 10205 10206 10207 10208 10209 10210 10211
    10601 10602 10603 11304 12001 12003 12501 12502 12503
    14001 14002 14003 14004 14005 14201 14202 14203 14204
    14901 14902 14903 14904 15201 15202 20201 22501 22502
    30101 30102 30103 30105 30301 30303 31501 31502 31503
    31801 31802 31901 31902 32201 32701 32702 32703
    32801 32802 32803 32901 32902 32903 33901 33902 33903
    """.split()  # noqa: SIM905
)


def parse_joint_committees(raw: str | None) -> list[str]:
    """Normalise the stored CP string ("200, 337.01") to bare digit codes.

    Dots are dropped (official sub-CP notation 202.01 = taxonomy code 20201);
    duplicates are removed preserving order.  Raises ``ValueError`` on a token
    that is not a CP number — fail loud, the deposit would be rejected.
    """
    out: list[str] = []
    for token in (raw or "").replace(";", ",").replace(" ", ",").split(","):
        token = token.strip().replace(".", "")
        if not token:
            continue
        if not token.isdigit():
            raise ValueError(f"commission paritaire invalide: {token!r}")
        code = str(int(token))
        if code not in out:
            out.append(code)
    return out


# ---------------------------------------------------------------------------
# Filed XBRL parser — extracts rubric values from old-format (pfs:) filings
# ---------------------------------------------------------------------------

_FILED_XBRL_BS_ASSETS_MAP: dict[str, str] = {
    "Assets": "20/58",
    "FormationExpenses": "20",
    "FixedAssetsFormationExpensesExcluded": "21/28",
    "IntangibleFixedAssets": "21",
    "TangibleFixedAssets": "22/27",
    "LandBuildings": "22",
    "PlantMachineryEquipment": "23",
    "FurnitureVehicles": "24",
    "OtherTangibleAssets": "26",
    "AssetsUnderConstructionAdvancePayments": "27",
    "FinancialFixedAssets": "28",
    "CurrentsAssets": "29/58",
    "AmountsReceivableMoreOneYear": "29",
    "TradeDebtorsMoreOneYear": "290",
    "OtherAmountsReceivableMoreOneYear": "291",
    "StocksContractsProgress": "3",
    "Stocks": "30/36",
    "ContractsProgress": "37",
    "AmountsReceivableWithinOneYear": "40/41",
    "TradeDebtorsWithinOneYear": "40",
    "OtherAmountsReceivableWithinOneYear": "41",
    "CurrentInvestments": "50/53",
    "CashBankHand": "54/58",
    "DeferredChargesAccruedIncome": "490/1",
}

_FILED_XBRL_BS_PASSIVA_MAP: dict[str, str] = {
    "EquityLiabilities": "10/49",
    "Equity": "10/15",
    "EquityContribution": "10/11",
    "Capital": "10",
    "IssuedCapital": "100",
    "UncalledCapital": "101",
    "SharePremiumAccount": "11",
    "RevaluationSurpluses": "12",
    "Reserves": "13",
    "LegalReserve": "130",
    "ReservesNotAvailable": "130/1",
    "ReservesAvailableForDistribution": "132",
    "ReservesFreeDistribution": "133",
    "AccumulatedProfitsLosses": "14",
    "InvestmentSubsidies": "15",
    "AdvanceShareholders": "19",
    "Provisions": "16",
    "ProvisionsRisksCharges": "160/5",
    "DeferredTaxes": "168",
    "AmountsPayable": "17/49",
    "AmountsPayableMoreOneYear": "17",
    "FinancialDebtsRemainingTermMoreOneYear": "170/4",
    "AmountsPayableMoreOneYearCreditInstitutionsLeasingOtherSimilarObligations": "172/3",
    "OtherFinancialDebtsRemainingTermMoreOneYear": "174/0",
    "TradeDebtsPayableMoreOneYear": "175",
    "AdvancesReceivedContractsProgressMoreOneYear": "176",
    "OtherAmountsPayableMoreOneYear": "178/9",
    "AmountsPayableWithinOneYear": "42/48",
    "CurrentPortionAmountsPayableMoreOneYearFallingDueWithinOneYear": "42",
    "FinancialDebtsWithinOneYear": "43",
    "CreditInstitutionsCurrentPortionMoreOneYear": "430/8",
    "OtherLoans": "439",
    "TradeDebtsPayableWithinOneYear": "44",
    "SuppliersInvoicesToReceiveWithinOneYear": "440/4",
    "TaxesRemunerationSocialSecurity": "45",
    "Taxes": "450/3",
    "RemunerationSocialSecurity": "454/9",
    "OtherAmountsPayableWithinOneYear": "47/48",
    "AccruedChargesDeferredIncome": "492/3",
}

_FILED_XBRL_PNL_MAP: dict[str, str] = {
    "Turnover": "70",
    "CostSalesServices": "60/61",
    "GrossOperatingMargin": "9900",
    "OperatingProfitLoss": "9901",
    "Remuneration": "62",
    "DepreciationOtherAmountsWrittenDownFormationExpensesIntangibleTangibleFixedAssets": "630",
    "AmountsWrittenDownStocksContractsProgressWorkInProgress"
    "TradeDebtorsWriteBacksAppropriations": "631/4",
    "ProvisionsRisksChargesAppropriations": "635/8",
    "MiscellaneousOperatingCharges": "640/8",
    "OperatingChargesAsRestructuringCosts": "649",
    "NonRecurringOperatingIncome": "76A",
    "NonRecurringOperatingCharges": "66A",
    "FinancialIncomeNonRecurringFinancialIncomeIncluded": "75/76B",
    "FinancialIncome": "75",
    "RecurringFinancialIncome": "753",
    "NonRecurringFinancialIncome": "76B",
    "FinancialChargesNonRecurringFinancialChargesIncluded": "65/66B",
    "FinancialCharges": "65",
    "NonRecurringFinancialCharges": "66B",
    "GainLossBeforeTaxes": "9903",
    "TransferFromDeferredTaxes": "780",
    "TransferToDeferredTaxes": "680",
    "IncomeTaxes": "67/77",
    "GainLossPeriod": "9904",
    "TransferFromUntaxedReserves": "789",
    "TransferToUntaxedReserves": "689",
    "GainLossToBeAppropriated": "9905",
}


def pfs_namespace(root: ET.Element) -> str | None:
    """The pfs namespace of an old (pre-2022) instance, None for the CBSO format.

    The namespace varies by taxonomy year; the first fact element in it tells.
    """
    for elem in root:
        tag = elem.tag
        if tag.startswith("{") and "/pfs/ci/" in tag and "/gcd/" not in tag and "/vl/" not in tag:
            return tag[1 : tag.index("}")]
    return None


def parse_filed_xbrl(xbrl_path: Path | str) -> dict:
    """Parse a previously filed BNB XBRL and extract rubric values.

    Returns a dict with "assets", "passiva", "pnl" sub-dicts mapping
    BNB rubric codes to string values (e.g. "1234567.89").  The old pfs: format
    is read here; the current CBSO (dimensional) format by
    :func:`komptine.bnb_import.parse_cbso_xbrl` (its whole ``prior_override`` row).
    A reader only: the writers that record comparatives, with their checks, are
    :func:`komptine.bnb_import.import_prior_xbrl` and ``import_prior_comparatives``.
    """
    xbrli_ns = "http://www.xbrl.org/2003/instance"
    tree = ET.parse(str(xbrl_path))
    root = tree.getroot()

    pfs_ns = pfs_namespace(root)
    if not pfs_ns:
        from komptine.bnb_import import parse_cbso_xbrl

        return parse_cbso_xbrl(xbrl_path).prior_override()

    # Parse contexts to identify current-year instant and duration
    contexts: dict[str, tuple] = {}
    for ctx in root.findall(f"{{{xbrli_ns}}}context"):
        ctx_id = ctx.get("id")
        period = ctx.find(f"{{{xbrli_ns}}}period")
        instant = period.find(f"{{{xbrli_ns}}}instant")
        start = period.find(f"{{{xbrli_ns}}}startDate")
        end = period.find(f"{{{xbrli_ns}}}endDate")
        if instant is not None:
            contexts[ctx_id] = ("instant", instant.text)
        elif start is not None and end is not None:
            contexts[ctx_id] = ("duration", start.text, end.text)

    instant_ctxs = {k: v for k, v in contexts.items() if v[0] == "instant"}
    duration_ctxs = {k: v for k, v in contexts.items() if v[0] == "duration"}
    current_instant = max(instant_ctxs, key=lambda k: instant_ctxs[k][1])
    current_duration = (
        max(duration_ctxs, key=lambda k: duration_ctxs[k][2]) if duration_ctxs else None
    )

    instant_facts: dict[str, str] = {}
    duration_facts: dict[str, str] = {}
    pfs_prefix = f"{{{pfs_ns}}}"

    for elem in root:
        if not elem.tag.startswith(pfs_prefix):
            continue
        ctx_ref = elem.get("contextRef")
        if not ctx_ref or elem.text is None:
            continue
        local_name = elem.tag[len(pfs_prefix) :]
        if ctx_ref == current_instant:
            instant_facts[local_name] = elem.text.strip()
        elif ctx_ref == current_duration:
            duration_facts[local_name] = elem.text.strip()

    def _round(val: str) -> str:
        return str(Decimal(val).quantize(Decimal("0.01")))

    assets: dict[str, str] = {}
    for xbrl_name, rubric in _FILED_XBRL_BS_ASSETS_MAP.items():
        if xbrl_name in instant_facts:
            assets[rubric] = _round(instant_facts[xbrl_name])

    passiva: dict[str, str] = {}
    for xbrl_name, rubric in _FILED_XBRL_BS_PASSIVA_MAP.items():
        if xbrl_name in instant_facts:
            passiva[rubric] = _round(instant_facts[xbrl_name])

    pnl: dict[str, str] = {}
    for xbrl_name, rubric in _FILED_XBRL_PNL_MAP.items():
        if xbrl_name in duration_facts:
            pnl[rubric] = _round(duration_facts[xbrl_name])

    source_year = instant_ctxs[current_instant][1][:4]

    return {
        "source_year": int(source_year),
        "assets": assets,
        "passiva": passiva,
        "pnl": pnl,
    }


# Display specs for iXBRL tables and the export-page form
_DISPLAY_BS11_1A: list[tuple[str, str, str]] = [
    ("100", "Gemiddeld aantal werknemers", "Nombre moyen de travailleurs"),
    (
        "101",
        "Aantal effectief gepresteerde uren",
        "Nombre d'heures effectivement prestées",
    ),
    ("102", "Personeelskosten (€)", "Frais de personnel (€)"),
]

# Official category order: 130 direction, 134 employés, 132 ouvriers, 133 autres.
_DISPLAY_BS11_1B: list[tuple[str, int, str, str]] = [
    ("105", 0, "Aantal werknemers", "Nombre de travailleurs"),
    ("110", 1, "Contract onbepaalde duur", "Contrat à durée indéterminée"),
    ("111", 1, "Contract bepaalde duur", "Contrat à durée déterminée"),
    ("112", 1, "Duidelijk omschreven werk", "Travail nettement défini"),
    ("113", 1, "Vervangingsovereenkomst", "Contrat de remplacement"),
    ("120", 0, "Mannen", "Hommes"),
    ("1200", 1, "Lager onderwijs", "Enseignement primaire"),
    ("1201", 1, "Secundair onderwijs", "Enseignement secondaire"),
    ("1202", 1, "Hoger niet-universitair", "Supérieur non universitaire"),
    ("1203", 1, "Universitair onderwijs", "Enseignement universitaire"),
    ("121", 0, "Vrouwen", "Femmes"),
    ("1210", 1, "Lager onderwijs", "Enseignement primaire"),
    ("1211", 1, "Secundair onderwijs", "Enseignement secondaire"),
    ("1212", 1, "Hoger niet-universitair", "Supérieur non universitaire"),
    ("1213", 1, "Universitair onderwijs", "Enseignement universitaire"),
    ("130", 0, "Directiepersoneel", "Personnel de direction"),
    ("134", 0, "Bedienden", "Employés"),
    ("132", 0, "Arbeiders", "Ouvriers"),
    ("133", 0, "Andere", "Autres"),
]

_DISPLAY_BS11_2: list[tuple[str, str, str]] = [
    ("205", "Ingetreden werknemers", "Travailleurs entrés"),
    ("305", "Uitgetreden werknemers", "Travailleurs sortis"),
]

# Training display: (code_men, code_women, indent, nl, fr)
_DISPLAY_BS11_3: list[tuple[str, str, int, str, str]] = [
    ("5801", "5811", 0, "Formeel: werknemers", "Formel: travailleurs"),
    ("5802", "5812", 0, "Formeel: uren", "Formel: heures"),
    ("5803", "5813", 0, "Formeel: nettokost", "Formel: coût net"),
    ("58031", "58131", 1, "Bruto directe kost", "Coût brut direct"),
    (
        "58032",
        "58132",
        1,
        "Bijdragen collectieve fondsen",
        "Cotisations fonds collectifs",
    ),
    ("58033", "58133", 1, "Ontvangen subsidies (-)", "Subventions reçues (-)"),
    ("5821", "5831", 0, "Informeel: werknemers", "Informel: travailleurs"),
    ("5822", "5832", 0, "Informeel: uren", "Informel: heures"),
    ("5823", "5833", 0, "Informeel: kost", "Informel: coût"),
    ("5841", "5851", 0, "Initieel: werknemers", "Initial: travailleurs"),
    ("5842", "5852", 0, "Initieel: uren", "Initial: heures"),
    ("5843", "5853", 0, "Initieel: kost", "Initial: coût"),
]


# Sections that are always "niet dienstig" for small companies (neutral keys).
#
# ⛔ `valuation` is NOT among them.  Art. 3:88 AR 29/04/2019 (contenu de
# l'annexe, microschéma) opens with «la description résumée des règles
# d'évaluation qui président aux constitutions et ajustements d'amortissements,
# réductions de valeur et provisions pour risques et charges et réévaluations»
# — the FIRST item of the micro annex, and the annexe is a constituent of the
# comptes annuels (art. 3:1), not one of the "le cas échéant" documents.  Every
# company has valuation rules, so the section can never be "sans objet": it is not in
# this list, and a section listed here is dropped from the export even when its text is
# written in `bnb_filing_data`.
_SANS_OBJET_DEFAULT = [
    "consolidation",
    "17",
]


# Free-text annex pages, pinned against the CBSO 23.0 taxonomy
# (`sect/s.06.05.0.ef-rend.xml`, `sect/s.06.06.0.ef-rend.xml` — the tables the
# micro model's own presentation linkbase references).  Both carry the text on
# `met:str1` (xbrli:stringItemType — keeps newlines; `str2` is a token and would
# flatten the paragraphs).  6.5 takes no `typ` dimension, 6.6 takes `typ:m2`.
#
# 6.5 is legally required (see `_SANS_OBJET_DEFAULT`).  6.6 «autres informations
# à communiquer dans l'annexe» is NOT in art. 3:88's list — it is emitted only
# when the filer has actually written something, and is theirs to clear.
_ANNEX_TEXT_DIMS: dict[str, dict[str, str]] = {
    "valuation": {"bas": "bas:m107", "part": "part:m6"},
    "other_info": {"bas": "bas:m108", "part": "part:m6", "typ": "typ:m2"},
}


# Section 13 (micro m07/m87) / 14 (abridged m01/m81) — «Conflits d'intérêts et
# contrats», the art. 7:103 / 5:77 / 7:231 al. 3 CSA reports deposited with the
# accounts.  Pinned against `sect/s.13.00.0.ef-rend.xml` and
# `s.14.00.0.cd-rend.xml` (CBSO 26.0): ONE table, `bas:m109` / `part:m7` /
# `typ:m33`, carrying `met:str1` (the text) or `met:bsb1` (a base64 PDF).  komptine
# emits the text.  ⚠️ The section is imported only by the `-f` entry point —
# like the bilan social — so a filing that carries it switches to `-f`
# (`_needs_full_entry_point`); the -a and -f models share the same assertions,
# verified by diffing `m07-a-other-formula.xml` against `m07-f-other-formula.xml`.
_CONFLICTS_TEXT_DIMS: dict[str, str] = {"bas": "bas:m109", "part": "part:m7", "typ": "typ:m33"}
_CONFLICTS_SECTION_KEY: dict[str, str] = {"micro": "13", "abridged": "14"}


def conflicts_section_key(schema: str) -> str:
    """The `bnb_filing_data` section key of «Conflits d'intérêts et contrats»
    under ``schema`` — 13 in the micro model, 14 in the abridged one."""
    return _CONFLICTS_SECTION_KEY[schema]


def annex_text(sections: dict, key: str) -> str:
    """The free-text annex page ``key``, or "" when absent/sans objet."""
    section = sections.get(key) or {}
    if not isinstance(section, dict) or section.get("sans_objet"):
        return ""
    return (section.get("text") or "").strip()


# ---------------------------------------------------------------------------
# Filing data persistence (bnb_filing_data table)
# ---------------------------------------------------------------------------

# Per-year turnover-disclosure choice (see load_pnl_disclosure). Has a dedicated,
# filed-lock-exempt writer — the generic save_filing_data refuses it.
PNL_TURNOVER_DISCLOSURE_SECTION = "pnl_disclosure"


def load_filing_data(conn: Connection, year: int, section: str) -> dict | None:
    row = conn.execute(
        "SELECT data FROM bnb_filing_data WHERE year = ? AND section_key = ?",
        (year, section),
    ).fetchone()
    if row:
        return json.loads(row["data"])
    return None


def save_filing_data(conn: Connection, year: int, section: str, data: dict) -> None:
    """Save (upsert) a manual BNB section. Blocked once the BNB is filed.

    The ``pnl_disclosure`` section is refused here — it has its own validated,
    filed-lock-exempt writer (:func:`save_pnl_disclosure`).
    """
    from komptine.exceptions import KomptineError
    from komptine.year_close import check_bnb_not_filed

    require_corporate(conn)
    if section == PNL_TURNOVER_DISCLOSURE_SECTION:
        raise KomptineError("pnl_disclosure has a dedicated writer — use save_pnl_disclosure")
    if section == DEBT_MATURITY_SECTION:
        raise KomptineError("debt_maturity has a dedicated writer — use save_debt_maturity")
    if section == NO_DEPOSIT_SECTION:
        raise KomptineError("no_deposit has a dedicated writer — use save_no_deposit")
    check_bnb_not_filed(conn, year)
    conn.execute(
        "INSERT INTO bnb_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT (year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, section, json.dumps(data, default=str)),
    )


def delete_filing_data(conn: Connection, year: int, section: str) -> dict | None:
    """Remove one manual BNB section and return what it held (None: nothing recorded).

    Blocked once the BNB is filed, and refused for the sections with a dedicated
    writer, like :func:`save_filing_data`.  The caller audits and commits.
    """
    from komptine.exceptions import KomptineError
    from komptine.year_close import check_bnb_not_filed

    require_corporate(conn)
    if section in (PNL_TURNOVER_DISCLOSURE_SECTION, DEBT_MATURITY_SECTION, NO_DEPOSIT_SECTION):
        raise KomptineError(f"{section} has a dedicated writer")
    check_bnb_not_filed(conn, year)
    previous = load_filing_data(conn, year, section)
    conn.execute("DELETE FROM bnb_filing_data WHERE year = ? AND section_key = ?", (year, section))
    return previous


def load_all_filing_data(conn: Connection, year: int) -> dict[str, dict]:
    result = {}
    for row in conn.execute(
        "SELECT section_key, data FROM bnb_filing_data WHERE year = ?", (year,)
    ).fetchall():
        result[row["section_key"]] = json.loads(row["data"])
    return result


def load_pnl_disclosure(conn: Connection, year: int) -> bool:
    """Whether the income statement discloses turnover (70) + cost of sales (60/61).

    The BNB micro (m07) and abridged (VKT) income statements let the filer either
    FOLD turnover and cost of sales into the confidential gross margin (rubric
    9900) — komptine's default — or DISCLOSE the two rubrics explicitly, exactly as
    the schéma complet always does. This is a per-filing editorial choice, not a
    property of the model: two micro filers in the same m07 taxonomy diverge
    (one micro filer may disclose while another folds).
    It is therefore stored per year rather than inferred. Returns False (fold,
    confidential) when unset — byte-identical to the historical behaviour.
    """
    data = load_filing_data(conn, year, PNL_TURNOVER_DISCLOSURE_SECTION)
    if not data:
        return False
    return bool(data.get("disclose_turnover", False))


def save_pnl_disclosure(conn: Connection, year: int, disclose: bool) -> None:
    """Set the per-year turnover-disclosure choice (see :func:`load_pnl_disclosure`).

    Deliberately NOT guarded by ``check_bnb_not_filed``: this is presentation
    metadata that makes komptine's export REPRODUCE what was already deposited (a
    filed micro filing that disclosed turnover), never a change to any financial
    figure — so it must stay settable on a filed year, like ``save_enrolled_tax``.
    """
    require_corporate(conn)
    conn.execute(
        "INSERT INTO bnb_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT (year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (
            year,
            PNL_TURNOVER_DISCLOSURE_SECTION,
            json.dumps({"disclose_turnover": bool(disclose)}),
        ),
    )


def clear_pnl_disclosure(conn: Connection, year: int) -> None:
    """Remove the turnover-disclosure override for ``year`` (back to fold/default)."""
    require_corporate(conn)
    conn.execute(
        "DELETE FROM bnb_filing_data WHERE year = ? AND section_key = ?",
        (year, PNL_TURNOVER_DISCLOSURE_SECTION),
    )


# ---------------------------------------------------------------------------
# Debt maturity — a recorded year-end decision, never a derivation
# ---------------------------------------------------------------------------
#
# The balance sheet splits debts by REMAINING maturity at the balance-sheet
# date (rubric 17 > 1 year, 42 = the part of it falling due within the year,
# 42/48 <= 1 year).  komptine holds no loan agreements, no repayment schedules and
# no term data, so nothing in the ledger can answer "when is each debt actually
# payable?" — the split the deposit prints is a pure consequence of the PCMN
# account a booking landed on years ago: 42 can stay at 0.00 year after year
# while a balance on 17x sits unchanged, never tested against the one-year
# horizon.
#
# The answer is therefore a per-year RECORDED decision with a mandatory basis
# (the no_payroll / loss_deduction pattern): no row = not answered.  It gates
# the XBRL export (`bnb_identification_status` / `write_xbrl`) and is asserted
# by a standing audit check.  The decision is checked against the ledger, not
# used to patch it: what it says falls due within the year must be BOOKED on a
# 42x account (17x → 42x reclassification), and its 1–5 / > 5 split must foot
# to rubric 17 as presented — komptine shows only the balance sheet as filed.
DEBT_MATURITY_SECTION = "debt_maturity"


@dataclass(frozen=True)
class DebtMaturityDecision:
    """The recorded maturity reassessment of one balance-sheet date.

    ``within_one_year`` is the part of the debts originally > 1 year that
    falls due within twelve months (rubric 42 — it must be booked on a 42x
    account); ``one_to_five_years`` / ``over_five_years`` split the remaining
    rubric 17 (the abridged note's 8912 / 8913).  ``current_accounts_reassessed``
    confirms the <= 1-year classification of the shareholder / related-party
    current accounts was tested at that date (repayable on demand, or in
    truth long-term financing that belongs in 17).
    """

    within_one_year: Decimal
    one_to_five_years: Decimal
    over_five_years: Decimal
    current_accounts_reassessed: bool
    basis: str
    recorded_by: str = ""
    recorded_at: str = ""

    def to_dict(self) -> dict:
        return {
            "within_one_year": str(self.within_one_year),
            "one_to_five_years": str(self.one_to_five_years),
            "over_five_years": str(self.over_five_years),
            "current_accounts_reassessed": self.current_accounts_reassessed,
            "basis": self.basis,
            "recorded_by": self.recorded_by,
            "recorded_at": self.recorded_at,
        }


def _money(value, label: str) -> Decimal:
    try:
        amount = Decimal(str(value).strip().replace(",", "."))
    except Exception as exc:
        raise ValueError(f"debt_maturity: {label} is not an amount: {value!r}") from exc
    if amount < ZERO:
        raise ValueError(f"debt_maturity: {label} cannot be negative ({amount})")
    return amount.quantize(Decimal("0.01"))


def load_debt_maturity(conn: Connection, year: int) -> DebtMaturityDecision | None:
    """The recorded maturity decision for ``year``'s balance-sheet date, or None."""
    data = load_filing_data(conn, year, DEBT_MATURITY_SECTION)
    if not data:
        return None
    return DebtMaturityDecision(
        within_one_year=Decimal(data["within_one_year"]),
        one_to_five_years=Decimal(data["one_to_five_years"]),
        over_five_years=Decimal(data["over_five_years"]),
        current_accounts_reassessed=bool(data["current_accounts_reassessed"]),
        basis=data["basis"],
        recorded_by=data.get("recorded_by", ""),
        recorded_at=data.get("recorded_at", ""),
    )


def debt_rubrics_from_rows(rows) -> dict[str, Decimal]:
    """Rubrics 17, 42 and 42/48 from ``(account_code, balance)`` passiva rows.

    Class 17 is rubric 17; 42x is rubric 42 (the part of the > 1-year debts
    falling due within the year); classes 42–48 are rubric 42/48.  Same
    aggregation as the deposit's own PCMN → rubric map, kept here so the audit
    check and the export gate read the SAME figures from a raw balance sheet
    or a frozen snapshot.
    """
    r17 = ZERO
    r42 = ZERO
    r4248 = ZERO
    for code, balance in rows:
        code = str(code)
        amount = Decimal(str(balance))
        if code.startswith("17"):
            r17 += amount
        if code.startswith("42"):
            r42 += amount
        if code[:2] in ("42", "43", "44", "45", "46", "47", "48"):
            r4248 += amount
    return {"17": r17, "42": r42, "42/48": r4248}


def passiva_rows_at_year_end(conn: Connection, year: int) -> list[tuple[str, Decimal]]:
    """``(account_code, balance)`` passiva rows of the balance sheet at ``year``-12-31.

    A closed year reads its CURRENT snapshot (the frozen figures the accounts
    were filed on); an open year computes the balance sheet live.
    """
    row = conn.execute(
        "SELECT balance_sheet_json FROM year_snapshots WHERE year = ? AND superseded_at IS NULL",
        (year,),
    ).fetchone()
    if row is not None:
        bs = json.loads(row["balance_sheet_json"])
        return [(r["account_code"], Decimal(str(r["balance"]))) for r in bs["liabilities_equity"]]
    from komptine.reports import balance_sheet

    live = balance_sheet(conn, exercise_end(conn, year))
    return [(r.account_code, r.balance) for r in live.liabilities_equity]


def debt_rubrics_at_year_end(conn: Connection, year: int) -> dict[str, Decimal]:
    """Rubrics 17 / 42 / 42/48 at ``year``-12-31 (snapshot when closed, else live)."""
    return debt_rubrics_from_rows(passiva_rows_at_year_end(conn, year))


def legacy_capital_apport(rows) -> dict[str, Decimal]:
    """An SRL's apport still booked on a capital account (10x), by account.

    ``rows`` are ``(account_code, balance)`` passiva pairs.  An SRL has no
    capital: the PCMN books its apport on 1109 (disponible) or 1119
    (indisponible) as its statutes say, and a former SPRL's paid-up capital
    became indisponible by law on 1 January 2020 (art. 39 § 2 loi du 23 mars
    2019; CNC 2019/14 books it 100 → 1119) unless the statutes were later
    amended.  A 10x code says neither, so ``_BS_PASSIVA_PCMN_APP`` reads it as
    110 — as komptine's export always read it — and
    ``legacy_apport_missing`` gates an unfiled year until the ledger says which.
    """
    found: dict[str, Decimal] = {}
    for code, balance in rows:
        amount = Decimal(str(balance))
        if str(code).startswith("10") and amount != ZERO:
            found[str(code)] = found.get(str(code), ZERO) + amount
    return found


def legacy_apport_missing(year: int, legacy: dict) -> list[str]:
    """The export-gate entry for an SRL apport still on 10x at ``year``-12-31."""
    if not legacy:
        return []
    accounts = ", ".join(f"{code} = {Decimal(str(b)):.2f}" for code, b in sorted(legacy.items()))
    return [
        M_(
            "apport: {accounts} on a capital account at {date} — an SRL has no capital:"
            " reclassify it to 1109 (available apport) or 1119 (unavailable apport) as the"
            " statutes say; a former SPRL's paid-up capital is unavailable by law since"
            " 1 January 2020 (art. 39 § 2 loi du 23 mars 2019, CNC 2019/14), unless the"
            " statutes were amended",
            fr="apport: {accounts} sur un compte de capital au {date} — une SRL n'a pas "
            "de capital : reclasser vers 1109 (apport disponible) ou 1119 (apport indisponible) "
            "selon les statuts ; le capital libéré d'une ancienne SPRL est indisponible de plein "
            "droit depuis le 1er janvier 2020 (art. 39 § 2 loi du 23 mars 2019, CNC 2019/14), "
            "sauf modification des statuts",
            accounts=accounts,
            date=f"{year}-12-31",
        )
    ]


def apport_rows_at(conn: Connection, as_of_date: str) -> list[tuple[str, Decimal]]:
    """``(account_code, balance)`` of every class 10/11 account at ``as_of_date``.

    Credit-positive, the liabilities-side sign of ``balance_sheet``. Read from
    the live ledger — the books an export prints, never a year-close snapshot
    (a sanctioned closed-year correction moves the ledger and leaves the
    snapshot as it was) — in one query: no derived layer (VAT expansion,
    positions, depreciation) touches a capital or apport account. The export
    (``compute_annual_accounts``) and the readiness check
    (``bnb_identification_status``) both read the apport through here.
    """
    rows = conn.execute(
        "SELECT jel.account_code AS code, "
        f"COALESCE({sql_money_sum('jel.credit')}, 0) "
        f"- COALESCE({sql_money_sum('jel.debit')}, 0) AS bal "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE (jel.account_code LIKE '10%' OR jel.account_code LIKE '11%') "
        "AND je.entry_date <= ? "
        "AND (jel.original_currency IS NULL OR jel.original_currency = 'EUR') "
        "GROUP BY jel.account_code ORDER BY jel.account_code",
        (as_of_date,),
    ).fetchall()
    out: list[tuple[str, Decimal]] = []
    for r in rows:
        balance = Decimal(str(r["bal"])).quantize(Decimal("0.01"))
        if balance != ZERO:
            out.append((r["code"], balance))
    return out


def class_11_off_leaf_warnings(rows, legal_form: str) -> list[str]:
    """An NV's 11x balances that sit in rubric 11 but in neither of its sub-rubrics.

    ``1100/10`` and ``1109/19`` read the PCMN's four leaves only (1100 + 1110,
    1109 + 1119), so a pre-CSA «11 Primes d'émission», a bare 110 / 111 or a
    home-made 1101 is in 11 and nowhere below it: 11 no longer foots. An SRL
    has no such gap — every 11x outside 110x reads as 111.
    """
    if legal_form != "kap":
        return []
    leaves = tuple(_BS_PASSIVA_PCMN["1100/10"] + _BS_PASSIVA_PCMN["1109/19"])
    return [
        M_(
            "Account {code} ({balance}) is in rubric 11 but in neither 1100/10 (1100, 1110) "
            "nor 1109/19 (1109, 1119) — rebook it on one of those before filing",
            code=code,
            balance=balance,
        )
        for code, balance in rows
        if balance != ZERO and str(code).startswith("11") and not str(code).startswith(leaves)
    ]


#: The class-11 rubrics, as class 11 follows the PCMN: a ``prior_override`` derived
#: under an older reading may carry the old split.
_CLASS_11_SPLIT = {"kap": ("1100/10", "1109/19"), "app": ("110", "111")}


def stale_prior_override_warnings(
    conn: Connection, year: int, prior_override: dict | None, legal_form: str
) -> list[str]:
    """Why ``year``'s stored ``prior_override`` no longer says what komptine reads for N-1.

    A stored row outlives the rule that produced it (``design/bnb-xbrl.md``,
    «Derived data outlives the rule»). Rubric 649 must be empty. And a row
    derived by ``ensure_prior_override`` (an imported deposit carries its
    ``source_file`` and is the filed truth) must carry the class-11 split the
    N-1 books give today: one derived before class 11 followed the PCMN put an
    SRL's 110x in 111, and counted an NV's 1109 / 1110 in both 1100/10 and
    1109/19. Never patched cell by cell — re-derive the row.

    The class-11 split is compared with the N-1 books only where re-deriving is
    the answer: never for a BNB-filed year, which keeps the comparatives it was
    deposited with (a re-derivation is refused there), nor when komptine holds no
    entry up to N-1's end — the row then came from outside komptine (the filing of a
    company whose books start in N), and the books would give nothing.
    """
    from komptine.year_close import bnb_filed_calendar_years

    if not prior_override:
        return []
    warnings: list[str] = []
    if Decimal(str(prior_override.get("pnl", {}).get("649", "0"))) != ZERO:
        warnings.append(
            M_(
                "{section} for {year} is STALE: rubric 649 = {amount} — it must always be 0"
                " (the row predates the fold of 649x into 640/8, so the prior"
                " 9901/9903/9904 carry that charge with the wrong sign, and the 649 fact is"
                " dimensionally invalid in the micro model). Re-derive it: {call}.",
                section="prior_override",
                year=year,
                amount=prior_override["pnl"]["649"],
                call=f"ensure_prior_override(conn, {year}, force=True)",
            )
        )
    n1_end = exercise_end(conn, year - 1)
    if (
        "source_file" not in prior_override
        and year not in bnb_filed_calendar_years(conn)
        and conn.execute(
            "SELECT 1 FROM journal_entries WHERE entry_date <= ? LIMIT 1", (n1_end,)
        ).fetchone()
    ):
        pcmn = _BS_PASSIVA_PCMN if legal_form == "kap" else _BS_PASSIVA_PCMN_APP
        rows = apport_rows_at(conn, n1_end)
        stored = prior_override.get("passiva", {})
        drift = []
        for rubric in _CLASS_11_SPLIT[legal_form]:
            if rubric not in stored:
                continue
            now = sum((b for code, b in rows if _under(code, pcmn[rubric])), ZERO)
            was = Decimal(str(stored[rubric] or "0"))
            if abs(was - now) > Decimal("0.01"):
                drift.append(f"{rubric} {was:.2f} → {now:.2f}")
        if drift:
            warnings.append(
                M_(
                    "{section} for {year} is STALE: its class-11 split ({drift}) is not what"
                    " the {prior_year} books give, as class 11 follows the PCMN."
                    " Re-derive it: {call}.",
                    section="prior_override",
                    year=year,
                    drift="; ".join(drift),
                    prior_year=year - 1,
                    call=f"ensure_prior_override(conn, {year}, force=True)",
                )
            )
    return warnings


def _rubrics_from_passiva(passiva) -> dict[str, Decimal]:
    return {k: Decimal(str(passiva.get(k, "0") or "0")) for k in ("17", "42", "42/48")}


@dataclass(frozen=True)
class DebtMaturityStatus:
    """Whether ``year``'s debt maturity has been reassessed and foots to the books.

    ``required`` is True whenever the company carries any debt at the
    balance-sheet date (rubric 17 or 42/48 non-zero) — a debt-free year has
    nothing to reassess.  ``missing`` lists the human-readable gaps, empty when
    the year is answered and consistent.
    """

    year: int
    required: bool
    decision: DebtMaturityDecision | None
    rubric_17: Decimal
    rubric_42: Decimal
    rubric_42_48: Decimal
    missing: list[str]

    def to_dict(self) -> dict:
        return {
            "year": self.year,
            "required": self.required,
            "decision": self.decision.to_dict() if self.decision else None,
            "rubric_17": str(self.rubric_17),
            "rubric_42": str(self.rubric_42),
            "rubric_42_48": str(self.rubric_42_48),
            "missing": list(self.missing),
        }


def debt_maturity_status(
    conn: Connection,
    year: int,
    *,
    passiva=None,
    debts_note: dict | None = None,
) -> DebtMaturityStatus:
    """Readiness of ``year``'s debt-maturity answer.

    ``passiva`` (rubric → amount, as ``compute_annual_accounts`` builds it) saves
    recomputing the balance sheet when the caller already has it; otherwise the
    rubrics come from the snapshot / a live balance sheet.  ``debts_note`` is the
    abridged 6.3 ``debts`` section when the caller has loaded it — its 8912 /
    8913 / (42) must agree with the recorded decision.
    """
    if passiva is not None:
        rubrics = _rubrics_from_passiva(passiva)
    else:
        rubrics = debt_rubrics_at_year_end(conn, year)
    r17, r42, r4248 = rubrics["17"], rubrics["42"], rubrics["42/48"]
    required = r17 != ZERO or r4248 != ZERO
    decision = load_debt_maturity(conn, year)
    missing: list[str] = []
    tol = Decimal("0.01")
    if decision is None:
        if required:
            missing.append(
                M_(
                    "{section}: debt maturity not reassessed at {date} (17 = {r17},"
                    " 42/48 = {r4248}) — record the decision",
                    fr="{section}: échéance des dettes non réexaminée au {date} "
                    "(17 = {r17}, 42/48 = {r4248}) — enregistrer la décision",
                    section="debt_maturity",
                    date=exercise_end(conn, year),
                    r17=f"{r17:.2f}",
                    r4248=f"{r4248:.2f}",
                )
            )
    else:
        split = decision.one_to_five_years + decision.over_five_years
        if abs(split - r17) > tol:
            missing.append(
                M_(
                    "{section}: 1–5 years + > 5 years = {split} ≠ rubric 17 = {r17}"
                    " at {date} — the decision no longer matches the books",
                    fr="{section}: 1–5 ans + > 5 ans = {split} ≠ rubrique 17 = {r17} "
                    "au {date} — la décision ne correspond plus aux livres",
                    section="debt_maturity",
                    split=f"{split:.2f}",
                    r17=f"{r17:.2f}",
                    date=exercise_end(conn, year),
                )
            )
        if abs(decision.within_one_year - r42) > tol:
            missing.append(
                M_(
                    "{section}: falling due within the year = {within} ≠ rubric 42 = {r42}"
                    " — book the reclassification 17x → 42x",
                    fr="{section}: échéant dans l'année = {within} "
                    "≠ rubrique 42 = {r42} — comptabiliser le reclassement 17x → 42x",
                    section="debt_maturity",
                    within=f"{decision.within_one_year:.2f}",
                    r42=f"{r42:.2f}",
                )
            )
        if debts_note and not debts_note.get("sans_objet"):

            def _note(code: str) -> Decimal:
                raw = debts_note.get(code)
                return Decimal(str(raw)) if raw not in (None, "") else ZERO

            n8912 = sum(_note(c) for c in ("8802", "8862", "8892", "8902"))
            n8913 = sum(_note(c) for c in ("8803", "8863", "8893", "8903"))
            if abs(n8912 - decision.one_to_five_years) > tol:
                missing.append(
                    M_(
                        "{section}: 8912 = {note} ≠ decision 1–5 years = {decision}",
                        fr="{section}: 8912 = {note} ≠ décision 1–5 ans = {decision}",
                        section="debts (6.3)",
                        note=f"{n8912:.2f}",
                        decision=f"{decision.one_to_five_years:.2f}",
                    )
                )
            if abs(n8913 - decision.over_five_years) > tol:
                missing.append(
                    M_(
                        "{section}: 8913 = {note} ≠ decision > 5 years = {decision}",
                        fr="{section}: 8913 = {note} ≠ décision > 5 ans = {decision}",
                        section="debts (6.3)",
                        note=f"{n8913:.2f}",
                        decision=f"{decision.over_five_years:.2f}",
                    )
                )
            if abs(_note("(42)") - decision.within_one_year) > tol:
                missing.append(
                    M_(
                        "{section}: (42) = {note} ≠ decision falling due within the year"
                        " = {decision}",
                        fr="{section}: (42) = {note} ≠ décision échéant dans l'année = {decision}",
                        section="debts (6.3)",
                        note=f"{_note('(42)'):.2f}",
                        decision=f"{decision.within_one_year:.2f}",
                    )
                )
    return DebtMaturityStatus(
        year=year,
        required=required,
        decision=decision,
        rubric_17=r17,
        rubric_42=r42,
        rubric_42_48=r4248,
        missing=missing,
    )


def save_debt_maturity(
    conn: Connection,
    year: int,
    *,
    within_one_year,
    one_to_five_years,
    over_five_years,
    current_accounts_reassessed: bool,
    basis: str,
    username: str,
    rubrics: dict[str, Decimal] | None = None,
) -> DebtMaturityDecision:
    """Record the maturity reassessment of ``year``'s balance-sheet date, audited.

    ``basis`` (the written terms, or their absence, behind the split) and
    ``username`` are mandatory; ``current_accounts_reassessed`` must be True —
    the row IS the confirmation.  The split is checked against the books before
    it is stored: ``one_to_five_years + over_five_years`` must equal rubric 17
    and ``within_one_year`` must equal rubric 42 at ``year``-12-31 (``rubrics``
    lets a caller that already computed them skip the balance sheet).  A
    decision that says a debt falls due within the year while it still sits in
    17x is refused: book the 17x → 42x reclassification first, then record.

    Deliberately NOT guarded by ``check_bnb_not_filed``: for a filed year the
    footing check guarantees the row only documents the classification that
    was deposited (it can never contradict its own deposit), and recording it
    is how a filed year's audit finding is answered.
    """
    from komptine.audit import log_audit

    require_corporate(conn)
    who = str(username).strip()
    if not who:
        raise ValueError("debt_maturity requires a username")
    ground = str(basis).strip()
    if not ground:
        raise ValueError(
            "debt_maturity requires a basis (the written terms behind each debt's "
            "maturity, or the statement that none exist)"
        )
    if not current_accounts_reassessed:
        raise ValueError(
            "debt_maturity: the <= 1-year classification of the current accounts must be "
            "confirmed as reassessed at the balance-sheet date"
        )
    within = _money(within_one_year, "within_one_year")
    one_to_five = _money(one_to_five_years, "one_to_five_years")
    over_five = _money(over_five_years, "over_five_years")

    books = rubrics if rubrics is not None else debt_rubrics_at_year_end(conn, year)
    r17 = Decimal(str(books["17"])).quantize(Decimal("0.01"))
    r42 = Decimal(str(books["42"])).quantize(Decimal("0.01"))
    tol = Decimal("0.01")
    if abs(one_to_five + over_five - r17) > tol:
        raise ValueError(
            f"debt_maturity {year}: 1–5 ans ({one_to_five}) + > 5 ans ({over_five}) = "
            f"{one_to_five + over_five} must equal rubric 17 as booked ({r17})"
        )
    if abs(within - r42) > tol:
        raise ValueError(
            f"debt_maturity {year}: the part falling due within the year ({within}) must "
            f"equal rubric 42 as booked ({r42}) — book the 17x → 42x reclassification first"
        )

    previous = load_filing_data(conn, year, DEBT_MATURITY_SECTION)
    now = conn.execute("SELECT datetime('now') AS now").fetchone()["now"]
    decision = DebtMaturityDecision(
        within_one_year=within,
        one_to_five_years=one_to_five,
        over_five_years=over_five,
        current_accounts_reassessed=True,
        basis=ground,
        recorded_by=who,
        recorded_at=now,
    )
    payload = decision.to_dict()
    conn.execute(
        "INSERT INTO bnb_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT (year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, DEBT_MATURITY_SECTION, json.dumps(payload)),
    )
    log_audit(
        conn,
        who,
        "update" if previous else "create",
        "bnb_filing_data",
        f"{year}/{DEBT_MATURITY_SECTION}",
        {"data": {"old": previous, "new": payload}},
    )
    return decision


def clear_debt_maturity(conn: Connection, year: int, *, username: str, reason: str) -> None:
    """Drop ``year``'s maturity decision (back to « not answered »), audited."""
    from komptine.audit import log_audit
    from komptine.exceptions import KomptineError

    require_corporate(conn)
    who = str(username).strip()
    if not who:
        raise ValueError("clear_debt_maturity requires a username")
    why = str(reason).strip()
    if not why:
        raise ValueError("clear_debt_maturity requires a reason")
    previous = load_filing_data(conn, year, DEBT_MATURITY_SECTION)
    if previous is None:
        raise KomptineError(f"no debt_maturity decision recorded for {year}")
    conn.execute(
        "DELETE FROM bnb_filing_data WHERE year = ? AND section_key = ?",
        (year, DEBT_MATURITY_SECTION),
    )
    log_audit(
        conn,
        who,
        "delete",
        "bnb_filing_data",
        f"{year}/{DEBT_MATURITY_SECTION}",
        {"data": {"old": previous, "new": None}, "reason": {"old": None, "new": why}},
    )


# ---------------------------------------------------------------------------
# No deposit due — a partnership's recorded yearly decision (art. 3:9 CSA)
# ---------------------------------------------------------------------------
#
# The deposit of the annual accounts does not apply to a small company that is a
# société en nom collectif or a société en commandite (art. 3:9, 1° CSA), nor to
# one whose partners with unlimited liability are all natural persons (2°).  Such
# a company still draws up its accounts every year and has them approved by its
# partners (art. 3:1 § 1).  Neither limb can be read from the books: it is a
# per-year RECORDED decision with a mandatory basis (the debt_maturity pattern),
# no row = not answered.  With it, stage 1 of ``annual_filings`` records the
# partners' approval instead of a deposit (``year_close.mark_bnb_filed``), so
# every guard keyed on that stage protects the year as it protects a deposited
# one.  See ``design/partnerships.md``.
NO_DEPOSIT_SECTION = "no_deposit"
#: Which limb of art. 3:9 CSA applies: 1° a small company, 2° every partner with
#: unlimited liability is a natural person.
NO_DEPOSIT_GROUNDS = ("small", "natural_persons")
_NO_DEPOSIT_LIMB = {"small": "1°", "natural_persons": "2°"}


@dataclass(frozen=True)
class NoDepositDecision:
    """The recorded « no deposit due » decision of one exercise (art. 3:9 CSA)."""

    ground: str
    basis: str
    recorded_by: str = ""
    recorded_at: str = ""

    @property
    def limb(self) -> str:
        """The limb of art. 3:9 CSA the decision rests on: ``1°`` or ``2°``."""
        return _NO_DEPOSIT_LIMB[self.ground]

    def to_dict(self) -> dict:
        return {
            "ground": self.ground,
            "basis": self.basis,
            "recorded_by": self.recorded_by,
            "recorded_at": self.recorded_at,
        }


def load_no_deposit(conn: Connection, year: int) -> NoDepositDecision | None:
    """The « no deposit due » decision recorded for ``year``, or None (not answered)."""
    data = load_filing_data(conn, year, NO_DEPOSIT_SECTION)
    if not data:
        return None
    return NoDepositDecision(
        ground=data["ground"],
        basis=data["basis"],
        recorded_by=data["recorded_by"],
        recorded_at=data["recorded_at"],
    )


def no_deposit_contradiction(conn: Connection, year: int, ground: str) -> str | None:
    """Why ``ground`` cannot hold for ``year`` given another record, or None.

    Art. 3:9 CSA is for an SNC/VOF or an SComm/CommV: the company's form must be
    one, and so must the form the year's own identification names (it is the
    year's, and may differ from the company's of today).  Limb 1° rests on the
    company being small (art. 1:24 CSA), the size test the year's
    ``small_company`` decision records: the two cannot disagree.

    Each of these records stays open after the decision, the size decision even
    after stage 1: the decision's writer, **both** filing stages
    (``year_close.mark_bnb_filed`` / ``mark_biztax_filed``) and the doctor read
    this again.
    """
    if not _is_partnership(conn):
        return (
            "the company is not recorded as an SNC/VOF or an SComm/CommV: art. 3:9 CSA does"
            " not apply"
        )
    named = (load_identification(conn, year) or {}).get("legal_form")
    form = _LEGAL_FORMS_BY_CODE.get(legal_form_code(named) or "") if named else None
    if form is not None and not form.partnership:
        return (
            f"the identification of {year} names the company a {form.fr}/{form.nl}, and art."
            " 3:9 CSA is for an SNC/VOF or an SComm/CommV (komptine bnb identity set --year"
            f" {year} --legal-form … when the year's form is wrong)"
        )
    if ground != "small":
        return None
    from komptine.biztax import load_small_company

    if load_small_company(conn, year) is False:
        return (
            f"the small-company decision of {year} (art. 1:24 CSA) says the company is not"
            " small: art. 3:9, 1° CSA cannot be the ground"
        )
    return None


def _refuse_once_stage_one(conn: Connection, year: int) -> None:
    from komptine.exceptions import KomptineError
    from komptine.year_close import is_bnb_filed

    if is_bnb_filed(conn, year):
        raise KomptineError(
            f"the annual accounts of {year} are already recorded as approved or filed —"
            " withdraw that first"
        )


def save_no_deposit(
    conn: Connection, year: int, *, ground: str, basis: str, username: str
) -> NoDepositDecision:
    """Record that ``year``'s annual accounts owe no deposit (art. 3:9 CSA), audited.

    ``ground`` names the limb (:data:`NO_DEPOSIT_GROUNDS`); ``basis`` says what it
    rests on (the size figures, or who the partners with unlimited liability are)
    and ``username`` who decides — all mandatory.  Refused for a company that is
    not recorded as a partnership (``company.is_partnership``), for a stub year of
    a longer exercise (the decision is the exercise's, on its end year), when the
    year's identification names another form or its small-company decision
    contradicts limb 1° (:func:`no_deposit_contradiction`), and once stage 1 of
    the year is recorded.  The caller commits.
    """
    from komptine.audit import log_audit
    from komptine.biztax import exercise_for_year
    from komptine.company import is_partnership

    require_corporate(conn)
    who = str(username).strip()
    if not who:
        raise ValidationError("no_deposit requires a username")
    reason = str(basis).strip()
    if not reason:
        raise ValidationError(
            "no_deposit requires a basis: what shows the company is small, or that every"
            " partner with unlimited liability is a natural person"
        )
    if ground not in NO_DEPOSIT_GROUNDS:
        raise ValidationError(
            f"no_deposit ground {ground!r}: 'small' (art. 3:9, 1° CSA) or 'natural_persons'"
            " (art. 3:9, 2° CSA)"
        )
    if not is_partnership(conn):
        raise ValidationError(
            "art. 3:9 CSA is for an SNC/VOF or an SComm/CommV: record the company's legal"
            " form first (komptine company set --legal-form SComm)"
        )
    exercise = exercise_for_year(conn, year)
    if exercise[-1] != year:
        raise ValidationError(
            f"{year} is a stub year of the exercise {exercise[0]}–{exercise[-1]}: record the"
            f" decision on {exercise[-1]}"
        )
    contradiction = no_deposit_contradiction(conn, year, ground)
    if contradiction:
        raise ValidationError(contradiction)
    _refuse_once_stage_one(conn, year)

    previous = load_filing_data(conn, year, NO_DEPOSIT_SECTION)
    now = conn.execute("SELECT datetime('now') AS now").fetchone()["now"]
    decision = NoDepositDecision(ground=ground, basis=reason, recorded_by=who, recorded_at=now)
    payload = decision.to_dict()
    conn.execute(
        "INSERT INTO bnb_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT (year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, NO_DEPOSIT_SECTION, json.dumps(payload)),
    )
    log_audit(
        conn,
        who,
        "update" if previous else "create",
        "bnb_filing_data",
        f"{year}/{NO_DEPOSIT_SECTION}",
        {"data": {"old": previous, "new": payload}},
    )
    return decision


def clear_no_deposit(conn: Connection, year: int, *, username: str, reason: str) -> None:
    """Drop ``year``'s « no deposit due » decision (back to « not answered »), audited.

    Refused once stage 1 of the year is recorded: the approval rests on it.
    """
    from komptine.audit import log_audit
    from komptine.exceptions import KomptineError

    require_corporate(conn)
    who = str(username).strip()
    if not who:
        raise ValidationError("clear_no_deposit requires a username")
    why = str(reason).strip()
    if not why:
        raise ValidationError("clear_no_deposit requires a reason")
    previous = load_filing_data(conn, year, NO_DEPOSIT_SECTION)
    if previous is None:
        raise KomptineError(f"no « no deposit » decision recorded for {year}")
    _refuse_once_stage_one(conn, year)
    conn.execute(
        "DELETE FROM bnb_filing_data WHERE year = ? AND section_key = ?",
        (year, NO_DEPOSIT_SECTION),
    )
    log_audit(
        conn,
        who,
        "delete",
        "bnb_filing_data",
        f"{year}/{NO_DEPOSIT_SECTION}",
        {"data": {"old": previous, "new": None}, "reason": {"old": None, "new": why}},
    )


# ---------------------------------------------------------------------------
# Identification completeness + carry-forward auto-fill
# ---------------------------------------------------------------------------
#
# An incomplete identification section (empty street / street number / postal
# code / city / court / deposit date, or a director missing rue/numéro) makes
# ``write_xbrl`` emit an iXBRL that Arelle rejects — the empty-string fields are
# simply omitted, so the mandatory identification facts never appear.  The guard
# below turns that silent gap into a loud ``ValidationError`` (write_xbrl) or a
# structured status report (bnb_identification_status).  The carry-forward
# loaders let the identity be entered once and inherited by every later year, so
# per-year data entry drops to just the annual AG approval date.

# Fields required on the ``identification`` section for a valid deposit.  These
# are exactly the identification facts Arelle checks: company street name,
# street number, postal code, city, country, the court where the last deed was
# deposited, the deposit date of that deed, and the AG approval date.
REQUIRED_IDENTIFICATION_FIELDS = [
    "street",
    "street_number",
    "postal_code",
    "city",
    "country",
    "court",
    "deposit_date",
    "approval_date",
]

# Fields required per director (section 2.1) for a valid deposit — each director
# needs a name and a full postal address (Arelle rejects a director whose rue /
# numéro / code postal / pays is missing).  ``last_name`` alone is what
# write_xbrl keys the director on, but the address facts are mandatory too.
REQUIRED_DIRECTOR_FIELDS = [
    "first_name",
    "last_name",
    "street",
    "street_number",
    "postal_code",
    "country",
]


@dataclass(frozen=True)
class IdentificationStatus:
    """Result of ``bnb_identification_status`` — whether a year is depositable.

    ``missing`` carries human-readable field references, e.g.
    ``"identification.court"``, ``"director #2: postal_code"``,
    ``"prior_override (année N-1)"``.  ``company_info_ok`` is broken out so the
    caller can distinguish a company-master gap (fix once, globally) from a
    per-year identification gap.  ``warnings`` are what the deposit would get
    wrong without blocking it — a class-11 balance outside its sub-rubrics, a
    stale ``prior_override`` — and never make the year incomplete.
    """

    year: int
    is_complete: bool
    missing: list[str]
    company_info_ok: bool
    warnings: list[str] = _dataclass_field(default_factory=list)
    #: The year's « no deposit due » decision (art. 3:9 CSA), when one is recorded:
    #: ``missing`` then lists what a voluntary deposit would still need.
    no_deposit: dict | None = None


def load_identification(conn: Connection, year: int) -> dict | None:
    """The ``identification`` section for ``year``, or the most recent prior year's.

    A carried identification counts as present: the stable BNB identity (address,
    court, deposit date) is inherited by a year with no section of its own.  The
    one exception is ``approval_date`` (the AG approval date), which is genuinely
    annual and is **stripped from the carried copy** so the guard flags it for
    re-entry every year — a carried identity is never mistaken for a complete one.
    ``bnb_identity.seed_identification_from_prior`` (which uses this loader)
    therefore also materialises the copy without ``approval_date``.

    Years that HAVE their own section are unaffected (the fallback never fires).
    """
    own = load_filing_data(conn, year, "identification")
    if own is not None:
        return own
    y = year - 1
    while y >= year - 25:
        prior = load_filing_data(conn, y, "identification")
        if prior is not None:
            return {k: v for k, v in prior.items() if k != "approval_date"}
        y -= 1
    return None


def load_directors(conn: Connection, year: int) -> dict | None:
    """The ``2.1`` (directors) section for ``year``, or the most recent prior year's.

    Same carry-forward semantics as ``load_identification``: a year without its
    own directors section inherits the last filed one — without the directors whose
    mandate (``start``/``end``) does not cover the year's exercise: a mandate that
    ended is never carried into a year it does not cover.  A BNB-filed year keeps
    the list it was deposited with.  Years with their own section are unaffected.
    """
    own = load_filing_data(conn, year, "2.1")
    if own is not None:
        return own
    y = year - 1
    while y >= year - 25:
        prior = load_filing_data(conn, y, "2.1")
        if prior is not None:
            return _directors_as_inherited(conn, year, prior)
        y -= 1
    return None


def exercise_window(conn: Connection, year: int) -> tuple[str, str]:
    """First and last day of the exercise ``year`` belongs to (the year-group model)."""
    from komptine.biztax import exercise_for_year

    exercise = exercise_for_year(conn, year)
    return exercise_start(conn, exercise[0]), exercise_end(conn, exercise[-1])


def mandate_covers(director: dict, start: str, end: str) -> bool:
    """Whether a director's mandate overlaps ``start``–``end`` (open-ended without dates)."""
    ended_before = bool(director.get("end")) and director["end"] < start
    starts_after = bool(director.get("start")) and director["start"] > end
    return not (ended_before or starts_after)


def _directors_as_inherited(conn: Connection, year: int, section: dict) -> dict:
    from komptine.year_close import is_bnb_filed

    if section.get("sans_objet") or is_bnb_filed(conn, year):
        return section
    start, end = exercise_window(conn, year)
    listed = section.get("directors", [])
    kept = [d for d in listed if mandate_covers(d, start, end)]
    return section if len(kept) == len(listed) else {**section, "directors": kept}


def _company_info_kv(conn: Connection) -> dict[str, str]:
    try:
        rows = conn.execute("SELECT key, value FROM company_info").fetchall()
    except Exception:
        return {}
    return {r[0]: r[1] for r in rows}


def _enterprise_number_from_ci(ci: dict[str, str]) -> str:
    enterprise_number = ci.get("enterprise_number", "") or ""
    if not enterprise_number:
        vat = ci.get("vat_number", "") or ""
        if vat.startswith("BE"):
            enterprise_number = vat[2:].replace(".", "")
    return enterprise_number


def _identification_missing(ident: dict | None) -> list[str]:
    missing: list[str] = []
    ident = ident or {}
    for field in REQUIRED_IDENTIFICATION_FIELDS:
        if not str(ident.get(field, "") or "").strip():
            missing.append(f"identification.{field}")
    return missing


def _directors_missing(directors_section: dict | None) -> list[str]:
    missing: list[str] = []
    directors: list[dict] = []
    if directors_section and not directors_section.get("sans_objet"):
        directors = directors_section.get("directors", []) or []
    if not directors:
        missing.append(
            M_(
                "{section}: at least one director required",
                fr="{section}: au moins un administrateur requis",
                section="directors",
            )
        )
        return missing
    for idx, director in enumerate(directors, start=1):
        for field in REQUIRED_DIRECTOR_FIELDS:
            if not str(director.get(field, "") or "").strip():
                missing.append(f"director #{idx}: {field}")
    return missing


def default_fy_start(conn: Connection, year: int) -> str | None:
    """The filing-period start for ``year`` when the caller gave no ``fy_start``.

    A merged long first exercise (``company_info.pnl_year_groups``) is ONE
    filing on its END year, and the window opens on the exercise's **first
    January** — the rule the P&L dashboard and the BizTax
    XBRL already apply.  Never the constitution date: komptine's read-time
    layers (positions, accrual VAT) are **year-granular**, so a window
    opening mid-year silently drops part of the first year's derived P&L
    (the invariant behind ``_validate_export_window``) and the
    export stops tying to the balance sheet and the P&L page — on a long first
    exercise, a constitution-date window would lose part of the first year's
    position layer, overstating the result and understating the 450 tax
    provision by the same.  A plain single-year exercise returns None (the caller's
    ``{year}-01-01`` default).  Raises ``ValueError`` for a stub year: its
    annual accounts are filed on the exercise's end year, never on their own.
    """
    from komptine.biztax import exercise_for_year

    exercise = exercise_for_year(conn, year)
    if exercise[-1] != year:
        raise ValueError(
            f"{year} est une année-tronçon de l'exercice {exercise[0]}–{exercise[-1]} — "
            f"les comptes annuels se déposent sur {exercise[-1]}"
        )
    if len(exercise) == 1:
        return None
    return exercise_start(conn, exercise[0])


def _is_first_exercise(conn: Connection, year: int, fy_start: str) -> bool:
    """Whether the exercise ``fy_start`` → ``year``-12-31 is the company's first.

    A merged long first exercise opens in an earlier calendar year; a first exercise
    of one calendar year or less holds the company's constitution date
    (``biztax.load_constitution_date``). Neither has a previous exercise: no N-1
    column, no comparatives to import or derive.
    """
    if load_closing(conn).year_of(fy_start) < year:
        return True
    from komptine.biztax import load_constitution_date

    constitution = load_constitution_date(conn)
    return constitution is not None and fy_start <= constitution <= exercise_end(conn, year)


def _declared_exercise_start(conn: Connection, start: str, end_year: int) -> str:
    """The DECLARED start date of the exercise ``start`` → ``end_year``-12-31.

    The declared dates are the legal ones: a first exercise starts at the
    **constitution date**, not on a January 1st predating the company's
    existence (an exercise cannot begin before the constitutive act) — a merged
    long first exercise as one of a single year.  Purely declaration metadata —
    every computation keeps the Jan-1 window (the read-time layers are
    year-granular), and with no journal entries before the
    constitution the figures are identical by construction.
    """
    from komptine.biztax import load_constitution_date

    constitution = load_constitution_date(conn)
    if constitution and start < constitution <= exercise_end(conn, end_year):
        return constitution
    return start


def bnb_identification_status(
    conn: Connection,
    year: int,
    *,
    schema: str = "abridged",
    legal_form: str = "kap",
    fy_start: str | None = None,
    passiva=None,
    legacy_apport: dict | None = None,
) -> IdentificationStatus:
    """Whether ``year``'s annual accounts carry a complete filing identity.

    Checks, using the carry-forward-aware loaders (a carried identity counts as
    present):

    * ``company_info`` — name, a derivable enterprise number (from
      ``enterprise_number`` or a ``BE…`` ``vat_number``);
    * the ``identification`` section — every ``REQUIRED_IDENTIFICATION_FIELDS``
      non-empty;
    * section ``2.1`` — at least one director, each with every
      ``REQUIRED_DIRECTOR_FIELDS`` non-empty;
    * for a non-first fiscal year, that a ``prior_override`` exists for ``year``
      (the N-1 figures the deposit needs; ledger-derived N-1 is also acceptable,
      so this is only flagged when no override is present).

    * the **debt-maturity decision** — for a year that carries
      any debt and is not yet BNB-filed, a recorded ``debt_maturity`` row that
      foots to rubrics 17 / 42 (``debt_maturity_status``).  A filed year is
      exempt: its deposit is what it is, and regenerating it must stay possible.

    * for an SRL (``legal_form`` ``app``), gated and exempted the same way: no
      apport left on a capital account 10x at the year-end
      (``legacy_capital_apport``), read from the live ledger through
      ``apport_rows_at`` exactly as the export reads it — never from the
      year-close snapshot, which a sanctioned closed-year correction leaves
      behind.

    ``warnings`` (unfiled years only, never blocking): an NV's class-11 balance
    outside 1100/10 and 1109/19 (``class_11_off_leaf_warnings``) and a stale
    ``prior_override`` (``stale_prior_override_warnings``) — the warnings
    ``compute_annual_accounts`` also lists, shown where the export is decided.

    ``schema`` is accepted for signature parity with ``compute_annual_accounts``
    — the required-field set is identical across the micro/abridged models.
    ``fy_start`` (ISO date) marks an extended first fiscal year so the
    prior_override requirement is skipped; when None it is derived from the
    year-group model (``default_fy_start``).  ``passiva`` (rubric → amount) and
    ``legacy_apport`` (as ``compute_annual_accounts`` returns them) save
    recomputing them when the caller already has them.
    """
    require_corporate(conn)
    if fy_start is None:
        fy_start = default_fy_start(conn, year)
    missing: list[str] = []

    # company_info
    ci = _company_info_kv(conn)
    company_info_ok = True
    if not (ci.get("name") or "").strip():
        missing.append("company_info.name")
        company_info_ok = False
    if not _enterprise_number_from_ci(ci).strip():
        missing.append(
            M_(
                "{field} (or {alternative})",
                fr="{field} (ou {alternative})",
                field="company_info.enterprise_number",
                alternative="vat_number BE…",
            )
        )
        company_info_ok = False

    # identification (carry-forward-aware)
    missing.extend(_identification_missing(load_identification(conn, year)))

    # directors (carry-forward-aware)
    missing.extend(_directors_missing(load_directors(conn, year)))

    # prior figures (only for a non-first fiscal year)
    if fy_start is None:
        fy_start = exercise_start(conn, year)
    first_fiscal_year = _is_first_exercise(conn, year, fy_start)
    from komptine.year_close import is_bnb_filed

    prior_override = None if first_fiscal_year else load_filing_data(conn, year, "prior_override")
    if not first_fiscal_year and prior_override is None:
        missing.append(
            M_("{section} (year N-1)", fr="{section} (année N-1)", section="prior_override")
        )
    elif not first_fiscal_year and "source_file" in prior_override and not is_bnb_filed(conn, year):
        social = load_filing_data(conn, year, "social")
        missing.extend(
            M_(
                "{section} (year N-1): {gap}",
                fr="{section} (année N-1): {gap}",
                section="prior_override",
                gap=gap,
            )
            for gap in prior_override_gaps(
                prior_override,
                schema=schema,
                social_balance=bool(social) and not social.get("sans_objet"),
            )
        )

    # debt maturity — a recorded answer — and an SRL's apport on
    # 10x: both gated only while unfiled.
    warnings: list[str] = []
    if not is_bnb_filed(conn, year):
        missing.extend(
            debt_maturity_status(
                conn,
                year,
                passiva=passiva,
                debts_note=load_filing_data(conn, year, "debts"),
            ).missing
        )
        apport_rows = apport_rows_at(conn, exercise_end(conn, year))
        if legal_form == "app" and not _is_partnership(conn):
            if legacy_apport is None:
                legacy_apport = legacy_capital_apport(apport_rows)
            missing.extend(legacy_apport_missing(year, legacy_apport))
        warnings.extend(class_11_off_leaf_warnings(apport_rows, legal_form))
        warnings.extend(stale_prior_override_warnings(conn, year, prior_override, legal_form))

    no_deposit = load_no_deposit(conn, year)
    return IdentificationStatus(
        year=year,
        is_complete=not missing,
        missing=missing,
        company_info_ok=company_info_ok,
        warnings=warnings,
        no_deposit=(
            None if no_deposit is None else {**no_deposit.to_dict(), "limb": no_deposit.limb}
        ),
    )


#: The filed sections, beyond the balance sheet and the income statement, that the
#: next deposit prints again as its N-1 column — what an imported prior_override
#: must carry for that column to be the filing's.
_COMPARATIVE_SECTION_LABELS: dict[str, str] = {
    "approp": M_("appropriation (section 5)"),
    "csa": M_("CSA note"),
    "results": M_("results note (6.4)"),
    "social": M_("social balance"),
}


def prior_override_gaps(prior_override: dict, *, schema: str, social_balance: bool) -> list[str]:
    """What keeps an IMPORTED N-1 column from being the filing's — [] when nothing does.

    ``bnb_import`` records the filing's whole column N; comparatives
    read from the older pfs format (balance sheet and income
    statement only) lack sections the deposit would otherwise re-derive — the
    appropriation's 14P as 14 - 9905 with no allocation, the notes from nothing.
    ``schema`` is the deposit's (the 6.4 results note is abridged only);
    ``social_balance`` whether the deposit carries a social balance.
    """
    needed = ["approp", "csa"]
    if schema == "abridged":
        needed.append("results")
    if social_balance:
        needed.append("social")
    absent = [_COMPARATIVE_SECTION_LABELS[s] for s in needed if s not in prior_override]
    if not absent:
        return []
    source = prior_override["source_file"]
    return [
        M_(
            "{source} was imported without the filed {sections}: import it again with"
            " `{command}` (the current CBSO format; an old pfs file gives the balance sheet"
            " and the income statement only)",
            source=source,
            sections=join_messages(", ", absent),
            command=f"komptine bnb import-prior {source} --replace",
        )
    ]


def ensure_prior_override(
    conn: Connection,
    year: int,
    *,
    schema: str = "abridged",
    legal_form: str = "kap",
    fy_start: str | None = None,
    force: bool = False,
) -> dict:
    """Ensure ``year`` has a ``prior_override`` (its N-1 figures), deriving if absent.

    No-op for a first fiscal year (there is no prior year) and when a
    ``prior_override`` already exists.  Otherwise computes N-1's annual accounts
    and saves ``{assets, passiva, pnl}`` as ``year``'s ``prior_override``.

    ``force=True`` re-derives even when a row is present — needed when a stored
    row PREDATES a rubric-mapping change and is therefore stale as a whole (a
    row from before 649x folded into 640/8: the charge was added into
    9901/9903/9904 with the wrong sign, and the 649 fact is dimensionally
    invalid in the micro model).  Such a row cannot be patched cell-by-cell — the column has to be
    recomputed from N-1.

    Guard: if N-1 has not been BNB-filed, the derivation still proceeds but a
    warning is returned — the prior figures are provisional until N-1 is filed.

    Returns ``{"action": ..., "warnings": [...]}`` where ``action`` is
    ``"first_fiscal_year"``, ``"already_present"``, or ``"derived"``.
    """
    from komptine.year_close import is_bnb_filed

    require_corporate(conn)
    warnings: list[str] = []
    if fy_start is None:
        fy_start = default_fy_start(conn, year)
    if fy_start is None:
        fy_start = exercise_start(conn, year)
    if _is_first_exercise(conn, year, fy_start):
        return {"action": "first_fiscal_year", "warnings": warnings}
    if not force and load_filing_data(conn, year, "prior_override") is not None:
        return {"action": "already_present", "warnings": warnings}

    prior_year = year - 1
    if not is_bnb_filed(conn, prior_year):
        warnings.append(
            f"prior_override derived from {prior_year}, which is not BNB-filed — "
            f"the N-1 figures are provisional until {prior_year} is filed"
        )
    prior_aa = compute_annual_accounts(conn, prior_year, schema=schema, legal_form=legal_form)
    prior_override = {
        "assets": prior_aa["sections"]["3.1"],
        "passiva": prior_aa["sections"]["3.2"],
        "pnl": prior_aa["sections"]["4"],
    }
    save_filing_data(conn, year, "prior_override", prior_override)
    return {"action": "derived", "warnings": warnings}


# ---------------------------------------------------------------------------
# PCMN → rubric aggregation
# ---------------------------------------------------------------------------


def _under(code: str, prefixes: list[str]) -> bool:
    """Whether ``code`` falls under a rubric's ``prefixes``.

    A plain entry takes every code it prefixes; an entry ``!p`` leaves out the
    codes under ``p`` — an SRL's rubric 111 is every 11x but the 110x of 110.
    """
    if any(code.startswith(p[1:]) for p in prefixes if p.startswith("!")):
        return False
    return any(code.startswith(p) for p in prefixes if not p.startswith("!"))


#: The FINANCIAL non-recurring accounts of the legal chart (annex 1 of the royal decree
#: of 21 October 2018), by class: 661 write-downs on financial fixed assets, 6621
#: provisions for financial risks, 6631 losses on disposal of financial fixed assets, 668
#: other financial charges, 6691; 761, 7621, 7631 and 769 on the income side. Every other
#: account of 66 or 76 is operating (66A, 76A).
_NON_RECURRING_FINANCIAL: dict[str, tuple[str, ...]] = {
    "66": ("661", "6621", "6631", "668", "6691"),
    "76": ("761", "7621", "7631", "769"),
}


def _non_recurring_split(
    amounts: dict[str, Decimal], cls: str, *, legal_chart: bool = True
) -> tuple[Decimal, Decimal]:
    """``(operating, financial)`` of the class-66 or class-76 accounts in ``amounts``.

    ``legal_chart=False`` is the split of an exercise deposited before the legal chart
    was followed: 6x0-6x4 operating, 6x5 financial, the rest in neither. Such an exercise
    keeps the rubrics it was deposited with.
    """
    if not legal_chart:
        operating = tuple(f"{cls}{digit}" for digit in "01234")
        return (
            sum((v for c, v in amounts.items() if c.startswith(operating)), ZERO),
            sum((v for c, v in amounts.items() if c.startswith(f"{cls}5")), ZERO),
        )
    financial = _NON_RECURRING_FINANCIAL[cls]
    return (
        sum(
            (v for c, v in amounts.items() if c.startswith(cls) and not c.startswith(financial)),
            ZERO,
        ),
        sum((v for c, v in amounts.items() if c.startswith(financial)), ZERO),
    )


def _compute_pnl_rubrics(tb_rows: list, *, legal_chart: bool = True) -> dict[str, Decimal]:
    """Compute P&L rubrics from trial balance rows (class 6/7)."""
    acct_balances: dict[str, Decimal] = {}
    for row in tb_rows:
        code = row.account_code
        if code.startswith("6") or code.startswith("7"):
            net = row.closing_debit - row.closing_credit
            acct_balances[code] = net

    def _sum_prefix(*prefixes: str) -> Decimal:
        total = ZERO
        for code, bal in acct_balances.items():
            for p in prefixes:
                if code.startswith(p):
                    total += bal
                    break
        return total

    r: dict[str, Decimal] = {}

    # Direct account aggregations (expenses are debit-normal = positive)
    r["70"] = -_sum_prefix("70")
    r["60/61"] = _sum_prefix("60", "61")
    r["62"] = _sum_prefix("62")
    r["630"] = _sum_prefix("630")
    r["631/4"] = _sum_prefix("631", "632", "633", "634")
    r["635/8"] = _sum_prefix("635", "636", "637", "638")
    # Rubric 649 is "Charges d'exploitation portées à l'actif au titre de
    # restructuration (−)" — a CONTRA-expense the 9901 chain adds back.  The
    # komptine charts use 649x for ordinary sundry charges and donations (e.g.
    # 649/6490/6491), which belong in 640/8; mapping them to rubric 649 would both
    # declare them as capitalised restructuring costs and DOUBLE them into
    # the result (added back instead of subtracted).
    # 64x therefore folds into 640/8 whole, and rubric 649 stays empty until a
    # genuine capitalisation account exists (it would need its own mapping).
    r["640/8"] = _sum_prefix("64")
    r["649"] = ZERO
    r["66A"], r["66B"] = _non_recurring_split(acct_balances, "66", legal_chart=legal_chart)
    income = _non_recurring_split(acct_balances, "76", legal_chart=legal_chart)
    r["76A"], r["76B"] = -income[0], -income[1]
    r["75"] = -_sum_prefix("75")
    r["753"] = -_sum_prefix("753")
    r["65"] = _sum_prefix("65")
    r["780"] = -_sum_prefix("780")
    r["680"] = _sum_prefix("680")
    r["789"] = -_sum_prefix("789")
    r["689"] = _sum_prefix("689")

    # Computed totals.
    #
    # 76A (produits d'exploitation non récurrents) is a "**Dont:**" sub-line OF
    # 9900 in the model — «Marge brute … 9900 / Dont: produits d'exploitation
    # non récurrents … 76A» — i.e. a DISCLOSURE of how much of the gross margin
    # is non-recurring, already inside it.  The 76x accounts must therefore be in
    # 9900: leaving them out understates the gross margin and the result and
    # breaks the invariant 9904 == 9905 (9904 − 9905 would equal −76A, failing
    # the LEGAL assertion va_04.00.0_0012).
    #
    # ⛔ It must NOT be added to 9901 instead: the BNB's own legal formula is
    # `9901 = 9900 - 62 - 630 - 631/4 - 635/8 - 640/8 - 649 - 66A`
    # (va_04.00.0_0004) with no 76A term, because 9900 already carries it —
    # adding it there double-counts and simply trades one blocking assertion
    # for another (a filing then fails 0004 instead of 0012).
    r["9900"] = (
        r["70"]
        - r["60/61"]
        + (-_sum_prefix("71"))
        + (-_sum_prefix("72"))
        + (-_sum_prefix("74"))
        + r["76A"]
    )
    r["9901"] = (
        r["9900"] - r["62"] - r["630"] - r["631/4"] - r["635/8"] - r["640/8"] + r["649"] - r["66A"]
    )
    r["75/76B"] = r["75"] + r["76B"]
    r["65/66B"] = r["65"] + r["66B"]
    r["9903"] = r["9901"] + r["75/76B"] - r["65/66B"]
    r["67/77"] = _sum_prefix("67") - (-_sum_prefix("77"))
    r["9904"] = r["9903"] + r["780"] - r["680"] - r["67/77"]
    r["9905"] = r["9904"] + r["789"] - r["689"]

    return r


def _opening_14_stated_at(conn, after: str, through: str) -> Decimal:
    """Retained result (14*) an opening entry states for the *prior* closing.

    A ledger whose books open this fiscal year carries its opening in an OUV
    entry dated the first day of the year.  That entry *states* the position at
    the year boundary, so it is the authoritative "14 at the end of the prior
    year" even though its date falls outside the prior year's window — which is
    exactly why the prior-year trial balance (strictly windowed) does not
    show it.  Only consulted when that trial balance came
    back empty, so a ledger with real prior-year rows can never double-count.
    """
    row = conn.execute(
        f"SELECT COALESCE({sql_money_sum('jel.credit', minus='jel.debit')}, 0) AS bal "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE je.journal_code = 'OUV' AND jel.account_code LIKE '14%' "
        "AND je.entry_date > ? AND je.entry_date <= ?",
        (after, through),
    ).fetchone()
    return Decimal(str(row["bal"])).quantize(Decimal("0.01"))


def _books_14_at_opening(conn, fy_start: str) -> Decimal:
    """The retained result (14*) the books carry when the year starting ``fy_start``
    opens: every entry dated before that day, and the opening entry (OUV) on it.

    What the rubric 14 of imported comparatives is compared with. A movement of last
    year booked in komptine — the December lines of the year's first statement — leaves
    the 14x accounts as they are, so a correct opening never reads as 14 = 0; an
    opening whose 14x state another amount still differs.
    """
    rows = conn.execute(
        "SELECT jel.debit, jel.credit FROM journal_entry_lines jel"
        " JOIN journal_entries je ON je.id = jel.entry_id"
        " WHERE jel.account_code LIKE '14%'"
        " AND (je.entry_date < ? OR (je.journal_code = 'OUV' AND je.entry_date = ?))",
        (fy_start, fy_start),
    ).fetchall()
    total = sum((Decimal(str(r["credit"])) - Decimal(str(r["debit"])) for r in rows), ZERO)
    return total.quantize(Decimal("0.01"))


def _compute_approp_rubrics(
    pnl: dict[str, Decimal],
    tb_rows_current: list,
    tb_rows_prior: list,
    prior_14_override: Decimal | None = None,
) -> dict[str, Decimal]:
    """Compute appropriation section from P&L result and trial balance."""
    r: dict[str, Decimal] = {}

    r["(9905)"] = pnl.get("9905", ZERO)

    if prior_14_override is not None:
        r["14P"] = prior_14_override
    else:
        prior_14 = ZERO
        for row in tb_rows_prior:
            if row.account_code.startswith("14"):
                prior_14 += row.closing_credit - row.closing_debit
        r["14P"] = prior_14

    r["9906"] = r["(9905)"] + r["14P"]

    # Direct account balances from current year TB
    acct_bal: dict[str, Decimal] = {}
    for row in tb_rows_current:
        code = row.account_code
        if code.startswith("69") or code.startswith("79"):
            acct_bal[code] = row.closing_debit - row.closing_credit

    def _bal(*prefixes: str) -> Decimal:
        total = ZERO
        for code, bal in acct_bal.items():
            for p in prefixes:
                if code.startswith(p):
                    total += bal
                    break
        return total

    r["791"] = -_bal("791")
    r["792"] = -_bal("792")
    r["791/2"] = r["791"] + r["792"]
    r["691"] = _bal("691")
    r["6920"] = _bal("6920")
    # Every other 692 posting is a dotation to the other reserves — 692
    # itself as much as 6921: the rubric reads the whole 692 prefix, so a
    # posting on the parent never drops out of section 5.
    r["6921"] = _bal("692") - r["6920"]
    r["691/2"] = r["691"] + r["6920"] + r["6921"]
    r["794"] = -_bal("794")
    r["694"] = _bal("694")
    r["695"] = _bal("695")
    r["696"] = _bal("696")
    r["697"] = _bal("697")
    r["694/7"] = r["694"] + r["695"] + r["696"] + r["697"]

    # (14) is derived from the appropriation formula, not from the TB.
    # The TB balance of account 14x excludes the current year's P&L result
    # (which is only formally allocated via class 69/79 entries), but the BNB
    # expects (14) to reflect the post-appropriation closing balance.
    r["(14)"] = r["9906"] + r["791/2"] - r["691/2"] + r["794"] - r["694/7"]

    return r


# ---------------------------------------------------------------------------
# Fixed asset movement schedule
# ---------------------------------------------------------------------------


@dataclass
class _FAMovement:
    opening_cost: Decimal = ZERO
    acquisitions: Decimal = ZERO
    disposals: Decimal = ZERO
    transfers: Decimal = ZERO
    other_mutations: Decimal = ZERO
    closing_cost: Decimal = ZERO
    # Plus-values (revaluations above cost)
    opening_pv: Decimal = ZERO
    pv_charged: Decimal = ZERO
    pv_acquired: Decimal = ZERO
    pv_annulled: Decimal = ZERO
    pv_transfers: Decimal = ZERO
    closing_pv: Decimal = ZERO
    opening_depr: Decimal = ZERO
    depr_charged: Decimal = ZERO
    depr_reversed: Decimal = ZERO
    depr_acquired: Decimal = ZERO
    depr_disposed: Decimal = ZERO
    depr_transfers: Decimal = ZERO
    closing_depr: Decimal = ZERO
    # Uncalled amounts (FVA only)
    opening_uncalled: Decimal = ZERO
    uncalled_mutations: Decimal = ZERO
    closing_uncalled: Decimal = ZERO
    nbv: Decimal = ZERO


def _fa_note_group(account_code: str) -> str | None:
    """Note category (iva/mva/fva) for a class-2 account code, else None."""
    if account_code.startswith("21"):
        return "iva"
    if account_code[:2] in ("22", "23", "24", "25", "26", "27"):
        return "mva"
    if account_code.startswith("28"):
        return "fva"
    return None


def _fa_atom_netting(
    conn: Connection,
    year: int,
    fy_start_year: int,
) -> tuple[dict[str, Decimal], dict[str, Decimal], dict[int, Decimal]]:
    """The deposit note's VAT netting — the SAME atoms the balance sheet nets.

    The blocking CBSO assertion (va_03.01.0_0040: 22/27 = closing cost −
    accumulated) requires the fixed-asset note to tie to the balance sheet,
    and the balance sheet nets class-2 gross postings by the read-time VAT
    expansion atoms — NOT by the register's per-asset
    ``recoverable_vat``.  The two deliberately differ in two ways the register
    cannot express:

    - ``recoverable_vat_override = 0`` records a *depreciable-base* decision
      (VAT never deducted → capitalised, art. 3:13 KB WVV — e.g. works
      whose VAT was booked as non-deductible), but the
      computed balance sheet still nets that VAT off the account balance;
    - an atom is recognised at the DOCUMENT's date, so an invoice dated in one
      year and paid in the next nets the first year's balance sheet while its
      register row only exists from the second — no per-asset figure can carry it.

    So the note nets the atom stream itself: an atom reduces the acquisitions
    column of its recognition year, and closing cost(Y) = Σ register gross
    costs ≤ Y − Σ atoms recognised ≤ Y, which telescopes across years and
    equals the balance sheet by construction whenever the register's gross
    costs agree with the ledger (the register-coverage audit band's
    invariant).

    Returns ``(prior_netting, period_netting, per_asset)`` — per note group
    the signed netting recognised before the exercise and within it, plus the
    per-asset attributed netting (window-capped) used to value a disposal.
    Atoms attributed to an asset disposed before the exercise are dropped,
    mirroring the asset skip in :func:`_compute_fa_movements`.
    """
    from komptine.fixed_assets import list_assets
    from komptine.journal import vat_expansion_atoms

    window_start = exercise_start(conn, fy_start_year)
    window_end = exercise_end(conn, year)
    prior_end = exercise_end(conn, fy_start_year - 1)

    atoms = [a for a in vat_expansion_atoms(conn) if _fa_note_group(a.account_code)]
    prior: dict[str, Decimal] = {"iva": ZERO, "mva": ZERO, "fva": ZERO}
    period: dict[str, Decimal] = {"iva": ZERO, "mva": ZERO, "fva": ZERO}
    per_asset: dict[int, Decimal] = {}
    if not atoms:
        return prior, period, per_asset

    # Mirror the wrong-side reclass (_reclass_wrong_side): an account whose
    # balance at the closing date is DERIVED-ONLY (no journal line yet — the
    # accrual-VAT skew of a next-exercise capitalisation) and negative is
    # flipped out of class 2 into 47/48 on the balance sheet, so its atoms
    # must not net the note either.  An atom excluded that way at the PRIOR
    # close but not at this one (the account got its real posting this
    # exercise) arrives through the period column, keeping the opening column
    # equal to the prior filing's closing.
    def _flipped_at(code: str, as_of: str) -> bool:
        net = sum(
            (a.deductible_vat if a.is_debit else -a.deductible_vat)
            for a in atoms
            if a.account_code == code and a.recognition_date <= as_of
        )
        if not net > ZERO:
            return False
        r = conn.execute(
            "SELECT 1 FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id "
            "WHERE jel.account_code = ? AND je.entry_date <= ? LIMIT 1",
            (code, as_of),
        ).fetchone()
        return r is None

    flipped_now = {c: _flipped_at(c, window_end) for c in {a.account_code for a in atoms}}
    flipped_prior = {c: _flipped_at(c, prior_end) for c in flipped_now}

    # Attribute atoms to register rows by booking line — the asset's bank
    # transaction's entry, or (for a file-only row) the entries its document
    # funds — restricted to the asset's own account, pro rata by gross cost
    # when several rows share one line.  Only needed to value disposals and to
    # drop pre-window-disposed assets' atoms; an unclaimed atom stays in the
    # stream (it nets the balance sheet whether or not the register saw it).
    assets = list_assets(conn)
    tx_ids = sorted({a.bank_transaction_id for a in assets if a.bank_transaction_id})
    entry_of_tx: dict[int, int] = {}
    if tx_ids:
        ph = ",".join("?" * len(tx_ids))
        entry_of_tx = {
            r["bank_transaction_id"]: r["id"]
            for r in conn.execute(
                f"SELECT id, bank_transaction_id FROM journal_entries "
                f"WHERE bank_transaction_id IN ({ph})",
                tx_ids,
            ).fetchall()
        }
    doc_ids = sorted({a.document_id for a in assets if a.document_id and not a.bank_transaction_id})
    doc_entries: dict[str, set[int]] = {}
    if doc_ids:
        dph = ",".join("?" * len(doc_ids))
        for r in conn.execute(
            f"SELECT al.document_id, je.id AS eid FROM allocations al "
            f"JOIN journal_entries je ON je.bank_transaction_id = al.bank_transaction_id "
            f"WHERE al.document_id IN ({dph})",
            doc_ids,
        ).fetchall():
            doc_entries.setdefault(r["document_id"], set()).add(r["eid"])
        for r in conn.execute(
            f"SELECT document_id, entry_id FROM entry_document_links WHERE document_id IN ({dph})",
            doc_ids,
        ).fetchall():
            doc_entries.setdefault(r["document_id"], set()).add(r["entry_id"])

    claims: dict[tuple[int, str], list] = {}
    for a in assets:
        if a.bank_transaction_id:
            eid = entry_of_tx.get(a.bank_transaction_id)
            eids = [eid] if eid is not None else []
        elif a.document_id:
            eids = sorted(doc_entries.get(a.document_id, ()))
        else:
            eids = []
        for eid in eids:
            claims.setdefault((eid, a.asset_account), []).append(a)

    for atom in atoms:
        if flipped_now[atom.account_code]:
            continue
        grp = _fa_note_group(atom.account_code)
        signed = atom.deductible_vat if atom.is_debit else -atom.deductible_vat
        claimants = claims.get((atom.entry_id, atom.account_code), [])
        if claimants:
            disposed_before = [
                c for c in claimants if c.disposal_date and c.disposal_date < window_start
            ]
            if len(disposed_before) == len(claimants):
                continue  # the asset(s) already left the schedule — so does the atom
            total_cost = sum(c.acquisition_cost for c in claimants)
            for c in claimants:
                share = (
                    c.acquisition_cost / total_cost if total_cost else Decimal(1) / len(claimants)
                )
                if atom.recognition_date <= window_end:
                    per_asset[c.id] = per_asset.get(c.id, ZERO) + (signed * share).quantize(
                        Decimal("0.01")
                    )
        if atom.recognition_date < window_start and not flipped_prior[atom.account_code]:
            prior[grp] += signed
        elif atom.recognition_date <= window_end:
            period[grp] += signed

    return prior, period, per_asset


def fa_vat_by_asset(conn: Connection, year: int) -> dict[int, Decimal]:
    """Per register asset, the VAT atoms the balance sheet nets off its account by the end
    of the exercise ``year``: the note's own attribution (:func:`_fa_atom_netting`), over
    every exercise since the register's first acquisition."""
    from komptine.fixed_assets import list_assets

    assets = list_assets(conn)
    if not assets:
        return {}
    closing = load_closing(conn)
    first = min(closing.year_of(a.acquisition_date) for a in assets)
    return _fa_atom_netting(conn, year, min(first, year))[2]


def _compute_fa_movements(
    conn: Connection,
    year: int,
    fy_start_year: int | None = None,
) -> dict[str, _FAMovement]:
    """Compute fixed asset movements for IVA (21), MVA (22-27), FVA (28).

    fy_start_year: first year of the fiscal period (for extended first FY,
    e.g. 2018 when filing covers 2018-2019).  Defaults to ``year``.

    Cost columns are the register's GROSS costs netted by the balance sheet's
    own VAT atoms (:func:`_fa_atom_netting`), never by the register's
    ``recoverable_vat`` — the note must tie to the balance sheet (blocking
    assertion va_03.01.0_0040), and the register's netting may deliberately
    differ (see the helper's docstring).  Depreciation stays on the register's
    schedules, which is also what the balance sheet's derived layer reads.
    """
    from komptine.fixed_assets import accumulated_depreciation, list_assets

    if fy_start_year is None:
        fy_start_year = year

    assets = list_assets(conn)
    prior_net, period_net, per_asset_net = _fa_atom_netting(conn, year, fy_start_year)
    groups: dict[str, _FAMovement] = {
        "iva": _FAMovement(),
        "mva": _FAMovement(),
        "fva": _FAMovement(),
    }

    for asset in assets:
        grp = _fa_note_group(asset.asset_account)
        if grp is None:
            continue

        m = groups[grp]
        acq_year = asset.closing.year_of(asset.acquisition_date)
        disp_year = asset.closing.year_of(asset.disposal_date) if asset.disposal_date else None

        if disp_year is not None and disp_year < fy_start_year:
            # Disposed before this fiscal year: the asset left the schedule in
            # its disposal year (cost and accumulated moved out through 8039/
            # 8109 etc. that year) and must not re-enter the opening balances
            # of later years.
            continue

        # A transaction-linked row stores the GROSS booked cost (the atoms net
        # it); a transaction-less row stores the VAT-exclusive cost by design
        # (design/vat.md), so its attributed atoms are added back — the stream
        # nets them once, landing the note on the stored net.
        gross = asset.acquisition_cost
        if not asset.bank_transaction_id:
            gross += per_asset_net.get(asset.id, ZERO)

        if acq_year <= fy_start_year - 1:
            m.opening_cost += gross
        if fy_start_year <= acq_year <= year:
            m.acquisitions += gross
        if fy_start_year <= (disp_year or 0) <= year:
            m.disposals += gross - per_asset_net.get(asset.id, ZERO)

        m.closing_cost = (
            m.opening_cost + m.acquisitions - m.disposals + m.transfers + m.other_mutations
        )

        opening_acc = accumulated_depreciation(asset, fy_start_year - 1)
        closing_acc = accumulated_depreciation(asset, year)
        m.opening_depr += opening_acc
        period_charge = closing_acc - opening_acc
        if period_charge > ZERO:
            m.depr_charged += period_charge
        if fy_start_year <= (disp_year or 0) <= year:
            # The asset leaves the schedule: its accumulated moves out through
            # the disposal column (8329 etc.) and must not stay in the closing
            # balance.  accumulated_depreciation is FROZEN at the disposal
            # year, so closing_acc is the at-disposal accumulated — including
            # the disposal-year pro-rata charge, which depr_charged already
            # counts, so the per-asset identity closing = opening + charged −
            # disposed foots to zero.
            m.depr_disposed += closing_acc
        else:
            m.closing_depr += closing_acc

    for grp, m in groups.items():
        # The balance sheet's VAT netting, in the recognition year's column.
        m.opening_cost -= prior_net[grp]
        m.acquisitions -= period_net[grp]
        m.closing_cost = (
            m.opening_cost + m.acquisitions - m.disposals + m.transfers + m.other_mutations
        )
        m.nbv = m.closing_cost - m.closing_depr

    return groups


# ---------------------------------------------------------------------------
# Main computation
# ---------------------------------------------------------------------------


def _shown(rubric: str, balance: Decimal) -> Decimal:
    """A prefix rubric from its accounts' balance: the sign turned for a deducted one (19).

    A unary minus, never a product: -1 × 0 is a negative zero, printed «-0.00».
    """
    return -balance if rubric in _DEDUCTED_RUBRICS else balance


def _sum_components(values: dict[str, Decimal], components: list[str]) -> Decimal:
    """A sum rubric from its components: each added, a "-19" one subtracted."""
    return sum(
        (
            (-values.get(c[1:], ZERO) if c.startswith("-") else values.get(c, ZERO))
            for c in components
        ),
        ZERO,
    )


def _aggregate_bs_rows(
    rows: list,
    pcmn_map: dict[str, list[str] | str],
    sum_map: dict[str, list[str]],
) -> dict[str, Decimal]:
    """Aggregate BalanceSheetRow list into BNB rubrics.

    Each row has .account_code and .balance (already correctly signed by
    balance_sheet()).  Each rubric sums the rows under its prefixes
    (:func:`_under`) — with the sign turned for a deducted rubric (19, in
    debit, shown positive) — then the sum rubrics are computed.
    """
    result: dict[str, Decimal] = {}
    for rubric, prefixes in pcmn_map.items():
        if not isinstance(prefixes, list):
            continue
        total = ZERO
        for row in rows:
            if _under(row.account_code, prefixes):
                total += row.balance
        result[rubric] = _shown(rubric, total)

    for rubric, components in sum_map.items():
        result[rubric] = _sum_components(result, components)

    return result


def _advances_as_deposited(passiva: dict[str, Decimal]) -> None:
    """Rubric 19 as a BNB-filed year was deposited, in the form that preceded the NBB model.

    Rubric 19 then read the signed balance of its accounts and stood beside 10/15, at the
    10/49 level: an advance in debit was negative, so the deposit carried no 19 fact and a
    10/15 that kept the advance in. A filed year keeps that form, so that it regenerates
    what it deposited (``design/core-principles.md``, «A rule changed after a deposit keeps
    its old form»). 10/49 is the same in both forms.
    """
    advance = passiva.get("19", ZERO)
    if advance:
        passiva["19"] = -advance
        passiva["10/15"] = passiva.get("10/15", ZERO) + advance


def _aggregate_pnl_rows(
    pnl_rows: list,
    net_result: Decimal,
    *,
    legal_chart: bool = True,
) -> dict[str, Decimal]:
    """Aggregate PnlRow list into BNB P&L rubrics.

    PnlRow has .account_code and .amount (positive = expense, negative is
    never returned — income accounts have positive amounts too, sign depends
    on account_type, inferred from the code prefix).
    """
    acct_amounts: dict[str, Decimal] = {}
    for row in pnl_rows:
        acct_amounts[row.account_code] = acct_amounts.get(row.account_code, ZERO) + row.amount

    def _sum_prefix(*prefixes: str) -> Decimal:
        total = ZERO
        for code, amt in acct_amounts.items():
            for p in prefixes:
                if code.startswith(p):
                    total += amt
                    break
        return total

    r: dict[str, Decimal] = {}

    r["70"] = _sum_prefix("70")
    r["60/61"] = _sum_prefix("60", "61")
    r["62"] = _sum_prefix("62")
    r["630"] = _sum_prefix("630")
    r["631/4"] = _sum_prefix("631", "632", "633", "634")
    r["635/8"] = _sum_prefix("635", "636", "637", "638")
    # 64x folds into 640/8 whole — rubric 649 is the restructuring
    # capitalisation CONTRA-expense, which neither chart uses (see the
    # comment in _compute_pnl_rubrics).
    r["640/8"] = _sum_prefix("64")
    r["649"] = ZERO
    r["66A"], r["66B"] = _non_recurring_split(acct_amounts, "66", legal_chart=legal_chart)
    r["76A"], r["76B"] = _non_recurring_split(acct_amounts, "76", legal_chart=legal_chart)
    r["75"] = _sum_prefix("75")
    r["753"] = _sum_prefix("753")
    r["65"] = _sum_prefix("65")
    r["780"] = _sum_prefix("780")
    r["680"] = _sum_prefix("680")
    r["789"] = _sum_prefix("789")
    r["689"] = _sum_prefix("689")

    # 76A is a "Dont:" sub-line OF 9900, never a 9901 term — see the note at the
    # other site (the BNB legal formula va_04.00.0_0004 has no 76A).
    r["9900"] = (
        r["70"] - r["60/61"] + _sum_prefix("71") + _sum_prefix("72") + _sum_prefix("74") + r["76A"]
    )
    r["9901"] = (
        r["9900"] - r["62"] - r["630"] - r["631/4"] - r["635/8"] - r["640/8"] + r["649"] - r["66A"]
    )
    r["75/76B"] = r["75"] + r["76B"]
    r["65/66B"] = r["65"] + r["66B"]
    r["9903"] = r["9901"] + r["75/76B"] - r["65/66B"]
    r["67/77"] = _sum_prefix("67") - _sum_prefix("77")
    r["9904"] = r["9903"] + r["780"] - r["680"] - r["67/77"]
    r["9905"] = net_result

    return r


logger = logging.getLogger("komptine.bnb")


def fa_note_movements(
    conn: Connection,
    year: int,
    *,
    fy_start: str | None = None,
) -> dict[str, _FAMovement]:
    """The fixed-asset note movements exactly as the deposit emits them.

    ``_compute_fa_movements`` (register + balance-sheet VAT-atom netting)
    finalised by the GL 2x9 depreciation override — the figures sections
    6.1.1/6.1.2 print and the legal assertions 21 = 8059 − 8129 and
    22/27 = 8199 + 8259 − 8329 test against the balance sheet.  Split out
    of :func:`compute_annual_accounts` so the "FA note ties to balance
    sheet" audit check re-derives the SAME quantity the emitter uses
    (never a private re-implementation).  ``fy_start`` defaults exactly
    like the emitter: the year-group model via :func:`default_fy_start`
    (raises ``ValueError`` for a stub year), else ``{year}-01-01``.
    """
    if fy_start is None:
        fy_start = default_fy_start(conn, year)
    if fy_start is None:
        fy_start = exercise_start(conn, year)
    fy_start_year = load_closing(conn).year_of(fy_start)
    first_fiscal_year = _is_first_exercise(conn, year, fy_start)

    fa = _compute_fa_movements(
        conn,
        year,
        fy_start_year=fy_start_year if first_fiscal_year else None,
    )

    # The register's accumulated_depreciation returns the carried-over value for
    # every year <= prior_through, so for assets imported with prior depreciation
    # baked in as of the closing year it cannot reconstruct the *opening* balance;
    # the in-year charge then collapses (corporels showed a fraction of the charge
    # actually booked).  Override the depreciation movement (opening / charge /
    # closing) per category from the GL amortissement accounts (2XX9XX), which
    # hold the booked truth.  Acquisition-value movements are unaffected.
    #
    # The GL boundary balances are cumulative: the OUV opening (whatever its
    # entry date — komptine has no per-year opening entries) plus every non-OUV
    # movement up to the boundary.  A year-scoped journal_trial_balance anchors
    # the opening on the OUV alone, which is only correct for the OUV year
    # itself: the year after, a prior-year dotation OD would vanish from the
    # opening AND the closing, breaking the 21 = 8059 − 8129 / 22/27 = 8199 +
    # 8259 − 8329 legal assertions.
    from komptine.fixed_assets import list_assets as _list_assets

    _accum_accts: dict[str, set[str]] = {"iva": set(), "mva": set()}
    for _a in _list_assets(conn):
        _code = _a.asset_account
        _acc = _code[:3] + "9" + _code[4:]  # 215000 -> 215900 (Belgian PCMN amort.)
        if _code.startswith("21"):
            _accum_accts["iva"].add(_acc)
        elif _code[:2] in ("22", "23", "24", "25", "26", "27"):
            _accum_accts["mva"].add(_acc)

    def _gl_accum_balance(accounts: set[str], opening: bool) -> Decimal | None:
        """Cumulative credit balance of 2x9 accounts at a fiscal boundary.

        opening=True → OUV + non-OUV entries dated before ``fy_start``;
        opening=False → OUV + non-OUV entries dated up to 31/12 of ``year``.
        Returns None when the accounts carry no journal lines at all, so the
        caller keeps the register-derived movement (register-only books).
        """
        codes = sorted(accounts)
        placeholders = ",".join("?" for _ in codes)
        date_clause = "je.entry_date < ?" if opening else "je.entry_date <= ?"
        boundary = fy_start if opening else exercise_end(conn, year)
        rows = conn.execute(
            "SELECT jel.debit, jel.credit "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id "
            f"WHERE jel.account_code IN ({placeholders}) "
            f"AND (je.journal_code = 'OUV' OR {date_clause})",
            (*codes, boundary),
        ).fetchall()
        if not rows:
            return None
        total = ZERO
        for r in rows:
            total += Decimal(str(r["credit"] or "0")) - Decimal(str(r["debit"] or "0"))
        return total

    for _grp, _accs in _accum_accts.items():
        if not _accs:
            continue
        _close = _gl_accum_balance(_accs, opening=False)
        if _close is None:
            continue
        _open = _gl_accum_balance(_accs, opening=True) or ZERO
        _m = fa[_grp]
        # The GL 2x9 accounts only supersede the register-derived movement when
        # they actually track in-year depreciation.  Under komptine's "depreciation
        # computed on the fly" model the 2x9 accounts carry only an opening
        # balance (booked via OUV) with no in-year charge, so the GL closing is
        # stale (== opening) while the register holds the real annual charge and
        # closing.  Overriding there would flatten the note's closing
        # depreciation to the opening and drop the charge line, breaking the
        # note's footing against the register-derived net book value (a filed
        # micro XBRL then mis-states the fixed-asset movement note).  Keep the
        # register movement whenever the GL shows no in-year movement but the
        # register does.
        if _close == _open and _m.depr_charged != ZERO:
            continue
        # ... and only when the GL covers the WHOLE register, not a few assets
        # of it.  The guard above is all-or-nothing ("no 2x9 journal lines at
        # all" → keep the register), which silently mis-fires on the mixed case:
        # most assets depreciated on the fly, a few also booked as real OD
        # entries on their 2x09 accounts, which then hold only part of what the
        # register's own schedules accumulate.  The GL then explains strictly LESS
        # than the register, and overriding replaces a correct closing balance
        # with a partial one — the note stops footing against the balance
        # sheet's net book value and the blocking legal assertion
        # va_03.01.0_0040 (22/27 = 8199 + 8259 - 8329) fails.  A GL that
        # explains less than the register is incomplete, never authoritative;
        # the override exists for the opposite case (assets imported with prior
        # depreciation baked in, which the register cannot reconstruct and the
        # GL can, so there _close > register).
        if _close < _m.closing_depr:
            continue
        _m.opening_depr = _open
        _m.closing_depr = _close
        _m.depr_charged = _close - _open + _m.depr_disposed

    return fa


def compute_annual_accounts(
    conn: Connection,
    year: int,
    schema: str = "micro",
    legal_form: str = "kap",
    fy_start: str | None = None,
) -> dict:
    """Compute all BNB rubric values for the given fiscal year.

    Uses balance_sheet() and profit_and_loss() — the same functions that
    render the website — so the XBRL is guaranteed to match.

    schema: "micro" or "abridged".
    legal_form: "kap" (SA/NV avec capital) or "app" (SRL/BV sans capital).
    fy_start: fiscal year start date (ISO 8601, e.g. "2018-10-01").
        When None, derived from the year-group model (``default_fy_start``):
        a merged long first exercise opens on its first January (the
        DECLARED dates stay the legal ones — constitution date → exercise
        end), a plain year at "{year}-01-01".  Raises ``ValueError`` for a
        stub year.
    """
    from komptine.exercise import require_calendar_year
    from komptine.reports import balance_sheet, journal_trial_balance, profit_and_loss

    require_corporate(conn)
    require_calendar_year(conn, "the annual accounts for the BNB")
    if fy_start is None:
        fy_start = default_fy_start(conn, year)
    if fy_start is None:
        fy_start = exercise_start(conn, year)
    fy_start_year = load_closing(conn).year_of(fy_start)
    first_fiscal_year = _is_first_exercise(conn, year, fy_start)

    # Balance sheet — already includes VAT expansion, depreciation,
    # position adjustments, and P&L result carried to equity.
    bs_current = balance_sheet(conn, exercise_end(conn, year))

    # P&L — already includes VAT expansion, depreciation, position P&L.
    pnl_current = profit_and_loss(conn, fy_start, exercise_end(conn, year))

    if first_fiscal_year:
        bs_prior = balance_sheet(conn, "1970-01-01")
        pnl_prior = profit_and_loss(conn, "1970-01-01", "1970-01-02")
    else:
        bs_prior = balance_sheet(conn, exercise_end(conn, year - 1))
        pnl_prior = profit_and_loss(
            conn,
            exercise_start(conn, year - 1),
            exercise_end(conn, year - 1),
        )

    # Aggregate BS into BNB rubrics
    assets_current = _aggregate_bs_rows(
        bs_current.assets,
        _BS_ASSETS_PCMN,
        _BS_ASSETS_SUMS,
    )
    assets_prior = _aggregate_bs_rows(
        bs_prior.assets,
        _BS_ASSETS_PCMN,
        _BS_ASSETS_SUMS,
    )
    passiva_pcmn = _BS_PASSIVA_PCMN if legal_form == "kap" else _BS_PASSIVA_PCMN_APP
    passiva_sums = _BS_PASSIVA_SUMS if legal_form == "kap" else _BS_PASSIVA_SUMS_APP
    passiva_current = _aggregate_bs_rows(
        bs_current.liabilities_equity,
        passiva_pcmn,
        passiva_sums,
    )
    passiva_prior = _aggregate_bs_rows(
        bs_prior.liabilities_equity,
        passiva_pcmn,
        passiva_sums,
    )

    # VAT offset reclassification: when 450/3 (VAT payable) is negative, the
    # overpayment is effectively a receivable — move the absolute value to
    # rubric 41 (other receivables) and recompute affected sums on both sides.
    def _reclass_vat(assets: dict[str, Decimal], passiva: dict[str, Decimal]) -> None:
        vat_debt = passiva.get("450/3", ZERO)
        if vat_debt >= ZERO:
            return
        passiva["450/3"] = ZERO
        assets["41"] = assets.get("41", ZERO) - vat_debt
        for sums_map, rubrics in [
            (passiva_sums, passiva),
            (_BS_ASSETS_SUMS, assets),
        ]:
            for code, parts in sums_map.items():
                rubrics[code] = _sum_components(rubrics, parts)

    _reclass_vat(assets_current, passiva_current)
    _reclass_vat(assets_prior, passiva_prior)

    # Compte courant associé reclassification: the owner
    # current-account family (chart label "Compte courant …") is typed as a
    # liability but its EUR balance (with the position register's revaluation of a
    # foreign-currency sub-account) can net to a *debit*.  A net debit is a receivable *from* the
    # associate, not a reduction of payables, so move it from rubric 47/48
    # (autres dettes) to rubric 41 (autres créances).  A net credit is a genuine
    # debt to the associate and stays put.  This mirrors the netted "Compte
    # courant associé" rule in reports.present_balance_sheet, so the XBRL matches
    # the displayed statement — including its exclusion of the
    # intercompany current account ("C/C Alpha NV"), which is *not* labelled
    # "Compte courant …" and therefore left in 47/48 as a distinct counterparty.
    #
    # Scoped to class 47/48 accounts: only those actually aggregate into the
    # 47/48 rubric, so moving their net to 41 is a clean rubric-to-rubric shift.
    # This deliberately excludes a same-labelled *cash* account (e.g. a
    # 560 "Compte courant postal", which lands in 54/58) — netting it here would
    # double-count it and invent a phantom 41 receivable.
    cc_codes = {
        r["code"]
        for r in conn.execute(
            "SELECT code FROM accounts WHERE label LIKE 'Compte courant%' "
            "AND (code LIKE '47%' OR code LIKE '48%')"
        ).fetchall()
    }

    def _cc_net_credit(bs) -> Decimal:
        """Net owner current-account balance IN rubric 47/48, in the liability
        (credit-positive) convention.  balance_sheet() already stores liability
        rows credit-positive, and every in-scope 47/48 owner account is
        liability-typed, so summing the passiva rows gives exactly the CC
        contribution to the aggregated 47/48 rubric."""
        return sum(
            (r.balance for r in bs.liabilities_equity if r.account_code in cc_codes),
            ZERO,
        )

    def _reclass_cc(
        assets: dict[str, Decimal],
        passiva: dict[str, Decimal],
        net_credit: Decimal,
    ) -> None:
        if net_credit >= ZERO:
            return  # net credit = genuine debt to the associate, no action
        # Net debit = receivable: pull it out of 47/48 and add it to 41
        # (both moves increase the rubric — net_credit is negative here).
        passiva["47/48"] = passiva.get("47/48", ZERO) - net_credit
        assets["41"] = assets.get("41", ZERO) - net_credit
        for sums_map, rubrics in [
            (passiva_sums, passiva),
            (_BS_ASSETS_SUMS, assets),
        ]:
            for code, parts in sums_map.items():
                rubrics[code] = _sum_components(rubrics, parts)

    _reclass_cc(assets_current, passiva_current, _cc_net_credit(bs_current))
    _reclass_cc(assets_prior, passiva_prior, _cc_net_credit(bs_prior))

    # Wrong-side balances (mirror of reports.present_balance_sheet rule 3):
    # any asset row carrying a net CREDIT — other than a contra account
    # (accounts.is_contra_account: 2409, 2809, 349, 409 … whose credit is
    # natural) — is a genuine debt and is grossed up to passiva 47/48 (autres
    # dettes); any non-equity passiva row carrying a net DEBIT is a receivable
    # and moves to assets 41 (autres créances) — the same catch-alls
    # _reclass_vat/_reclass_cc already use.  A BNB-filed year keeps the rule it
    # was deposited under (reports.filed_wrong_side_rule): class 2 stayed put
    # unless purely derived, and a credit outside class 2 moved.
    # Belgian non-compensation (the accounts may not net debts against
    # unrelated assets) makes this a correctness rule for the deposit, not
    # cosmetics: a placement short at the closing date, netted inside rubric
    # 50/53, would understate both totals by that amount versus the dashboard's
    # statement.  Per-row —
    # not per-rubric — so one short placement moves out while its positive siblings
    # stay put.  Rows owned by the other reclasses are excluded: the owner
    # current-account family (rule 1, `cc_codes`) and the 450/3 family (the
    # rubric-level _reclass_vat).  Strict no-op when every row sits on its
    # natural side, so complete years — incl. already filed ones — emit
    # byte-identically.
    acct_type_map = {
        r["code"]: r["account_type"]
        for r in conn.execute("SELECT code, account_type FROM accounts").fetchall()
    }
    vat_debt_prefixes = passiva_pcmn.get("450/3") or []

    def _reclass_wrong_side(
        assets: dict[str, Decimal],
        passiva: dict[str, Decimal],
        bs,
        as_of_date: str,
    ) -> None:
        from komptine.accounts import is_contra_account
        from komptine.reports import currency_family_key, filed_wrong_side_rule

        filed_rule = filed_wrong_side_rule(conn, as_of_date)

        # Class-5 currency families COMPENSATE (one account, several
        # currencies — e.g. 5101x sub-accounts by currency): a wrong-signed member whose
        # family nets >= 0 stays netted inside its rubric, exactly as the
        # dashboard shows the netted family line.  Only a family whose NET is
        # negative is a genuine debt: every member leaves the asset rubrics and
        # the net moves to 47/48 once.
        family_net: dict[str, Decimal] = {}
        for row in bs.assets:
            fk = currency_family_key(row.account_code)
            if fk is not None:
                family_net[fk] = family_net.get(fk, ZERO) + row.balance

        changed = False
        moved_families: set[str] = set()

        def _derived_only(code: str) -> bool:
            # Bounded by the closing date: a capitalisation booked on 270 the
            # next year has, at the closing date, never been posted — only the
            # accrual-VAT skew atom sits on it.
            if code.endswith("9"):
                return False  # depreciation contra (xxx9) — never flipped
            r = conn.execute(
                "SELECT 1 FROM journal_entry_lines jel "
                "JOIN journal_entries je ON je.id = jel.entry_id "
                "WHERE jel.account_code = ? AND je.entry_date <= ? LIMIT 1",
                (code, as_of_date),
            ).fetchone()
            return r is None

        for row in bs.assets:
            if row.account_code in cc_codes:
                continue
            if filed_rule:
                if row.account_code.startswith("2") and not (
                    row.balance < ZERO and _derived_only(row.account_code)
                ):
                    # The rule the filed years were deposited under: class-2
                    # wrong signs with real postings stayed put; a purely
                    # DERIVED negative (accrual-VAT skew on a next-year
                    # capitalisation account) flipped like any wrong-side row.
                    continue
            elif is_contra_account(row.account_code):
                continue  # a write-down or depreciation contra: credit is natural
            fk = currency_family_key(row.account_code)
            if fk is not None:
                if family_net[fk] >= ZERO:
                    continue  # compensates inside the family
                for rubric, prefixes in _BS_ASSETS_PCMN.items():
                    if isinstance(prefixes, list) and _under(row.account_code, prefixes):
                        assets[rubric] = assets.get(rubric, ZERO) - row.balance
                if fk not in moved_families:
                    passiva["47/48"] = passiva.get("47/48", ZERO) - family_net[fk]
                    moved_families.add(fk)
                changed = True
                continue
            if row.balance >= ZERO:
                continue
            for rubric, prefixes in _BS_ASSETS_PCMN.items():
                if isinstance(prefixes, list) and _under(row.account_code, prefixes):
                    assets[rubric] = assets.get(rubric, ZERO) - row.balance
            passiva["47/48"] = passiva.get("47/48", ZERO) - row.balance
            changed = True
        for row in bs.liabilities_equity:
            if (
                row.balance >= ZERO
                or row.account_code in cc_codes
                or acct_type_map.get(row.account_code) == "equity"
                or any(row.account_code.startswith(p) for p in vat_debt_prefixes)
            ):
                continue
            for rubric, prefixes in passiva_pcmn.items():
                if isinstance(prefixes, list) and _under(row.account_code, prefixes):
                    passiva[rubric] = passiva.get(rubric, ZERO) - _shown(rubric, row.balance)
            assets["41"] = assets.get("41", ZERO) - row.balance
            changed = True
        if not changed:
            return
        for sums_map, rubrics in [
            (passiva_sums, passiva),
            (_BS_ASSETS_SUMS, assets),
        ]:
            for code, parts in sums_map.items():
                rubrics[code] = _sum_components(rubrics, parts)

    _reclass_wrong_side(assets_current, passiva_current, bs_current, exercise_end(conn, year))
    _reclass_wrong_side(assets_prior, passiva_prior, bs_prior, exercise_end(conn, year - 1))

    # Aggregate P&L into BNB rubrics
    # An exercise deposited before the legal chart keeps the 66/76 split it was deposited with.
    from komptine.year_close import old_form_years

    deposited = old_form_years(conn, "non_recurring_legal_chart")
    pnl_rubrics_current = _aggregate_pnl_rows(
        pnl_current.rows,
        pnl_current.net_result,
        legal_chart=year not in deposited,
    )
    pnl_rubrics_prior = _aggregate_pnl_rows(
        pnl_prior.rows,
        pnl_prior.net_result,
        legal_chart=(year - 1) not in deposited,
    )

    # Prior year override — when a filed XBRL from the previous year has been
    # imported, use those figures instead of the DB-computed ones.  The filed
    # data is already final (VAT reclassified, etc.), so no further transforms.
    # Skipped for first fiscal year — there is no prior year.
    prior_override = None if first_fiscal_year else load_filing_data(conn, year, "prior_override")
    from komptine.year_close import is_bnb_filed

    bnb_filed = is_bnb_filed(conn, year)
    # An imported override (bnb_import, the export page's upload) names the filing it
    # was read from; a derived one (ensure_prior_override) is komptine's own N-1.
    imported_prior = bool(prior_override) and "source_file" in prior_override
    prior_14_override: Decimal | None = None
    if prior_override:
        assets_prior = {k: Decimal(str(v)) for k, v in prior_override["assets"].items()}
        passiva_prior = {k: Decimal(str(v)) for k, v in prior_override["passiva"].items()}
        pnl_rubrics_prior = {k: Decimal(str(v)) for k, v in prior_override["pnl"].items()}
        # Rubric 649 is the restructuring-capitalisation CONTRA (the 9901 chain
        # ADDS it back); komptine's 649x sundry charges/donations fold into 640/8,
        # so 649 must always be EMPTY — the computation pins `r["649"] = ZERO`.
        # A `prior_override` stored before 649x folded into 640/8 still carries
        # a value, and the whole stored column is then wrong together: the charge
        # was ADDED into 9901/9903/9904 instead of deducted, and the 649 fact
        # itself lands on a coordinate the micro model does not admit — Arelle
        # rejects it outright (xbrldie:PrimaryItemDimensionallyInvalidError).
        # Zeroing the cell here would leave 9901/9904 still
        # carrying it, so it is NOT silently patched: the row must be re-derived
        # from N-1 (`ensure_prior_override(..., force=True)`).  Warned below,
        # once the `warnings` list exists.
        prior_14_override = passiva_prior.get("14", ZERO)

    # Appropriation (from date-ranged TB for class 69/79 balances).  The journal
    # form (OUV opening + the year's movements), with which every filed exercise's
    # appropriation and its 14 fallback were computed: the carried opening of
    # reports.trial_balance must not move a deposited figure.
    tb_current = journal_trial_balance(conn, fy_start, exercise_end(conn, year))
    if first_fiscal_year:
        tb_prior = []
    else:
        tb_prior = journal_trial_balance(
            conn,
            exercise_start(conn, year - 1),
            exercise_end(conn, year - 1),
        )
    if prior_14_override is None and not tb_prior:
        prior_14_override = _opening_14_stated_at(conn, exercise_end(conn, year - 1), fy_start)
    approp_current = _compute_approp_rubrics(
        pnl_rubrics_current,
        tb_current,
        tb_prior,
        prior_14_override=prior_14_override,
    )

    # Prior year appropriation (for section 5 prior year column)
    approp_prior: dict[str, Decimal] = {}
    if not first_fiscal_year and prior_override and "approp" in prior_override:
        # The appropriation as filed (bnb_import records it with the comparatives):
        # re-deriving it from a year komptine has no books for gave 14P = 14 - 9905 and
        # no allocation, whatever the general meeting decided.
        approp_prior = {k: Decimal(str(v)) for k, v in prior_override["approp"].items()}
        approp_prior["(9905)"] = pnl_rubrics_prior.get("9905", ZERO)
        approp_prior["(14)"] = passiva_prior.get("14", ZERO)
    elif not first_fiscal_year:
        tb_prior_prior = journal_trial_balance(
            conn,
            exercise_start(conn, year - 2),
            exercise_end(conn, year - 2),
        )
        # When prior year data comes from an imported XBRL, back-compute the
        # opening retained earnings (14P) from the imported closing balance
        # and P&L result, since the year-before-prior ledger data is not held.
        prior_prior_14 = None
        if prior_override:
            prior_prior_14 = passiva_prior.get("14", ZERO) - pnl_rubrics_prior.get("9905", ZERO)
        elif not tb_prior_prior:
            prior_prior_14 = _opening_14_stated_at(
                conn, exercise_end(conn, year - 2), exercise_start(conn, year - 1)
            )
        approp_prior = _compute_approp_rubrics(
            pnl_rubrics_prior,
            tb_prior,
            tb_prior_prior,
            prior_14_override=prior_prior_14,
        )

    # Fixed asset movements — register + atom netting + GL 2x9 override,
    # the exact figures sections 6.1.1/6.1.2 emit (shared with the audit
    # check "FA note ties to balance sheet").
    fa = fa_note_movements(conn, year, fy_start=fy_start)

    # Financial fixed assets (rubric 28) are carried on the balance sheet but are
    # not entries in the depreciable-asset register, so _compute_fa_movements
    # leaves the "fva" group empty.  Populate it from the balance sheet so the
    # section 6.1.3 reconciliation 28 = 8395 + 8455 - 8525 - 8555 holds: the
    # write-downs are the 28x9 contras (2809, 2829, 2849 …: réductions de
    # valeur actées), the acquisition value is rubric 28 gross of them.  Read
    # into the cost column, a write-down showed as a disposal (8375).  A
    # BNB-filed year frozen before this note keeps the note it was deposited with,
    # which had no write-down column.
    from komptine.accounts import is_contra_account
    from komptine.year_close import old_form_years

    def _fva_write_downs(bs) -> Decimal:
        return -sum(
            (
                r.balance
                for r in bs.assets
                if r.account_code.startswith("28")
                and is_contra_account(r.account_code)
                and r.account_code[3] == "9"
            ),
            ZERO,
        )

    _fva_close = assets_current.get("28", ZERO)
    _fva_open = assets_prior.get("28", ZERO)
    if year in old_form_years(conn, "note_613_write_downs"):
        _wd_close = _wd_open = ZERO
    else:
        _wd_close = _fva_write_downs(bs_current)
        _wd_open = _fva_write_downs(bs_prior)
    if _fva_close or _fva_open or _wd_close or _wd_open:
        _fva = fa["fva"]
        _cost_close = _fva_close + _wd_close
        _cost_open = _fva_open + _wd_open
        _fva.opening_cost = _cost_open
        _fva.acquisitions = _cost_close - _cost_open if _cost_close > _cost_open else ZERO
        _fva.disposals = _cost_open - _cost_close if _cost_open > _cost_close else ZERO
        _fva.closing_cost = _cost_close
        _fva.opening_depr = _wd_open
        _fva.depr_charged = _wd_close - _wd_open if _wd_close > _wd_open else ZERO
        _fva.depr_reversed = _wd_open - _wd_close if _wd_open > _wd_close else ZERO
        _fva.closing_depr = _wd_close
        _fva.nbv = _fva_close

    # Build section 6.1.x from FA movements
    fa_611: dict[str, Decimal] = {}
    m = fa["iva"]
    fa_611["8059P"] = m.opening_cost
    fa_611["8029"] = m.acquisitions
    fa_611["8039"] = m.disposals
    fa_611["8049"] = m.transfers
    fa_611["8059"] = m.closing_cost
    fa_611["8129P"] = m.opening_depr
    fa_611["8079"] = m.depr_charged
    fa_611["8089"] = m.depr_reversed
    fa_611["8099"] = m.depr_acquired
    fa_611["8109"] = m.depr_disposed
    fa_611["8119"] = m.depr_transfers
    fa_611["8129"] = m.closing_depr
    fa_611["(21)"] = m.nbv

    fa_612: dict[str, Decimal] = {}
    m = fa["mva"]
    fa_612["8199P"] = m.opening_cost
    fa_612["8169"] = m.acquisitions
    fa_612["8179"] = m.disposals
    fa_612["8189"] = m.transfers
    fa_612["8199"] = m.closing_cost
    fa_612["8259P"] = m.opening_pv
    fa_612["8219"] = m.pv_charged
    fa_612["8229"] = m.pv_acquired
    fa_612["8239"] = m.pv_annulled
    fa_612["8249"] = m.pv_transfers
    fa_612["8259"] = m.closing_pv
    fa_612["8329P"] = m.opening_depr
    fa_612["8279"] = m.depr_charged
    fa_612["8289"] = m.depr_reversed
    fa_612["8299"] = m.depr_acquired
    fa_612["8309"] = m.depr_disposed
    fa_612["8319"] = m.depr_transfers
    fa_612["8329"] = m.closing_depr
    fa_612["(22/27)"] = m.nbv

    fa_613: dict[str, Decimal] = {}
    m = fa["fva"]
    fa_613["8395P"] = m.opening_cost
    fa_613["8365"] = m.acquisitions
    fa_613["8375"] = m.disposals
    fa_613["8385"] = m.transfers
    fa_613["8386"] = m.other_mutations
    fa_613["8395"] = m.closing_cost
    fa_613["8455P"] = m.opening_pv
    fa_613["8415"] = m.pv_charged
    fa_613["8425"] = m.pv_acquired
    fa_613["8435"] = m.pv_annulled
    fa_613["8445"] = m.pv_transfers
    fa_613["8455"] = m.closing_pv
    fa_613["8525P"] = m.opening_depr
    fa_613["8475"] = m.depr_charged
    fa_613["8485"] = m.depr_reversed
    fa_613["8495"] = m.depr_acquired
    fa_613["8505"] = m.depr_disposed
    fa_613["8515"] = m.depr_transfers
    fa_613["8525"] = m.closing_depr
    fa_613["8555P"] = m.opening_uncalled
    fa_613["8545"] = m.uncalled_mutations
    fa_613["8555"] = m.closing_uncalled
    fa_613["(28)"] = m.nbv

    warnings: list[str] = []

    # A `prior_override` stored before a rubric-mapping change is stale as a
    # whole — the rubric-649 fold (see the note where it is loaded) and the
    # class-11 reading.  Never patched silently; `bnb_identification_status`
    # shows the same warnings where the export is decided.
    warnings.extend(stale_prior_override_warnings(conn, year, prior_override, legal_form))

    # The fixed-asset notes open on the register (their …P rubrics must foot with
    # the year's movements), so they are compared with the closing of the filing
    # the comparatives were imported from — never replaced by it.
    if imported_prior and not bnb_filed:
        differences = [
            M_(
                "{note} {rubric}: filed {filed}, the register {value}",
                note=note,
                rubric=rubric,
                filed=Decimal(str(prior_override[note].get(rubric[:-1], "0"))),
                value=value,
            )
            for note, movements in (("6.1.1", fa_611), ("6.1.2", fa_612), ("6.1.3", fa_613))
            if note in prior_override
            for rubric, value in movements.items()
            if rubric.endswith("P")
            and value != Decimal(str(prior_override[note].get(rubric[:-1], "0")))
        ]
        if differences:
            warnings.append(
                M_(
                    "The fixed-asset notes of {year} open on figures that differ from the"
                    " closing of the {prior_year} filing ({source}): {differences} — register"
                    " the assets as filed ({command})",
                    year=year,
                    prior_year=year - 1,
                    source=prior_override["source_file"],
                    differences=join_messages("; ", differences),
                    command="komptine fa add … --prior-accumulated",
                )
            )

    # Sections capital, debts, results
    # Capital state (from filing data)
    cap_codes = _CAPITAL_CODES if legal_form == "kap" else _CAPITAL_CODES_APP
    capital_62 = {code: ZERO for code in cap_codes}
    cap_filing = load_filing_data(conn, year, "capital")
    if cap_filing:
        for code in cap_codes:
            raw = cap_filing.get(code)
            if raw is not None and str(raw).strip() != "":
                capital_62[code] = Decimal(str(raw))

    # Debts maturity + guaranteed debts
    all_debts_codes = _DEBTS_MATURITY_CODES + _DEBTS_GUARANTEED_CODES
    debts = {code: ZERO for code in all_debts_codes}
    debts_filing = load_filing_data(conn, year, "debts")
    if debts_filing:
        for code in all_debts_codes:
            raw = debts_filing.get(code)
            if raw is not None and str(raw).strip() != "":
                debts[code] = Decimal(str(raw))
        debts["8912"] = debts["8802"] + debts["8862"] + debts["8892"] + debts["8902"]
        debts["8913"] = debts["8803"] + debts["8863"] + debts["8893"] + debts["8903"]
        debts["8921"] = debts["891"] + debts["901"]
        debts["8981"] = debts["8991"] + debts["9001"]
        debts["9061"] = (
            debts["8921"] + debts["8981"] + debts["9011"] + debts["9021"] + debts["9051"]
        )
        debts["8922"] = debts["892"] + debts["902"]
        debts["8982"] = debts["8992"] + debts["9002"]
        debts["9022"] = debts["9032"] + debts["9042"]
        debts["9062"] = (
            debts["8922"] + debts["8982"] + debts["9012"] + debts["9022"] + debts["9052"]
        )

    # Results detail
    fte_filing = load_filing_data(conn, year, "results")
    fte_val = ZERO
    if fte_filing:
        raw = fte_filing.get("9087")
        if raw is not None and str(raw).strip() != "":
            fte_val = Decimal(str(raw))
    if schema == "micro":
        # The MICRO model carries no rubric 9087 at all (s.06.04.0.ef has no
        # such cell — only the abridged/full variants do), so it is neither
        # emitted nor rendered: the bilan social alone carries the headcount.
        fte_val = ZERO
    elif fte_val == ZERO:
        # Abridged: annex 6.4's average headcount must agree with the bilan
        # social — rubric 9087 IS the social balance's cell 1003 (nombre
        # moyen de travailleurs en ETP), so default it from there instead of
        # printing a contradictory 0 next to a staffed social balance.
        social_filing = load_filing_data(conn, year, "social")
        if social_filing and not social_filing.get("sans_objet"):
            raw = social_filing.get("1003")
            if raw is not None and str(raw).strip() != "":
                fte_val = Decimal(str(raw))
    results_64 = {
        "9087": fte_val,
        "76": -pnl_rubrics_current.get("76A", ZERO) + (-pnl_rubrics_current.get("76B", ZERO)),
        "(76A)": pnl_rubrics_current.get("76A", ZERO),
        "(76B)": pnl_rubrics_current.get("76B", ZERO),
        "66": pnl_rubrics_current.get("66A", ZERO) + pnl_rubrics_current.get("66B", ZERO),
        "(66A)": pnl_rubrics_current.get("66A", ZERO),
        "(66B)": pnl_rubrics_current.get("66B", ZERO),
        "6502": ZERO,
    }

    # Results prior — auto-computed from prior P&L
    if first_fiscal_year:
        results_64_prior = {k: ZERO for k in results_64}
    else:
        fte_prior_filing = load_filing_data(conn, year - 1, "results")
        fte_prior_val = ZERO
        if fte_prior_filing:
            raw = fte_prior_filing.get("9087")
            if raw is not None and str(raw).strip() != "":
                fte_prior_val = Decimal(str(raw))
        results_64_prior = {
            "9087": fte_prior_val,
            "76": -pnl_rubrics_prior.get("76A", ZERO) + (-pnl_rubrics_prior.get("76B", ZERO)),
            "(76A)": pnl_rubrics_prior.get("76A", ZERO),
            "(76B)": pnl_rubrics_prior.get("76B", ZERO),
            "66": pnl_rubrics_prior.get("66A", ZERO) + pnl_rubrics_prior.get("66B", ZERO),
            "(66A)": pnl_rubrics_prior.get("66A", ZERO),
            "(66B)": pnl_rubrics_prior.get("66B", ZERO),
            "6502": ZERO,
        }
        # An abridged filing's own 6.4 note, as filed (a micro filing has none: its
        # 66/76 split is in the income statement the figures above come from).
        if (
            prior_override
            and "results" in prior_override
            and prior_override["schema"] == "abridged"
        ):
            for code in _RESULTS_CODES:
                results_64_prior[code] = Decimal(str(prior_override["results"].get(code, "0")))

    # Off-balance sheet rights & commitments
    obs: dict[str, Decimal] = {code: ZERO for code in _OBS_CODES}
    obs_texts: dict[str, str] = {k: "" for k in _OBS_TEXT_KEYS}
    obs_filing = load_filing_data(conn, year, "obs")
    if obs_filing:
        for code in _OBS_CODES:
            raw = obs_filing.get(code)
            if raw is not None and str(raw).strip() != "":
                obs[code] = Decimal(str(raw))
        for key in _OBS_TEXT_KEYS:
            raw = obs_filing.get(key)
            if raw:
                obs_texts[key] = str(raw)

    # Related enterprises
    related: dict[str, Decimal] = {code: ZERO for code in _RELATED_ENTERPRISES_CODES}
    related_text: dict[str, str] = {}
    related_filing = load_filing_data(conn, year, "related")
    if related_filing and not related_filing.get("sans_objet"):
        for code in _RELATED_ENTERPRISES_CODES:
            raw = related_filing.get(code)
            if raw is not None and str(raw).strip() != "":
                related[code] = Decimal(str(raw))
        for tk in ("text_shareholders", "text_subsidiaries", "text_directors"):
            if related_filing.get(tk):
                related_text[tk] = related_filing[tk]

    # Section 7.1 — Participations
    participations_filing = load_filing_data(conn, year, "7.1")
    participations: list[dict] = []
    if participations_filing and not participations_filing.get("sans_objet"):
        participations = participations_filing.get("participations", [])

    # Section 7.2 — Unlimited liability
    unlimited_liability_filing = load_filing_data(conn, year, "7.2")
    unlimited_liability: list[dict] = []
    if unlimited_liability_filing and not unlimited_liability_filing.get("sans_objet"):
        unlimited_liability = unlimited_liability_filing.get("unlimited_liability", [])

    # CSA info (from filing data)
    csa: dict[str, Decimal] = {code: ZERO for code in _CSA_CODES}
    csa_filing = load_filing_data(conn, year, "csa")
    if csa_filing:
        for code in _CSA_CODES:
            raw = csa_filing.get(code)
            if raw is not None and str(raw).strip() != "":
                csa[code] = Decimal(str(raw))
    csa_prior: dict[str, Decimal] = {code: ZERO for code in _CSA_CODES}
    if not first_fiscal_year and prior_override and "csa" in prior_override:
        for code in _CSA_CODES:  # the note as filed, recorded with the comparatives
            csa_prior[code] = Decimal(str(prior_override["csa"].get(code, "0")))
    elif not first_fiscal_year:
        csa_prior_filing = load_filing_data(conn, year - 1, "csa")
        if csa_prior_filing:
            for code in _CSA_CODES:
                raw = csa_prior_filing.get(code)
                if raw is not None and str(raw).strip() != "":
                    csa_prior[code] = Decimal(str(raw))

    # Bilan social
    bilan_social: dict[str, Decimal] = {code: ZERO for code in _BS11_ALL_CODES}
    joint_committees: list[str] = []
    bs11_filing = load_filing_data(conn, year, "social")
    if bs11_filing and not bs11_filing.get("sans_objet"):
        for code in _BS11_ALL_CODES:
            raw = bs11_filing.get(code)
            if raw is not None and str(raw).strip() != "":
                bilan_social[code] = Decimal(str(raw))
        joint_committees = parse_joint_committees(bs11_filing.get(_BS11_CP_KEY))
        # The social balance's N-1 cells are the totals of the filing the comparatives
        # come from (its 1003/1013/1023), not what was typed beside this year's.
        if prior_override and "social" in prior_override:
            for code in _BS11_PRIOR_TOTALS:
                filed = Decimal(str(prior_override["social"].get(code, "0")))
                typed = bilan_social[f"{code}_prior"]
                if typed != ZERO and typed != filed:
                    warnings.append(
                        M_(
                            "Social balance {code} of {prior_year}: {typed} was typed, the"
                            " filing ({source}) gives {filed} — the filing's is used",
                            code=code,
                            prior_year=year - 1,
                            typed=typed,
                            source=prior_override["source_file"],
                            filed=filed,
                        )
                    )
                bilan_social[f"{code}_prior"] = filed

    # Validation — check for BS accounts not mapped to any BNB rubric
    all_prefixes: set[str] = set()
    for pcmn_map in (_BS_ASSETS_PCMN, passiva_pcmn):
        for prefixes in pcmn_map.values():
            if isinstance(prefixes, list):
                all_prefixes.update(p for p in prefixes if not p.startswith("!"))

    all_bs_rows = list(bs_current.assets) + list(bs_current.liabilities_equity)
    for row in all_bs_rows:
        if row.balance == ZERO or not row.account_code:
            continue
        if not any(row.account_code.startswith(p) for p in all_prefixes):
            warnings.append(
                M_(
                    "Account {code} ({balance}) has no BNB rubric mapping — reclassify before"
                    " filing",
                    code=row.account_code,
                    balance=row.balance,
                )
            )

    # Rubric 11's sub-rubrics read only the PCMN's four leaves, so an NV's 11x
    # balance anywhere else is in 11 but in neither 1100/10 nor 1109/19, and 11
    # no longer foots.  Read, like the SRL's 10x apport below, through
    # `apport_rows_at` — the same live source `bnb_identification_status` reads.
    apport_rows = apport_rows_at(conn, exercise_end(conn, year))
    warnings.extend(class_11_off_leaf_warnings(apport_rows, legal_form))

    # Appropriation (14) is the canonical closing retained earnings for BNB.
    # balance_sheet() may produce a different 141 due to per-year tax
    # provisioning vs P&L's single-period computation.  Rubric 14 is set to
    # the appropriation's figure, and the difference goes into the tax
    # liability (450/3) so that the balance sheet stays balanced.
    ap_14 = approp_current.get("(14)", ZERO)
    bs_14 = passiva_current.get("14", ZERO)
    tax_adj = bs_14 - ap_14
    passiva_current["14"] = ap_14
    if tax_adj != ZERO:
        passiva_current["450/3"] = passiva_current.get("450/3", ZERO) + tax_adj
        passiva_current["45"] = _sum_components(passiva_current, passiva_sums["45"])
        passiva_current["42/48"] = _sum_components(passiva_current, passiva_sums["42/48"])
        passiva_current["17/49"] = _sum_components(passiva_current, passiva_sums["17/49"])
    passiva_current["10/15"] = _sum_components(passiva_current, passiva_sums["10/15"])
    passiva_current["10/49"] = _sum_components(passiva_current, passiva_sums["10/49"])

    # Rubric 19 follows the NBB model (inside 10/15, shown positive); a
    # BNB-filed year keeps the form it was deposited with, and so does an N-1 column
    # computed from a filed year's books (an imported or stored prior_override is kept
    # as it is).
    from komptine.year_close import old_form_years

    deposited = old_form_years(conn, "rubric_19_in_equity")
    if year in deposited:
        _advances_as_deposited(passiva_current)
    if not prior_override and year - 1 in deposited:
        _advances_as_deposited(passiva_prior)

    # Imported comparatives: the year opens on the filed rubric 14 (14P above), which
    # the books' opening must state too — a difference lands, through the absorption
    # above, in 450/3.  Never silent; never blocking either: a drift a company has
    # accepted stays depositable (its filed accounts are never corrected).  The books'
    # opening is their 14x balance on the first day, the OUV entry included — not last
    # year's trial balance, which one booked December line made read as 14 = 0.
    if imported_prior and not bnb_filed:
        books_14 = _books_14_at_opening(conn, fy_start)
        gap = (prior_14_override - books_14).quantize(Decimal("0.01"))
        if gap != ZERO:
            tax_debts = passiva_current.get("450/3", ZERO).quantize(Decimal("0.01"))
            warnings.append(
                M_(
                    "Rubric 14 at the start of {year}: the {prior_year} filing ({source})"
                    " carries {filed}, the books' opening {books}. The accounts take the filed"
                    " figure and move the difference of {gap} into the tax debts: 450/3 is"
                    " {tax_debts} instead of {without}. Correct the opening entry (OUV) so that"
                    " its 14x accounts state {filed}.",
                    year=year,
                    prior_year=year - 1,
                    source=prior_override["source_file"],
                    filed=f"{prior_14_override:.2f}",
                    books=f"{books_14:.2f}",
                    gap=f"{gap:.2f}",
                    tax_debts=f"{tax_debts:.2f}",
                    without=f"{tax_debts + gap:.2f}",
                )
            )

    total_assets = assets_current.get("20/58", ZERO)
    total_passiva = passiva_current.get("10/49", ZERO)
    if abs(total_assets - total_passiva) > Decimal("0.02"):
        warnings.append(
            M_(
                "Balance sheet imbalance: assets={assets} passiva={passiva} diff={diff}",
                assets=total_assets,
                passiva=total_passiva,
                diff=total_assets - total_passiva,
            )
        )

    def _round(d: Decimal) -> str:
        return str(d.quantize(Decimal("0.01")))

    def _section_dict(d: dict[str, Decimal]) -> dict[str, str]:
        return {k: _round(v) for k, v in d.items()}

    # Get entity info
    company_name = ""
    enterprise_number = ""
    try:
        rows = conn.execute("SELECT * FROM company_info").fetchall()
        ci = {r[0]: r[1] for r in rows}
        company_name = ci.get("name", "")
        enterprise_number = ci.get("enterprise_number", "")
        if not enterprise_number:
            vat = ci.get("vat_number", "")
            if vat.startswith("BE"):
                enterprise_number = vat[2:].replace(".", "")
    except Exception:
        pass

    # Section 2.1 — Directors (carry-forward-aware: inherit N-1's identity when
    # this year has no directors section of its own).
    directors_filing = load_directors(conn, year)
    directors: list[dict[str, str]] = []
    if directors_filing and not directors_filing.get("sans_objet"):
        directors = directors_filing.get("directors", [])

    # Section 2.2 — Accountant declaration
    accountant_filing = load_filing_data(conn, year, "2.2")
    accountant_verified = False
    if accountant_filing and not accountant_filing.get("sans_objet"):
        accountant_verified = accountant_filing.get("verified") == "on"

    # Carry-forward-aware: inherit the last filed identification when this year
    # has none of its own (address/court are stable year-over-year).
    ident_data = load_identification(conn, year)
    default_legal = _LEGAL_FORM_LABELS[legal_form]
    identification = {
        "name": company_name,
        "legal_form": default_legal,
        "street": "",
        "street_number": "",
        "postal_code": "",
        "city": "",
        "country": "BE",
        "court": "",
        "deposit_date": "",
        "approval_date": "",
    }
    if ident_data:
        identification.update(ident_data)
    if not bnb_filed:
        # The name and the numbers have one source, the company's settings: a copy an
        # identification recorded earlier (the dashboard form, an import) never wins.
        # A BNB-filed year keeps what it was deposited with.
        recorded_name = (ident_data or {}).get("name")
        if recorded_name and recorded_name != company_name:
            warnings.append(
                M_(
                    "The {year} identification still carries the name {recorded}: the accounts"
                    " take the company's, {name} ({command})",
                    year=year,
                    recorded=repr(recorded_name),
                    name=repr(company_name),
                    command="komptine company set --name",
                )
            )
        identification["name"] = company_name
        identification.pop("enterprise_number", None)
        # A legal form recorded before the writers checked it against the model.
        form = _LEGAL_FORMS_BY_CODE.get(legal_form_code(identification["legal_form"]) or "")
        if form is not None and form.model != legal_form:
            warnings.append(
                M_(
                    "The {year} identification's legal form {code} ({names}) is a '{model}'"
                    " company, but the accounts are the '{accounts_model}' model: correct it"
                    " ({command})",
                    year=year,
                    code=identification["legal_form"],
                    names=f"{form.fr}/{form.nl}",
                    model=form.model,
                    accounts_model=legal_form,
                    command="komptine bnb identity set --legal-form",
                )
            )

    model = _MODEL_NAMES[(schema, legal_form)]

    sects: dict[str, dict] = {
        "3.1": _section_dict(assets_current),
        "3.1_prior": _section_dict(assets_prior),
        "3.2": _section_dict(passiva_current),
        "3.2_prior": _section_dict(passiva_prior),
        "4": _section_dict(pnl_rubrics_current),
        "4_prior": _section_dict(pnl_rubrics_prior),
        "5": _section_dict(approp_current),
        "5_prior": _section_dict(approp_prior),
        "6.1.1": _section_dict({k: v for k, v in fa_611.items() if not k.endswith("P")}),
        "6.1.1_prior": _section_dict({k: v for k, v in fa_611.items() if k.endswith("P")}),
        "6.1.2": _section_dict({k: v for k, v in fa_612.items() if not k.endswith("P")}),
        "6.1.2_prior": _section_dict({k: v for k, v in fa_612.items() if k.endswith("P")}),
        "6.1.3": _section_dict({k: v for k, v in fa_613.items() if not k.endswith("P")}),
        "6.1.3_prior": _section_dict({k: v for k, v in fa_613.items() if k.endswith("P")}),
        "obs": _section_dict(obs),
        "obs_texts": obs_texts,
        "csa": _section_dict(csa),
        "csa_prior": _section_dict(csa_prior),
        "social": _section_dict(bilan_social),
        "capital": _section_dict(capital_62),
        "debts": _section_dict(debts),
        "results": _section_dict(results_64),
        "results_prior": _section_dict(results_64_prior),
        "related": _section_dict(related),
        # Free-text annex pages 6.5 / 6.6, stored verbatim (loaders keep the
        # sans_objet marker so the emitters can honour it).
        "valuation": load_filing_data(conn, year, "valuation") or {},
        "other_info": load_filing_data(conn, year, "other_info") or {},
        # Section 13 (micro) / 14 (abridged) «Conflits d'intérêts et contrats» —
        # the art. 7:103 / 5:77 / 7:231 CSA reports, filed with the accounts
        # .  Stored under the schema's own section number.
        "conflicts_of_interest": load_filing_data(conn, year, conflicts_section_key(schema)) or {},
    }

    sans_objet = list(_SANS_OBJET_DEFAULT)
    if schema == "micro":
        # The micro model has no debt-maturity note and no "Résultats" note; it
        # DOES keep the directors' relations (renumbered 6.4), so "related" is
        # not sans objet here.
        sans_objet.extend(["debts", "results", "17"])

    # The DECLARED exercise dates are the legal ones: a merged first exercise
    # starts at the constitution date, not on a January 1st predating the
    # company's existence (an exercise cannot begin before the constitutive
    # act).  Purely declaration metadata — every computation above uses the
    # Jan-1 window (the read-time layers are year-granular), and
    # with no journal entries before the constitution the figures are
    # identical by construction.
    declared_from = _declared_exercise_start(conn, fy_start, year)

    # The comparative column carries the PREVIOUS EXERCISE, which is not
    # necessarily the previous calendar year: a merged long first exercise
    # (``pnl_year_groups``) is ONE exercise, and the ``prior_override`` the
    # column is built from spans all of it.  Declaring it as a plain N-1
    # calendar year would contradict the figures printed beside it: the
    # comparative of a long first exercise would read as the plain calendar
    # year N-1, a period the first exercise's own deposit never declared.
    # Derived from the same year-group model as the current
    # window (the same rule), so a company without groups is unchanged.
    prior_year: dict[str, str] | None = None
    if not first_fiscal_year:
        from komptine.biztax import exercise_for_year

        prior_exercise = exercise_for_year(conn, fy_start_year - 1)
        prior_end = prior_exercise[-1]
        prior_year = {
            "from": _declared_exercise_start(
                conn, exercise_start(conn, prior_exercise[0]), prior_end
            ),
            "to": exercise_end(conn, prior_end),
        }

    # Whether the N-1 column is the one published (the identification's dcl:m1).  An
    # imported column is only when the import recorded every section the deposit
    # prints again; komptine's own N-1 (ensure_prior_override) is the books'.  A
    # BNB-filed year keeps the answer it was deposited with.
    prior_year_gaps: list[str] = []
    prior_year_identical: bool | None = None
    if not first_fiscal_year:
        prior_year_identical = bool(prior_override)
        if imported_prior and not bnb_filed:
            prior_year_gaps = prior_override_gaps(
                prior_override,
                schema=schema,
                social_balance=bool(bs11_filing) and not bs11_filing.get("sans_objet"),
            )
            prior_year_identical = not prior_year_gaps
            warnings.extend(
                M_("N-1 column not the filing's: {gap}", gap=gap) for gap in prior_year_gaps
            )

    result = {
        "model": model,
        "schema": schema,
        "legal_form": legal_form,
        "bnb_filed": bnb_filed,
        # The year-end debt-maturity reassessment: read from the
        # SAME passiva the deposit prints, so the gate and the figures agree.
        "debt_maturity": debt_maturity_status(
            conn, year, passiva=passiva_current, debts_note=debts_filing
        ).to_dict(),
        # An SRL's apport still on a capital account 10x — read as 110, and
        # gating the export of an unfiled year (``legacy_capital_apport``).
        "legacy_apport": {
            code: str(balance) for code, balance in legacy_capital_apport(apport_rows).items()
        }
        if legal_form == "app" and not _is_partnership(conn)
        else {},
        "pnl_disclose_turnover": load_pnl_disclosure(conn, year),
        "entity": {
            "enterprise_number": enterprise_number,
            "name": company_name,
            "legal_form": default_legal,
        },
        "identification": identification,
        "directors": directors,
        "accountant_verified": accountant_verified,
        "financial_year": {"from": declared_from, "to": exercise_end(conn, year)},
        "prior_year": prior_year,
        "prior_year_identical": prior_year_identical,
        "prior_year_gaps": prior_year_gaps,
        "first_fiscal_year": first_fiscal_year,
        "sections": sects,
        "social_joint_committees": joint_committees,
        "related_text": related_text,
        "7.1": participations,
        "7.2": unlimited_liability,
        "sections_sans_objet": sans_objet,
        "warnings": warnings,
    }
    return result


# ---------------------------------------------------------------------------
# XBRL generation
# ---------------------------------------------------------------------------

_XBRL_NS = "http://www.xbrl.org/2003/instance"
_LINK_NS = "http://www.xbrl.org/2003/linkbase"
_XLINK_NS = "http://www.w3.org/1999/xlink"
_XBRLDI_NS = "http://xbrl.org/2006/xbrldi"
_ISO4217_NS = "http://www.xbrl.org/2003/iso4217"

_DIM_NAMESPACES = {
    "aln": "http://www.nbb.be/be/fr/cbso/dict/dom/aln",
    "bas": "http://www.nbb.be/be/fr/cbso/dict/dom/bas",
    "bkd": "http://www.nbb.be/be/fr/cbso/dict/dom/bkd",
    "bnf": "http://www.nbb.be/be/fr/cbso/dict/dom/bnf",
    "ctc": "http://www.nbb.be/be/fr/cbso/dict/dom/ctc",
    "dcl": "http://www.nbb.be/be/fr/cbso/dict/dom/dcl",
    "dim": "http://www.nbb.be/be/fr/cbso/dict/dim",
    "evt": "http://www.nbb.be/be/fr/cbso/dict/dom/evt",
    "gtd": "http://www.nbb.be/be/fr/cbso/dict/dom/gtd",
    "gdr": "http://www.nbb.be/be/fr/cbso/dict/dom/gdr",
    "wrg": "http://www.nbb.be/be/fr/cbso/dict/dom/wrg",
    "epc": "http://www.nbb.be/be/fr/cbso/dict/dom/epc",
    "dgl": "http://www.nbb.be/be/fr/cbso/dict/dom/dgl",
    "pfc": "http://www.nbb.be/be/fr/cbso/dict/dom/pfc",
    "cvt": "http://www.nbb.be/be/fr/cbso/dict/dom/cvt",
    "hrs": "http://www.nbb.be/be/fr/cbso/dict/dom/hrs",
    "mmt": "http://www.nbb.be/be/fr/cbso/dict/dom/mmt",
    "mdp": "http://www.nbb.be/be/fr/cbso/dict/dom/mdp",
    "open": "http://www.nbb.be/be/fr/cbso/dict/dom/open",
    "met": "http://www.nbb.be/be/fr/cbso/dict/met",
    "ntr": "http://www.nbb.be/be/fr/cbso/dict/dom/ntr",
    "part": "http://www.nbb.be/be/fr/cbso/dict/dom/part",
    "prd": "http://www.nbb.be/be/fr/cbso/dict/dom/prd",
    "psn": "http://www.nbb.be/be/fr/cbso/dict/dom/psn",
    "qlt": "http://www.nbb.be/be/fr/cbso/dict/dom/qlt",
    "rls": "http://www.nbb.be/be/fr/cbso/dict/dom/rls",
    "rsn": "http://www.nbb.be/be/fr/cbso/dict/dom/rsn",
    "rst": "http://www.nbb.be/be/fr/cbso/dict/dom/rst",
    "rut": "http://www.nbb.be/be/fr/cbso/dict/dom/rut",
    "spec": "http://www.nbb.be/be/fr/cbso/dict/dom/spec",
    "spu": "http://www.nbb.be/be/fr/cbso/dict/dom/spu",
    "sts": "http://www.nbb.be/be/fr/cbso/dict/dom/sts",
    "typ": "http://www.nbb.be/be/fr/cbso/dict/dom/typ",
    "wkr": "http://www.nbb.be/be/fr/cbso/dict/dom/wkr",
}

_TAXONOMY_VERSIONS = ("23.0", "25.0", "26.0")


def _taxonomy_version_for_year(year: int) -> str:
    """BNB model version by fiscal-year closing date: v23.0 before 2024-01-01,
    v25.0 for FY 2024, v26.0 for FY 2025 and later. (The BNB deposit validator
    rejects 26.0 for a 2024 exercise — it requires 25.0.x.)"""
    if year < 2024:
        return "23.0"
    if year == 2024:
        return "25.0"
    return "26.0"


def _enum_namespaces(version: str) -> dict[str, str]:
    return {
        "atc-enum": f"http://www.nbb.be/be/fr/cbso/{version}/enum/atc-enum",
        "pcd-enum": f"http://www.nbb.be/be/fr/cbso/{version}/enum/pcd-enum",
        "cty-enum": f"http://www.nbb.be/be/fr/cbso/{version}/enum/cty-enum",
        "lgf-enum": f"http://www.nbb.be/be/fr/cbso/{version}/enum/lgf-enum",
        "jcc-enum": f"http://www.nbb.be/be/fr/cbso/{version}/enum/jcc-enum",
        "atc": "http://www.nbb.be/be/fr/cbso/dict/dom/atc",
        "pcd": "http://www.nbb.be/be/fr/cbso/dict/dom/pcd",
        "cty": "http://www.nbb.be/be/fr/cbso/dict/dom/cty",
        "lgf": "http://www.nbb.be/be/fr/cbso/dict/dom/lgf",
        "jcc": "http://www.nbb.be/be/fr/cbso/dict/dom/jcc",
    }


@dataclass(frozen=True)
class LegalForm:
    """A CSA legal form the company models can deposit (``lgf-enum:list2``).

    ``code`` is the lgf member the identification's legal-form fact carries, and the
    value komptine stores; ``model`` is the CBSO model family (``kap``: with capital,
    ``app``: without); ``aliases`` are the full names (fr, nl, en) and the other
    spellings a person may type.
    """

    code: str
    model: str
    fr: str
    nl: str
    aliases: tuple[str, ...]
    #: A société en nom collectif or en commandite: the forms art. 3:9 CSA names.
    partnership: bool = False


#: The legal forms komptine's annual accounts (micro and abridged, kap and app) cover —
#: the ONE list the CLI, the dashboard and the emitters share.  Associations and
#: foundations file other models (m04/m05/m08), which komptine does not produce.
LEGAL_FORMS: tuple[LegalForm, ...] = (
    LegalForm(
        code="m014",
        model="kap",
        fr="SA",
        nl="NV",
        aliases=("Société anonyme", "Naamloze vennootschap", "Public limited company", "PLC"),
    ),
    LegalForm(
        code="m027",
        model="kap",
        fr="SE",
        nl="SE",
        aliases=(
            "Société européenne",
            "Europese vennootschap",
            "European company",
            "Societas Europaea",
        ),
    ),
    LegalForm(
        code="m610",
        model="app",
        fr="SRL",
        nl="BV",
        aliases=(
            "Société à responsabilité limitée",
            "Besloten vennootschap",
            "Private limited company",
            "Private limited liability company",
            "Ltd",
        ),
    ),
    LegalForm(
        code="m706",
        model="app",
        fr="SC",
        nl="CV",
        aliases=("Société coopérative", "Coöperatieve vennootschap", "Cooperative company"),
    ),
    LegalForm(
        code="m011",
        model="app",
        fr="SNC",
        nl="VOF",
        aliases=(
            "Société en nom collectif",
            "Vennootschap onder firma",
            "General partnership",
            "GP",
        ),
        partnership=True,
    ),
    LegalForm(
        code="m612",
        model="app",
        fr="SComm",
        nl="CommV",
        aliases=(
            "Société en commandite",
            "Commanditaire vennootschap",
            "Limited partnership",
            "LP",
            "Comm.V",
        ),
        partnership=True,
    ),
)
_LEGAL_FORMS_BY_CODE: dict[str, LegalForm] = {form.code: form for form in LEGAL_FORMS}

#: Pre-CSA spellings of a form the CSA converted by law into one of LEGAL_FORMS: an
#: SPRL/BVBA is an SRL/BV (on 1 January 2024 at the latest), the SCS became the
#: SComm.  Recorded as the current form, which is the only one the deposit's list
#: admits (its lgf:m015 SPRL member is list1-only: Arelle rejects it on list2).
_PRE_CSA_LEGAL_FORMS: dict[str, str] = {
    "sprl": "m610",
    "bvba": "m610",
    "sprlu": "m610",
    "ebvba": "m610",
    "société privée à responsabilité limitée": "m610",
    "besloten vennootschap met beperkte aansprakelijkheid": "m610",
    "scs": "m612",
    "société en commandite simple": "m612",
    "gewone commanditaire vennootschap": "m612",
}

#: Spellings komptine refuses to record, with the reason: forms the CSA abolished
#: without a single successor, and associations (another model).
_REFUSED_LEGAL_FORMS: dict[str, str] = {
    **dict.fromkeys(
        ("scrl", "cvba", "scri", "cvoa", "société coopérative à responsabilité limitée"),
        "the CSA turned the cooperative with limited liability into an SC (CV) or, when it is"
        " no cooperative, an SRL (BV): record its current form",
    ),
    **dict.fromkeys(
        (
            "sca",
            "comm.va",
            "société en commandite par actions",
            "commanditaire vennootschap op aandelen",
        ),
        "the CSA abolished the SCA (Comm.VA): record the company's current form",
    ),
    **dict.fromkeys(
        ("asbl", "vzw", "association sans but lucratif", "vereniging zonder winstoogmerk"),
        "an association files the associations' model, which {name} does not produce",
    ),
}


def _legal_form_spellings(form: LegalForm) -> tuple[str, ...]:
    return (form.code, form.fr, form.nl, *form.aliases)


def resolve_legal_form(value: str) -> LegalForm:
    """The legal form a person typed: a fr/nl/en abbreviation or full name, or the code.

    A pre-CSA SPRL/BVBA (or SCS) resolves to the form the CSA converted it into;
    anything the deposit cannot carry is refused, with the reason.
    """
    text = " ".join(str(value).split())
    key = text.casefold()
    for form in LEGAL_FORMS:
        if key in {spelling.casefold() for spelling in _legal_form_spellings(form)}:
            return form
    if key in _PRE_CSA_LEGAL_FORMS:
        return _LEGAL_FORMS_BY_CODE[_PRE_CSA_LEGAL_FORMS[key]]
    if key in _REFUSED_LEGAL_FORMS:
        reason = _REFUSED_LEGAL_FORMS[key].format(name=display_name())
        raise ValidationError(f"legal form {value!r}: {reason}")
    known = ", ".join(f"{form.fr}/{form.nl}" for form in LEGAL_FORMS)
    raise ValidationError(f"legal form {value!r}: one the company models cover ({known})")


def legal_form_label(value: str, lang: str) -> str:
    """How the deposit shows a stored legal form.

    A code (what komptine records) reads as its abbreviation in the filing language; a
    spelling recorded before the codes (``SRL``, ``Naamloze vennootschap``) is shown
    as recorded, so a deposit already made regenerates unchanged.
    """
    form = _LEGAL_FORMS_BY_CODE.get(value.strip())
    if form is None:
        return value
    return form.nl if lang == "nl" else form.fr


def legal_form_code(value: str) -> str | None:
    """The lgf member a stored legal form is emitted as, or None when it names none."""
    text = value.strip()
    if re.fullmatch(r"m\d{3}", text):
        return text
    return _LGF_CODES.get(text.lower())


def _is_partnership(conn: Connection) -> bool:
    from komptine.company import is_partnership

    return is_partnership(conn)


def company_model(conn: Connection) -> str:
    """The company's CBSO model family, ``kap`` or ``app`` — the one every export uses.

    ``company_info.legal_form`` (``kap`` by default);
    the exports read a missing or unknown value as ``kap``, so does this.
    A sole proprietor has no CBSO model.
    """
    require_corporate(conn)
    row = conn.execute("SELECT value FROM company_info WHERE key = 'legal_form'").fetchone()
    if row is not None and row["value"] in ("kap", "app"):
        return row["value"]
    return "kap"


# The emitter's reading of every legal form ever stored: the codes, the spellings of
# LEGAL_FORMS, and the spellings recorded before the codes existed.  Codes are the
# lgf-enum LIST2 vocabulary — the 20-member coarse list the identification's
# lgf-enum:list2 fact is domain-restricted to (SRL/BV = m610, SC = m706, commandites
# = m612).  The KBO/list1 codes (m015…) are NOT valid there — Arelle: "enumeration
# lgf:m015 is not in the domain of lgf-enum:list2".  The spellings below keep the
# member they emit (an SCA or an ASBL recorded earlier still reads the same);
# only the writers refuse them (resolve_legal_form).
_LGF_CODES_RAW = {
    # Abbreviations
    "NV": "m014",
    "SA": "m014",
    "BV": "m610",
    "SRL": "m610",
    "BVBA": "m610",
    "SPRL": "m610",
    "CV": "m706",
    "SC": "m706",
    "VOF": "m011",
    "SNC": "m011",
    "Comm.V": "m612",
    "SCS": "m612",
    "Comm.VA": "m612",
    "SCA": "m612",
    "VZW": "m017",
    "ASBL": "m017",
    "SE": "m027",
    # Full Dutch names
    "Naamloze vennootschap": "m014",
    "Besloten vennootschap": "m610",
    "Besloten vennootschap met beperkte aansprakelijkheid": "m610",
    "Coöperatieve vennootschap": "m706",
    "Vennootschap onder firma": "m011",
    "Gewone commanditaire vennootschap": "m612",
    "Commanditaire vennootschap op aandelen": "m612",
    "Vereniging zonder winstoogmerk": "m017",
    "Europese vennootschap": "m027",
    # Full French names
    "Société anonyme": "m014",
    "Société à responsabilité limitée": "m610",
    # The pre-CSA SPRL, like its abbreviation: m015 is list1-only, which Arelle refuses
    # on list2 — no deposit can ever have carried it.
    "Société privée à responsabilité limitée": "m610",
    "Société coopérative": "m706",
    "Société en nom collectif": "m011",
    "Société en commandite simple": "m612",
    "Société en commandite par actions": "m612",
    "Association sans but lucratif": "m017",
    "Société européenne": "m027",
}
# Case-insensitive lookup: normalize all keys to lowercase
_LGF_CODES = {
    **{
        spelling.lower(): form.code
        for form in LEGAL_FORMS
        for spelling in _legal_form_spellings(form)
    },
    **{k.lower(): v for k, v in _LGF_CODES_RAW.items()},
}


# Director functions.  The export form stores a language-neutral SLUG
# (``bestuurder``, ``gedelegeerd_bestuurder``, …) — see the ``dir_function``
# select in ``templates/export.html``.  The slug is an internal key, never
# prose: emitted verbatim it would put the Dutch word "bestuurder" in the
# Fonction column of a French filing.  Render it in the filing language.
#
# ⛔ The spellings below are PINNED, so a regenerated export of a filed year
# still reproduces the filed instance byte-for-byte — the control that proves
# the dashboard equals the filing:
#   * ``bestuurder`` lowercase in nl — the bare slug, which reads as the Dutch word;
#   * ``Administrateur`` capitalised in fr.
# The nl/fr casing therefore differs.  That asymmetry is deliberate: correcting
# it is cosmetic, breaking byte-identity with a filed deposit is not.
_DIRECTOR_FUNCTIONS: dict[str, tuple[str, str]] = {
    "bestuurder": ("bestuurder", "Administrateur"),
    "gedelegeerd_bestuurder": ("gedelegeerd bestuurder", "Administrateur délégué"),
    "voorzitter": ("voorzitter", "Président"),
    "zaakvoerder": ("zaakvoerder", "Gérant"),
}

# Legacy free text (typed before the select existed, in either language) maps
# back onto the same slugs, so it too follows the filing language.
_DIRECTOR_FUNCTION_ALIASES: dict[str, str] = {
    label.lower(): slug for slug, labels in _DIRECTOR_FUNCTIONS.items() for label in (slug, *labels)
}


def director_function_label(value: str, lang: str) -> str:
    """A director's function rendered in the filing language.

    Accepts the stored slug or legacy free text in either language.  Anything
    unrecognised is returned VERBATIM — a filer who typed a function komptine has
    no slug for ("administrateur-délégué à la gestion journalière") must see
    their own words in the deposit, never a silent substitution.
    """
    slug = _DIRECTOR_FUNCTION_ALIASES.get(value.strip().lower())
    if slug is None:
        return value
    nl, fr = _DIRECTOR_FUNCTIONS[slug]
    return nl if lang == "nl" else fr


# Identification-table row labels for the iXBRL rendering.  Every other section
# picks its heading off ``lang``, so a French filing does not open on a Dutch
# table (no hard-coded "Ondernemingsnummer", "Nr." or slash-pairs).  Presentation
# only — no tagged fact carries these strings.
_IDENT_LABELS: dict[str, tuple[str, str]] = {
    "enterprise_number": ("Ondernemingsnummer", "Numéro d'entreprise"),
    "name": ("Naam", "Dénomination"),
    "legal_form": ("Rechtsvorm", "Forme juridique"),
    "street": ("Straat", "Rue"),
    "street_number": ("Nr.", "N°"),
    "postal_code": ("Postcode", "Code postal"),
    "city": ("Gemeente", "Commune"),
    "country": ("Land", "Pays"),
    "court": ("RPR", "RPM"),
    "approval_date": ("AV datum", "Date AG"),
    "deposit_date": ("Datum neerlegging", "Date de dépôt"),
    "fy_from": ("Boekjaar van", "Exercice du"),
    "fy_to": ("Boekjaar tot", "Exercice au"),
    "prior_fy_from": ("Vorig boekjaar van", "Exercice précédent du"),
    "prior_fy_to": ("Vorig boekjaar tot", "Exercice précédent au"),
}


def _ident_label(key: str, lang: str) -> str:
    nl, fr = _IDENT_LABELS[key]
    return nl if lang == "nl" else fr


def _schema_ref(schema: str, legal_form: str, version: str, *, full: bool = False) -> str:
    """Model entry point.  ``full=True`` selects the -f variant, which is the
    only one importing the bilan social section (s.11/s.12) — the default -a
    (abbreviated) entry point stops at the section-6 annexes."""
    model_codes = {
        ("micro", "kap"): "m07",
        ("micro", "app"): "m87",
        ("abridged", "kap"): "m01",
        ("abridged", "app"): "m81",
    }
    code = model_codes[(schema, legal_form)]
    variant = "f" if full else "a"
    return f"http://www.nbb.be/be/fr/cbso/fws/{version}/mod/{code}/{code}-{variant}.xsd"


def _has_social_data(data: dict) -> bool:
    """Whether the computed annual accounts carry any bilan-social content."""
    social = data.get("sections", {}).get("social", {})
    if any(Decimal(v) != ZERO for v in social.values()):
        return True
    return bool(data.get("social_joint_committees"))


def _needs_full_entry_point(data: dict) -> bool:
    """Whether the deposit needs the ``-f`` model entry point.

    The abbreviated ``-a`` entry point stops at the section-6 annexes; the
    bilan social (s.11/s.12) and the «Conflits d'intérêts et contrats» text
    (s.13 micro / s.14 abridged) exist only in ``-f``.  A filing without either
    stays on ``-a`` — byte-identical to what komptine always emitted for it.
    """
    if _has_social_data(data):
        return True
    return bool(annex_text(data.get("sections", {}), "conflicts_of_interest"))


_MODEL_NAMES = {
    ("micro", "kap"): "MIC-kap",
    ("micro", "app"): "MIC-app",
    ("abridged", "kap"): "VKT-kap",
    ("abridged", "app"): "VKT-app",
}

_LEGAL_FORM_LABELS = {
    "kap": "NV",
    "app": "BV",
}

# Sections 7.1–16 exist in all schemas (micro, abridged, full) per BNB taxonomy (s.*.ef.xsd).
# They are "le cas échéant" (if applicable) and rendered with sans-objet checkboxes.
_ENTITY_SCHEME = "http://www.fgov.be"


def _identification_declarations(data: dict) -> list[tuple[str, bool]]:
    """The identification page's yes/no answers, as ``(dcl member, answer)``.

    Pinned against ``sect/s.01.00.1-rend.xml`` and its labels (taxonomies 23.0, 25.0,
    26.0 alike):

    * ``dcl:m1`` « Les montants relatifs à l'exercice précédent sont-ils identiques à
      ceux publiés antérieurement ? » — yes unless ``prior_year_identical`` is False;
    * ``dcl:m2`` « S'agit-il d'un dépôt rectificatif … ? » — komptine prepares no
      corrective deposit: no;
    * ``dcl:m39`` « Est-ce une société en liquidation ? » — komptine models no
      liquidation: no.

    dcl:m39 is never the comparatives' answer: comparatives that differ would
    declare the company in liquidation while dcl:m1 still said "identical".  A
    first exercise (None) answers dcl:m1 yes and gives no dcl:m39.
    """
    identical = data.get("prior_year_identical")
    answers = [("dcl:m1", identical is not False), ("dcl:m2", False)]
    if identical is not None:
        answers.append(("dcl:m39", False))
    return answers


def _validate_identification_for_xbrl(data: dict) -> None:
    """Raise ValidationError if ``data`` lacks the mandatory filing identity.

    Guards ``write_xbrl`` against emitting an iXBRL that Arelle rejects for
    empty-string identity fields (which the emitter silently omits).  Checks the
    identification section, the directors, and — for a non-first fiscal year —
    that the prior figures are present.
    """
    missing = _identification_missing(data.get("identification"))

    directors = data.get("directors") or []
    if not directors:
        missing.append("directors: au moins un administrateur requis")
    else:
        for idx, director in enumerate(directors, start=1):
            for field in REQUIRED_DIRECTOR_FIELDS:
                if not str(director.get(field, "") or "").strip():
                    missing.append(f"director #{idx}: {field}")

    if not data.get("first_fiscal_year") and not data.get("prior_year_identical"):
        # compute_annual_accounts names what keeps the N-1 column from being the filing's.
        gaps = data.get("prior_year_gaps") or []
        missing.append("prior_override (année N-1)" + (f": {'; '.join(gaps)}" if gaps else ""))

    # Debt maturity: compute_annual_accounts carries the status;
    # a hand-built dict without it is not gated, a filed year never is.
    debt_maturity = data.get("debt_maturity")
    if debt_maturity and not data.get("bnb_filed"):
        missing.extend(debt_maturity.get("missing", []))

    # Same posture for an SRL's apport still on 10x (``legacy_capital_apport``).
    if data.get("legacy_apport") and not data.get("bnb_filed"):
        year = int(data["financial_year"]["to"][:4])
        missing.extend(legacy_apport_missing(year, data["legacy_apport"]))

    if missing:
        raise ValidationError(
            "BNB identification incomplete — cannot generate iXBRL "
            "(Arelle would reject it). Missing: " + ", ".join(missing)
        )


def write_xbrl(
    data: dict,
    output_path: Path,
    enterprise_number: str | None = None,
    language: str = "nl",
    schema: str = "micro",
    legal_form: str = "kap",
    taxonomy_version: str | None = None,
    *,
    allow_incomplete: bool = False,
) -> None:
    """Write a BNB XBRL instance document.

    With ``allow_incomplete=False`` (default) the identification section, the
    directors, and (for a non-first fiscal year) the prior figures are validated
    first — any gap raises ``ValidationError`` with the full missing-field list,
    so an iXBRL Arelle would reject for missing identity is never produced.
    ``allow_incomplete=True`` restores the emit-whatever's-there behaviour.
    """
    if not allow_incomplete:
        _validate_identification_for_xbrl(data)

    if enterprise_number is None:
        enterprise_number = data["entity"]["enterprise_number"]

    ent_num = enterprise_number.replace(".", "")

    if taxonomy_version is None:
        year = int(data["financial_year"]["to"][:4])
        taxonomy_version = _taxonomy_version_for_year(year)

    enum_ns_map = _enum_namespaces(taxonomy_version)
    schema_href = _schema_ref(
        schema, legal_form, taxonomy_version, full=_needs_full_entry_point(data)
    )

    # Register namespaces for clean output
    for prefix, uri in _DIM_NAMESPACES.items():
        ET.register_namespace(prefix, uri)
    ET.register_namespace("", _XBRL_NS)
    ET.register_namespace("link", _LINK_NS)
    ET.register_namespace("xlink", _XLINK_NS)
    ET.register_namespace("xbrldi", _XBRLDI_NS)
    ET.register_namespace("iso4217", _ISO4217_NS)
    ET.register_namespace("open", _DIM_NAMESPACES["open"])
    for prefix, uri in enum_ns_map.items():
        ET.register_namespace(prefix, uri)

    xbrl = ET.Element(f"{{{_XBRL_NS}}}xbrl")
    xbrl.set("xml:lang", language)

    # Schema reference
    schema_ref = ET.SubElement(xbrl, f"{{{_LINK_NS}}}schemaRef")
    schema_ref.set(f"{{{_XLINK_NS}}}type", "simple")
    schema_ref.set(f"{{{_XLINK_NS}}}href", schema_href)

    year = int(data["financial_year"]["to"][:4])
    instant = f"{year}-12-31"

    # Build contexts and facts
    ctx_counter = [0]
    fact_counter = [0]
    contexts: dict[str, ET.Element] = {}

    def _get_or_create_context(
        dims: dict[str, str],
        typed_dims: dict[str, str] | None = None,
    ) -> str:
        key = tuple(sorted(dims.items()))
        if typed_dims:
            key = key + ("_typed",) + tuple(sorted(typed_dims.items()))
        key_str = str(key)
        if key_str in contexts:
            return contexts[key_str].get("id")

        ctx_counter[0] += 1
        ctx_id = f"c{ctx_counter[0]}"

        ctx = ET.SubElement(xbrl, f"{{{_XBRL_NS}}}context")
        ctx.set("id", ctx_id)

        entity = ET.SubElement(ctx, f"{{{_XBRL_NS}}}entity")
        ident = ET.SubElement(entity, f"{{{_XBRL_NS}}}identifier")
        ident.set("scheme", _ENTITY_SCHEME)
        ident.text = ent_num

        period = ET.SubElement(ctx, f"{{{_XBRL_NS}}}period")
        inst = ET.SubElement(period, f"{{{_XBRL_NS}}}instant")
        inst.text = instant

        if dims or typed_dims:
            scenario = ET.SubElement(ctx, f"{{{_XBRL_NS}}}scenario")
            for dim_key, member_val in sorted(dims.items()):
                em = ET.SubElement(scenario, f"{{{_XBRLDI_NS}}}explicitMember")
                em.set("dimension", f"dim:{dim_key}")
                em.text = member_val
            for dim_key, val in sorted((typed_dims or {}).items()):
                tm = ET.SubElement(scenario, f"{{{_XBRLDI_NS}}}typedMember")
                tm.set("dimension", f"dim:{dim_key}")
                # A tuple names the typed element ("id" for open:id rows,
                # e.g. the commissions paritaires); plain strings keep the
                # historical open:str element.
                elem, text = val if isinstance(val, tuple) else ("str", val)
                typed_el = ET.SubElement(tm, f"{{{_DIM_NAMESPACES['open']}}}{elem}")
                typed_el.text = text

        contexts[key_str] = ctx
        return ctx_id

    def _add_fact(
        rubric: str,
        value: Decimal | str,
        dims: dict[str, str],
        is_signed: bool = False,
    ) -> None:
        ctx_id = _get_or_create_context(dims)
        fact_counter[0] += 1
        fact_id = f"f{fact_counter[0]}"

        metric = _METRIC_OVERRIDES.get(rubric)
        if metric:
            fact = ET.SubElement(xbrl, f"{{{_DIM_NAMESPACES['met']}}}{metric}")
            fact.set("contextRef", ctx_id)
            fact.set("id", fact_id)
            fact.set("decimals", "0")
            fact.set("unitRef", "PURE")
            fact.text = str(int(Decimal(str(value))))
        else:
            met = "am2" if is_signed else "am1"
            fact = ET.SubElement(xbrl, f"{{{_DIM_NAMESPACES['met']}}}{met}")
            fact.set("contextRef", ctx_id)
            fact.set("id", fact_id)
            fact.set("decimals", "2")
            fact.set("unitRef", "EUR")
            fact.text = str(Decimal(str(value)).quantize(Decimal("0.01")))

    def _emit_section(
        section_data: dict[str, str],
        dims_map: dict[str, dict[str, str]],
        period_member: str = "prd:m1",
        part_member: str = "part:m1",
    ) -> None:
        for rubric, val_str in section_data.items():
            val = Decimal(val_str)
            if val == ZERO:
                continue
            if rubric not in dims_map:
                continue
            is_signed = rubric in _SIGNED_RUBRICS
            if not is_signed and val < ZERO:
                continue

            rubric_dims = dims_map[rubric]
            full_dims = dict(rubric_dims)

            part_override = _PART_OVERRIDES.get(rubric)
            if part_override:
                full_dims["part"] = part_override
            elif "part" not in full_dims:
                full_dims["part"] = part_member

            if "prd" not in full_dims:
                full_dims["prd"] = period_member

            _add_fact(rubric, val, full_dims, is_signed=is_signed)

    def _emit_bs11(section_data: dict[str, str], joint_committees: list[str]) -> None:
        """Emit the bilan social with its taxonomy-verified coordinates.

        Every cell carries its own concept (met:dec1/int3/int4/am1/am2) and a
        full explicit-dimension coordinate from ``_BS11_CELLS``; the
        commissions paritaires are typed open:id rows (met:str2 + a
        jcc-enum:list1 fact for numbers the enum knows).
        """
        for key, val_str in section_data.items():
            cell = _BS11_CELLS.get(key)
            if cell is None:
                continue
            val = Decimal(val_str)
            if val == ZERO:
                continue
            if val < ZERO:
                raise ValidationError(f"bilan social {key}: valeur négative {val_str}")
            concept, dims = cell
            ctx_id = _get_or_create_context(dims)
            fact_counter[0] += 1
            fact = ET.SubElement(xbrl, f"{{{_DIM_NAMESPACES['met']}}}{concept}")
            fact.set("contextRef", ctx_id)
            fact.set("id", f"f{fact_counter[0]}")
            if concept in ("am1", "am2"):
                fact.set("decimals", "2")
                fact.set("unitRef", "EUR")
                fact.text = str(val.quantize(Decimal("0.01")))
            elif concept in ("int3", "int4"):
                if val != val.to_integral_value():
                    raise ValidationError(
                        f"bilan social {key}: entier requis, reçu {val_str} "
                        f"(les heures se déclarent arrondies à l'unité)"
                    )
                fact.set("decimals", "5")
                fact.set("unitRef", "PURE")
                fact.text = str(int(val))
            else:  # dec1 — one decimal place
                fact.set("decimals", "5")
                fact.set("unitRef", "PURE")
                quantized = val.quantize(Decimal("0.1"))
                if quantized != val:
                    raise ValidationError(
                        f"bilan social {key}: une décimale au plus, reçu {val_str}"
                    )
                fact.text = format(quantized.normalize(), "f")
        for idx, cp in enumerate(joint_committees, start=1):
            dims = {"bas": "bas:m110", "part": "part:m8"}
            typed = {"open": ("id", str(idx))}
            ctx_id = _get_or_create_context(dims, typed)
            fact_counter[0] += 1
            fact = ET.SubElement(xbrl, f"{{{_DIM_NAMESPACES['met']}}}str2")
            fact.set("contextRef", ctx_id)
            fact.set("id", f"f{fact_counter[0]}")
            fact.text = cp
            if cp in _JCC_ENUM_MEMBERS:
                fact_counter[0] += 1
                enum_fact = ET.SubElement(xbrl, f"{{{enum_ns_map['jcc-enum']}}}list1")
                enum_fact.set("contextRef", ctx_id)
                enum_fact.set("id", f"f{fact_counter[0]}")
                enum_fact.text = f"jcc:m{cp}"

    sections = data["sections"]

    # BS Assets — current + prior
    _emit_section(sections["3.1"], _BS_ASSETS_DIMS, "prd:m1", "part:m1")
    _emit_section(sections["3.1_prior"], _BS_ASSETS_DIMS, "prd:m2", "part:m1")

    # BS Passiva — current + prior
    passiva_dims = _BS_PASSIVA_DIMS if legal_form == "kap" else _BS_PASSIVA_DIMS_APP
    _emit_section(sections["3.2"], passiva_dims, "prd:m1", "part:m3")
    _emit_section(sections["3.2_prior"], passiva_dims, "prd:m2", "part:m3")

    # P&L — current + prior. The BNB micro + abridged (VKT) income statements let
    # the filer either FOLD turnover (70) and cost of sales (60/61) into the
    # confidential gross margin (rubric 9900) — the default — or DISCLOSE the two
    # rubrics explicitly, exactly as the schéma complet always does and as some
    # deposited micro accounts (m07-a) do. The choice is per-filing (two
    # micro filers in the same taxonomy diverge), carried on ``data`` from
    # compute_annual_accounts (bnb_filing_data section "pnl_disclosure"). Folded
    # rubrics are simply omitted; _emit_section already skips the zero prior year.
    _marge_brute_folded = set() if data.get("pnl_disclose_turnover") else {"70", "60/61"}
    _emit_section(
        {k: v for k, v in sections["4"].items() if k not in _marge_brute_folded},
        _PNL_DIMS,
        "prd:m1",
        "part:m4",
    )
    _emit_section(
        {k: v for k, v in sections["4_prior"].items() if k not in _marge_brute_folded},
        _PNL_DIMS,
        "prd:m2",
        "part:m4",
    )

    # Appropriation — current + prior
    _emit_section(sections["5"], _APPROP_DIMS, "prd:m1", "part:m5")
    if sections.get("5_prior"):
        _emit_section(sections["5_prior"], _APPROP_DIMS, "prd:m2", "part:m5")

    # Fixed assets — current year + prior year (P-suffix rubrics)
    _emit_section(sections["6.1.1"], _FA_IVA_DIMS, "prd:m1", "part:m6")
    _emit_section(sections.get("6.1.1_prior", {}), _FA_IVA_DIMS, "prd:m2", "part:m6")
    _emit_section(sections["6.1.2"], _FA_MVA_DIMS, "prd:m1", "part:m6")
    _emit_section(sections.get("6.1.2_prior", {}), _FA_MVA_DIMS, "prd:m2", "part:m6")
    _emit_section(sections["6.1.3"], _FA_FVA_DIMS, "prd:m1", "part:m6")
    _emit_section(sections.get("6.1.3_prior", {}), _FA_FVA_DIMS, "prd:m2", "part:m6")
    # Annex sections (neutral keys)
    cap_dims = (
        _CAPITAL_DIMS
        if legal_form == "kap"
        else {k: v for k, v in _CAPITAL_DIMS.items() if k in _CAPITAL_CODES_APP}
    )
    _emit_section(sections["capital"], cap_dims, "prd:m1", "part:m6")
    _emit_section(sections["debts"], _DEBTS_MATURITY_DIMS, "prd:m1", "part:m6")
    _emit_section(sections["debts"], _DEBTS_GUARANTEED_DIMS, "prd:m1", "part:m6")
    # Non-recurring result breakdown (66/76 + their A/B splits) — section 6.4.
    # The abridged taxonomy carries this and runs the consistency check
    # 66 = (66A) + (66B), so the breakdown must be emitted (FY2024 v25.0 model).
    # The 6.4 results annex exists only in the ABRIDGED model: the micro
    # taxonomy carries the non-recurring 66A/76A splits inside the P&L part
    # (part:m4 — _PNL_DIMS already emits them there), and no part:m6 results
    # hypercube exists in m07/m87, so emitting these facts for micro produced
    # dimensionally invalid facts (Arelle rejected them on a micro filing).
    if schema == "abridged":
        _emit_section(sections["results"], _RESULTS_DIMS, "prd:m1", "part:m6")
        _emit_section(sections["results_prior"], _RESULTS_DIMS, "prd:m2", "part:m6")
    _emit_section(sections.get("related", {}), _RELATED_ENTERPRISES_DIMS, "prd:m1", "part:m6")

    # Off-balance sheet (both schemas)
    _emit_section(sections.get("obs", {}), _OBS_DIMS, "prd:m1", "part:m6")

    # CSA info (current + prior)
    _emit_section(sections["csa"], _CSA_DIMS, "prd:m1", "part:m6")
    _emit_section(sections["csa_prior"], _CSA_DIMS, "prd:m2", "part:m6")

    # Social balance
    _emit_bs11(sections.get("social", {}), data.get("social_joint_committees") or [])

    # Identification facts (section 1)
    met_ns = _DIM_NAMESPACES["met"]

    def _add_str(
        value: str,
        dims: dict[str, str],
        typed_dims: dict[str, str] | None = None,
        element: str = "str2",
    ) -> None:
        # ``str2`` is pfs-dt:nonEmptyTokenStringItemType — a TOKEN, so newlines
        # are normalised away.  The free-text annex pages are ``str1``
        # (xbrli:stringItemType), which keeps the paragraphs.
        ctx_id = _get_or_create_context(dims, typed_dims)
        fact_counter[0] += 1
        f = ET.SubElement(xbrl, f"{{{met_ns}}}{element}")
        f.set("contextRef", ctx_id)
        f.set("id", f"f{fact_counter[0]}")
        f.text = value

    def _add_date(
        value: str,
        dims: dict[str, str],
    ) -> None:
        ctx_id = _get_or_create_context(dims)
        fact_counter[0] += 1
        f = ET.SubElement(xbrl, f"{{{met_ns}}}dte1")
        f.set("contextRef", ctx_id)
        f.set("id", f"f{fact_counter[0]}")
        f.text = value

    def _add_enum(
        ns_prefix: str,
        value: str,
        dims: dict[str, str],
        typed_dims: dict[str, str] | None = None,
        element: str = "list1",
    ) -> None:
        ctx_id = _get_or_create_context(dims, typed_dims)
        fact_counter[0] += 1
        ns_uri = enum_ns_map[ns_prefix]
        f = ET.SubElement(xbrl, f"{{{ns_uri}}}{element}")
        f.set("contextRef", ctx_id)
        f.set("id", f"f{fact_counter[0]}")
        f.text = value

    ident = data.get("identification", {})
    fy = data["financial_year"]

    _add_str(ent_num, {"bas": "bas:m26", "part": "part:m2", "psn": "psn:m1", "qlt": "qlt:m1"})
    if ident.get("name"):
        _add_str(
            ident["name"],
            {"bas": "bas:m29", "part": "part:m2", "psn": "psn:m1"},
        )
    if ident.get("legal_form"):
        lf_label = ident["legal_form"]
        lgf_code = legal_form_code(lf_label)
        if lgf_code:
            _add_enum(
                "lgf-enum",
                f"lgf:{lgf_code}",
                {"bas": "bas:m30", "part": "part:m2", "psn": "psn:m1"},
                element="list2",
            )
        else:
            _add_str(
                lf_label,
                {"bas": "bas:m30", "part": "part:m2", "psn": "psn:m1"},
            )
    if ident.get("street"):
        _add_str(
            ident["street"],
            {"bas": "bas:m31", "ctc": "ctc:m1", "part": "part:m2", "psn": "psn:m1"},
        )
    if ident.get("street_number"):
        _add_str(
            ident["street_number"],
            {"bas": "bas:m31", "ctc": "ctc:m2", "part": "part:m2", "psn": "psn:m1"},
        )
    if ident.get("postal_code"):
        _add_str(
            ident["postal_code"],
            {"bas": "bas:m31", "ctc": "ctc:m4", "part": "part:m2", "psn": "psn:m1"},
        )
    if ident.get("city"):
        _add_str(
            ident["city"],
            {"bas": "bas:m31", "ctc": "ctc:m5", "part": "part:m2", "psn": "psn:m1"},
        )
    if ident.get("country"):
        _add_str(
            ident["country"],
            {"bas": "bas:m31", "ctc": "ctc:m6", "part": "part:m2", "psn": "psn:m1"},
        )
    if ident.get("court"):
        _add_str(
            ident["court"],
            {"bas": "bas:m32", "part": "part:m2"},
        )
    if ident.get("approval_date"):
        _add_date(
            ident["approval_date"],
            {"bas": "bas:m27", "evt": "evt:m1", "part": "part:m2"},
        )
    if ident.get("deposit_date"):
        _add_date(
            ident["deposit_date"],
            {"bas": "bas:m27", "evt": "evt:m2", "part": "part:m2"},
        )
    _add_date(fy["from"], {"bas": "bas:m27", "mmt": "mmt:m1", "part": "part:m2", "prd": "prd:m1"})
    _add_date(fy["to"], {"bas": "bas:m27", "mmt": "mmt:m2", "part": "part:m2", "prd": "prd:m1"})
    py = data.get("prior_year")
    if py:
        _add_date(
            py["from"], {"bas": "bas:m27", "mmt": "mmt:m1", "part": "part:m2", "prd": "prd:m2"}
        )
        _add_date(py["to"], {"bas": "bas:m27", "mmt": "mmt:m2", "part": "part:m2", "prd": "prd:m2"})

    # Section 2.1 — Directors (natural persons, psn:m12 per BNB taxonomy)
    for director in data.get("directors", []):
        first_name = director.get("first_name", "")
        last_name = director.get("last_name", "")
        if not first_name and not last_name and (full := director.get("name", "")):
            parts = full.split(None, 1)
            first_name = parts[0]
            last_name = parts[1] if len(parts) > 1 else ""
        if not last_name:
            continue
        name_typed = {"afnp": first_name, "annp": last_name}
        if function := director.get("function"):
            _add_str(
                director_function_label(function, language),
                {"bas": "bas:m28", "dcl": "dcl:m27", "part": "part:m2", "psn": "psn:m12"},
                typed_dims=name_typed,
            )
        addr_base = {"bas": "bas:m31", "part": "part:m2", "psn": "psn:m12"}
        _add_enum(
            "atc-enum",
            f"atc:{director.get('address_type', 'm001')}",
            {**addr_base, "dcl": "dcl:m7"},
            typed_dims=name_typed,
        )
        if street := director.get("street"):
            _add_str(street, {**addr_base, "ctc": "ctc:m1"}, typed_dims=name_typed)
        if street_number := director.get("street_number"):
            _add_str(street_number, {**addr_base, "ctc": "ctc:m2"}, typed_dims=name_typed)
        country = director.get("country", "BE")
        if postal_code := director.get("postal_code"):
            if country == "BE":
                _add_enum(
                    "pcd-enum",
                    f"pcd:m{postal_code}",
                    {**addr_base, "ctc": "ctc:m4"},
                    typed_dims=name_typed,
                )
            else:
                _add_str(postal_code, {**addr_base, "ctc": "ctc:m4"}, typed_dims=name_typed)
        if city := director.get("city"):
            _add_str(city, {**addr_base, "ctc": "ctc:m5"}, typed_dims=name_typed)
        _add_enum(
            "cty-enum",
            f"cty:m{country}",
            {**addr_base, "ctc": "ctc:m6"},
            typed_dims=name_typed,
        )

    # Identification page — document type checkboxes and prior year declaration
    def _add_bln(value: bool, dims: dict[str, str]) -> None:
        ctx_id = _get_or_create_context(dims)
        fact_counter[0] += 1
        el = ET.SubElement(xbrl, f"{{{met_ns}}}bln1")
        el.set("contextRef", ctx_id)
        el.set("id", f"f{fact_counter[0]}")
        el.text = "true" if value else "false"

    id_base = {"bas": "bas:m28", "part": "part:m2"}
    for dcl_member, answer in _identification_declarations(data):
        _add_bln(answer, {**id_base, "dcl": dcl_member})

    # Section 2.2 — Accountant declaration (bln1 = verified by additional expert)
    acct_verified = data.get("accountant_verified", False)
    acct_dims = {"bas": "bas:m28", "dcl": "dcl:m28", "part": "part:m2", "psn": "psn:m16"}
    ctx_id = _get_or_create_context(acct_dims)
    fact_counter[0] += 1
    bln_el = ET.SubElement(xbrl, f"{{{met_ns}}}bln1")
    bln_el.set("contextRef", ctx_id)
    bln_el.set("id", f"f{fact_counter[0]}")
    bln_el.text = "true" if acct_verified else "false"

    # Section 6.6 — free text fields
    for text_key, dcl_member in [
        ("text_shareholders", "dcl:m1"),
        ("text_subsidiaries", "dcl:m2"),
        ("text_directors", "dcl:m3"),
    ]:
        txt = data.get("related_text", {}).get(text_key, "")
        if txt:
            dims = {"part": "part:m6", "prd": "prd:m1", "dcl": dcl_member, "rls": "rls:m1"}
            _add_str(txt, dims)

    # Section 7.1 — Participations (free text rendering of list data)
    parts_list = data.get("7.1", [])
    if parts_list:
        lines = []
        for p in parts_list:
            name = p.get("name", "")
            pct = p.get("pct", "")
            equity = p.get("equity", "")
            result = p.get("result", "")
            if name:
                lines.append(f"{name} — {pct}% — equity: {equity} — result: {result}")
        if lines:
            _add_str(
                "\n".join(lines),
                {"part": "part:m6", "prd": "prd:m1", "dcl": "dcl:m4"},
            )

    # Section 7.2 — Unlimited liability entities (free text rendering)
    ul_list = data.get("7.2", [])
    if ul_list:
        lines = []
        for e in ul_list:
            name = e.get("name", "")
            legal_form = e.get("legal_form", "")
            code = e.get("code", "")
            if name:
                lines.append(f"{name} ({legal_form}) — code {code}")
        if lines:
            _add_str(
                "\n".join(lines),
                {"part": "part:m6", "prd": "prd:m1", "dcl": "dcl:m5"},
            )

    # Section 8 — Shareholder structure (free text rendering)
    sh_list = data.get("8", [])
    if sh_list:
        lines = []
        for s in sh_list:
            name = s.get("name", "")
            shares = s.get("shares", "")
            pct = s.get("pct", "")
            if name:
                lines.append(f"{name} — {shares} shares — {pct}%")
        if lines:
            _add_str(
                "\n".join(lines),
                {"part": "part:m6", "prd": "prd:m1", "dcl": "dcl:m6"},
            )

    # Section 6.5 — text facts
    obs_texts = sections.get("obs_texts", {})
    for text_key, text_dims in _OBS_TEXT_DIMS.items():
        text_val = obs_texts.get(text_key, "")
        if text_val:
            full = dict(text_dims)
            full["part"] = "part:m6"
            _add_str(text_val, full)

    # Annex free-text pages — 6.5 règles d'évaluation (art. 3:88 AR 29/04/2019,
    # the first item of the micro annex) and 6.6 autres informations.
    for _key, _dims in _ANNEX_TEXT_DIMS.items():
        _text = annex_text(sections, _key)
        if _text:
            _add_str(_text, dict(_dims), element="str1")

    # Section 13 / 14 — conflits d'intérêts et contrats (art. 7:103, 5:77,
    # 7:231 al. 3 CSA).  Text only; emitted when written.
    _conflicts = annex_text(sections, "conflicts_of_interest")
    if _conflicts:
        _add_str(_conflicts, dict(_CONFLICTS_TEXT_DIMS), element="str1")

    # Units
    unit = ET.SubElement(xbrl, f"{{{_XBRL_NS}}}unit")
    unit.set("id", "EUR")
    measure = ET.SubElement(unit, f"{{{_XBRL_NS}}}measure")
    measure.text = "iso4217:EUR"
    unit_pure = ET.SubElement(xbrl, f"{{{_XBRL_NS}}}unit")
    unit_pure.set("id", "PURE")
    measure_pure = ET.SubElement(unit_pure, f"{{{_XBRL_NS}}}measure")
    measure_pure.text = "xbrli:pure"

    # Write — post-process to inject namespace declarations for QName text values.
    # ET.register_namespace only emits declarations for namespaces used in
    # element/attribute names ({uri}local), not for prefixed QNames in text
    # content (e.g. "bas:m3", "dim:bas", "iso4217:EUR").
    tree = ET.ElementTree(xbrl)
    ET.indent(tree, space="  ")
    tree.write(str(output_path), xml_declaration=True, encoding="UTF-8")

    xml_str = Path(output_path).read_text("utf-8")
    ns_decls = ""
    all_ns = {**_DIM_NAMESPACES, **enum_ns_map}
    for prefix, uri in sorted(all_ns.items()):
        if f"xmlns:{prefix}=" not in xml_str and f"{prefix}:" in xml_str:
            ns_decls += f' xmlns:{prefix}="{uri}"'
    if "xmlns:iso4217=" not in xml_str:
        ns_decls += f' xmlns:iso4217="{_ISO4217_NS}"'
    if "xmlns:xbrli=" not in xml_str:
        ns_decls += f' xmlns:xbrli="{_XBRL_NS}"'
    if ns_decls:
        xml_str = xml_str.replace(
            " xml:lang=",
            ns_decls + " xml:lang=",
            1,
        )
        Path(output_path).write_text(xml_str, "utf-8")


_IXBRL_SUBTITLES = {
    ("micro", "kap", "nl"): "Micromodel, NV/SA met kapitaal",
    ("micro", "kap", "fr"): "Micromodèle, SA/NV avec capital",
    ("micro", "app", "nl"): "Micromodel, BV/SRL zonder kapitaal",
    ("micro", "app", "fr"): "Micromodèle, SRL/BV sans capital",
    ("abridged", "kap", "nl"): "Verkort model, NV/SA met kapitaal",
    ("abridged", "kap", "fr"): "Modèle abrégé, SA/NV avec capital",
    ("abridged", "app", "nl"): "Verkort model, BV/SRL zonder kapitaal",
    ("abridged", "app", "fr"): "Modèle abrégé, SRL/BV sans capital",
}


def _ixbrl_subtitle(schema: str, legal_form: str, lang: str) -> str:
    return _IXBRL_SUBTITLES[(schema, legal_form, lang)]


# ---------------------------------------------------------------------------
# iXBRL (Inline XBRL) generation
# ---------------------------------------------------------------------------
# Renders human-readable HTML with embedded XBRL facts via ix:nonFraction /
# ix:nonNumeric tags.  Same dimensional model as write_xbrl(), but viewable
# in any browser.

_IXBRL_CSS = """\
* { box-sizing: border-box; margin: 0; padding: 0; }
ix\\:header { display: none; }
body.hide-zeros tr.zero-row { display: none; }
.zero-toggle { font-size: 11px; color: #666; display: inline-flex; gap: 6px;
  align-items: center; margin: 10px 0 0; user-select: none; }
@media print { .zero-toggle { display: none; } }
body { font-family: "Helvetica Neue", system-ui, sans-serif; max-width: 960px;
  margin: 0 auto; padding: 24px 20px; font-size: 12px; color: #111; line-height: 1.5; }
h1 { font-size: 18px; font-weight: 600; }
h2 { font-size: 13px; font-weight: 600; margin: 28px 0 6px; border-bottom: 2px solid #222;
  padding-bottom: 4px; text-transform: uppercase; letter-spacing: 0.3px; }
.subtitle { color: #666; font-size: 12px; margin-bottom: 24px; }
table { width: 100%; border-collapse: collapse; margin-bottom: 8px; }
th { text-align: left; padding: 4px 6px; border-bottom: 1px solid #aaa;
  font-size: 10px; text-transform: uppercase; color: #888;
  letter-spacing: 0.4px; font-weight: 500; }
td { padding: 2px 6px; border-bottom: 1px solid #eee; font-size: 11px; }
.ref { width: 70px; color: #aaa; font-family: "SF Mono", "Consolas", monospace; font-size: 10px; }
.amt { text-align: right; width: 120px; font-family: "SF Mono", "Consolas", monospace;
  font-size: 11px; font-variant-numeric: tabular-nums; }
.total td { font-weight: 600; border-bottom: 2px solid #222; }
.ident td { padding: 4px 8px; font-size: 12px; }
.ident td:first-child { color: #666; width: 260px; }
@media print { body { font-size: 10px; padding: 0; } .amt { width: 100px; } }
"""

# Section display specifications: (rubric, indent, bold, nl_label, fr_label)

_DISPLAY_BS_ASSETS: list[tuple[str, int, bool, str, str]] = [
    ("20", 0, False, "OPRICHTINGSKOSTEN", "FRAIS D'ÉTABLISSEMENT"),
    ("21/28", 0, True, "VASTE ACTIVA", "IMMOBILISATIONS"),
    ("21", 1, False, "Immateriële vaste activa", "Immobilisations incorporelles"),
    ("22/27", 1, True, "Materiële vaste activa", "Immobilisations corporelles"),
    ("22", 2, False, "Terreinen en gebouwen", "Terrains et constructions"),
    (
        "23",
        2,
        False,
        "Installaties, machines en uitrusting",
        "Installations, machines et outillage",
    ),
    ("24", 2, False, "Meubilair en rollend materieel", "Mobilier et matériel roulant"),
    (
        "25",
        2,
        False,
        "Leasing en soortgelijke rechten",
        "Location-financement et droits similaires",
    ),
    ("26", 2, False, "Overige materiële vaste activa", "Autres immobilisations corporelles"),
    (
        "27",
        2,
        False,
        "Activa in aanbouw en vooruitbetalingen",
        "Immobilisations en cours et acomptes versés",
    ),
    ("28", 1, False, "Financiële vaste activa", "Immobilisations financières"),
    ("29/58", 0, True, "VLOTTENDE ACTIVA", "ACTIFS CIRCULANTS"),
    ("29", 1, False, "Vorderingen op meer dan één jaar", "Créances à plus d'un an"),
    ("290", 2, False, "Handelsvorderingen", "Créances commerciales"),
    ("291", 2, False, "Overige vorderingen", "Autres créances"),
    (
        "3",
        1,
        True,
        "Voorraden en bestellingen in uitvoering",
        "Stocks et commandes en cours d'exécution",
    ),
    ("30/36", 2, False, "Voorraden", "Stocks"),
    ("37", 2, False, "Bestellingen in uitvoering", "Commandes en cours d'exécution"),
    ("40/41", 1, True, "Vorderingen op ten hoogste één jaar", "Créances à un an au plus"),
    ("40", 2, False, "Handelsvorderingen", "Créances commerciales"),
    ("41", 2, False, "Overige vorderingen", "Autres créances"),
    ("50/53", 1, False, "Geldbeleggingen", "Placements de trésorerie"),
    ("54/58", 1, False, "Liquide middelen", "Valeurs disponibles"),
    ("490/1", 1, False, "Overlopende rekeningen", "Comptes de régularisation"),
    ("20/58", 0, True, "TOTAAL DER ACTIVA", "TOTAL DE L'ACTIF"),
]

_DISPLAY_BS_PASSIVA: list[tuple[str, int, bool, str, str]] = [
    ("10/15", 0, True, "EIGEN VERMOGEN", "CAPITAUX PROPRES"),
    ("10/11", 1, True, "Inbreng", "Apport"),
    ("10", 2, False, "Kapitaal", "Capital"),
    ("100", 3, False, "Geplaatst kapitaal", "Capital souscrit"),
    ("101", 3, False, "Niet-opgevraagd kapitaal (-)", "Capital non appelé (-)"),
    ("11", 1, False, "Buiten kapitaal", "En dehors du capital"),
    ("1100/10", 2, False, "Uitgiftepremies", "Primes d'émission"),
    ("1109/19", 2, False, "Andere", "Autres"),
    ("12", 1, False, "Herwaarderingsmeerwaarden", "Plus-values de réévaluation"),
    ("13", 1, True, "Reserves", "Réserves"),
    ("130/1", 2, False, "Onbeschikbare reserves", "Réserves indisponibles"),
    ("130", 3, False, "Wettelijke reserve", "Réserve légale"),
    (
        "1311",
        3,
        False,
        "Statutair onbeschikbare reserves",
        "Réserves statutairement indisponibles",
    ),
    ("1312", 3, False, "Inkoop eigen aandelen", "Acquisition d'actions propres"),
    ("1313", 3, False, "Financiële steunverlening", "Soutien financier"),
    ("1319", 3, False, "Andere", "Autres"),
    ("132", 2, False, "Belastingvrije reserves", "Réserves immunisées"),
    ("133", 2, False, "Beschikbare reserves", "Réserves disponibles"),
    ("14", 1, False, "Overgedragen winst (verlies) (-)", "Bénéfice (perte) reporté(e) (-)"),
    ("15", 1, False, "Kapitaalsubsidies", "Subsides en capital"),
    (
        "19",
        1,
        False,
        "Voorschot aan de vennoten op de verdeling van het netto-actief",
        "Avance aux associés sur la répartition de l'actif net",
    ),
    ("16", 0, True, "VOORZIENINGEN EN UITGESTELDE BELASTINGEN", "PROVISIONS ET IMPÔTS DIFFÉRÉS"),
    (
        "160/5",
        1,
        False,
        "Voorzieningen voor risico's en kosten",
        "Provisions pour risques et charges",
    ),
    (
        "160",
        2,
        False,
        "Pensioenen en soortgelijke verplichtingen",
        "Pensions et obligations similaires",
    ),
    ("161", 2, False, "Belastingen", "Charges fiscales"),
    (
        "162",
        2,
        False,
        "Grote herstellings- en onderhoudswerken",
        "Grosses réparations et gros entretien",
    ),
    ("163", 2, False, "Milieuverplichtingen", "Obligations environnementales"),
    ("164/5", 2, False, "Overige risico's en kosten", "Autres risques et charges"),
    ("168", 1, False, "Uitgestelde belastingen", "Impôts différés"),
    ("17/49", 0, True, "SCHULDEN", "DETTES"),
    ("17", 1, True, "Schulden op meer dan één jaar", "Dettes à plus d'un an"),
    ("170/4", 2, False, "Financiële schulden", "Dettes financières"),
    (
        "172/3",
        3,
        False,
        "Kredietinstellingen, leasingschulden en soortgelijke schulden",
        "Établissements de crédit, dettes de location-financement et dettes assimilées",
    ),
    ("174/0", 3, False, "Overige leningen", "Autres emprunts"),
    ("175", 2, False, "Handelsschulden", "Dettes commerciales"),
    ("176", 2, False, "Ontvangen vooruitbetalingen", "Acomptes reçus sur commandes"),
    ("178/9", 2, False, "Overige schulden", "Autres dettes"),
    ("42/48", 1, True, "Schulden op ten hoogste één jaar", "Dettes à un an au plus"),
    (
        "42",
        2,
        False,
        "Vervallende schulden op meer dan één jaar",
        "Dettes à plus d'un an échéant dans l'année",
    ),
    ("43", 2, False, "Financiële schulden", "Dettes financières"),
    ("430/8", 3, False, "Kredietinstellingen", "Établissements de crédit"),
    ("439", 3, False, "Overige leningen", "Autres emprunts"),
    ("44", 2, False, "Handelsschulden", "Dettes commerciales"),
    ("440/4", 3, False, "Leveranciers", "Fournisseurs"),
    ("441", 3, False, "Te betalen wissels", "Effets à payer"),
    ("46", 2, False, "Ontvangen vooruitbetalingen", "Acomptes reçus sur commandes"),
    (
        "45",
        2,
        False,
        "Schulden m.b.t. belastingen, bezoldigingen en sociale lasten",
        "Dettes fiscales, salariales et sociales",
    ),
    ("450/3", 3, False, "Belastingen", "Impôts"),
    ("454/9", 3, False, "Bezoldigingen en sociale lasten", "Rémunérations et charges sociales"),
    ("47/48", 2, False, "Overige schulden", "Autres dettes"),
    ("492/3", 1, False, "Overlopende rekeningen", "Comptes de régularisation"),
    ("10/49", 0, True, "TOTAAL DER PASSIVA", "TOTAL DU PASSIF"),
]

_DISPLAY_BS_PASSIVA_APP: list[tuple[str, int, bool, str, str]] = []
for _row in _DISPLAY_BS_PASSIVA:
    if _row[0] in _KAP_ONLY_PASSIVA_RUBRICS:
        continue
    if _row[0] == "10/11":
        _DISPLAY_BS_PASSIVA_APP.append(("10/11", 1, True, "Inbreng", "Apport"))
        _DISPLAY_BS_PASSIVA_APP.append(
            ("110", 2, False, "Beschikbare inbreng", "Apport disponible")
        )
        _DISPLAY_BS_PASSIVA_APP.append(
            ("111", 2, False, "Onbeschikbare inbreng", "Apport indisponible")
        )
    else:
        _DISPLAY_BS_PASSIVA_APP.append(_row)

_DISPLAY_PNL: list[tuple[str, int, bool, str, str]] = [
    ("70", 1, False, "Omzet", "Chiffre d'affaires"),
    (
        "60/61",
        1,
        False,
        "Handelsgoederen, grond- en hulpstoffen (-)",
        "Approvisionnements et marchandises (-)",
    ),
    ("9900", 0, True, "Brutomarge", "Marge brute"),
    (
        "62",
        1,
        False,
        "Bezoldigingen, sociale lasten en pensioenen (-)",
        "Rémunérations, charges sociales et pensions (-)",
    ),
    (
        "630",
        1,
        False,
        "Afschrijvingen en waardeverminderingen op vaste activa (-)",
        "Amortissements et réductions de valeur sur immobilisations (-)",
    ),
    (
        "631/4",
        1,
        False,
        "Waardeverminderingen op voorraden en handelsvorderingen (-)",
        "Réductions de valeur sur stocks et créances commerciales (-)",
    ),
    (
        "635/8",
        1,
        False,
        "Voorzieningen voor risico's en kosten (-)",
        "Provisions pour risques et charges (-)",
    ),
    ("640/8", 1, False, "Andere bedrijfskosten (-)", "Autres charges d'exploitation (-)"),
    (
        "649",
        1,
        False,
        "Geactiveerde bedrijfskosten (-)",
        "Charges d'exploitation portées à l'actif (-)",
    ),
    (
        "66A",
        1,
        False,
        "Niet-recurrente bedrijfskosten (-)",
        "Charges d'exploitation non récurrentes (-)",
    ),
    (
        "76A",
        1,
        False,
        "Niet-recurrente bedrijfsopbrengsten",
        "Produits d'exploitation non récurrents",
    ),
    ("9901", 0, True, "Bedrijfswinst (bedrijfsverlies) (-)", "Bénéfice (perte) d'exploitation (-)"),
    ("75/76B", 1, True, "Financiële opbrengsten", "Produits financiers"),
    ("75", 2, False, "Recurrente financiële opbrengsten", "Produits financiers récurrents"),
    (
        "753",
        3,
        False,
        "Waarvan: kapitaal- en interestsubsidies",
        "Dont: subsides en capital et en intérêts",
    ),
    (
        "76B",
        2,
        False,
        "Niet-recurrente financiële opbrengsten",
        "Produits financiers non récurrents",
    ),
    ("65/66B", 1, True, "Financiële kosten (-)", "Charges financières (-)"),
    ("65", 2, False, "Recurrente financiële kosten (-)", "Charges financières récurrentes (-)"),
    (
        "66B",
        2,
        False,
        "Niet-recurrente financiële kosten (-)",
        "Charges financières non récurrentes (-)",
    ),
    ("9903", 0, True, "Winst (verlies) vóór belasting (-)", "Bénéfice (perte) avant impôts (-)"),
    (
        "780",
        1,
        False,
        "Onttrekking aan de uitgestelde belastingen",
        "Prélèvements sur les impôts différés",
    ),
    (
        "680",
        1,
        False,
        "Overboeking naar de uitgestelde belastingen (-)",
        "Transfert aux impôts différés (-)",
    ),
    ("67/77", 1, False, "Belastingen op het resultaat (-)", "Impôts sur le résultat (-)"),
    ("9904", 0, True, "Winst (verlies) van het boekjaar (-)", "Bénéfice (perte) de l'exercice (-)"),
    (
        "789",
        1,
        False,
        "Onttrekking aan de belastingvrije reserves",
        "Prélèvements sur les réserves immunisées",
    ),
    (
        "689",
        1,
        False,
        "Overboeking naar de belastingvrije reserves (-)",
        "Transfert aux réserves immunisées (-)",
    ),
    ("9905", 0, True, "Te bestemmen winst (verlies) (-)", "Bénéfice (perte) à affecter (-)"),
]

_DISPLAY_APPROP: list[tuple[str, int, bool, str, str]] = [
    (
        "(9905)",
        1,
        False,
        "Te bestemmen winst (verlies) van het boekjaar (-)",
        "Bénéfice (perte) de l'exercice à affecter (-)",
    ),
    (
        "14P",
        1,
        False,
        "Overgedragen winst (verlies) van het vorige boekjaar (-)",
        "Bénéfice (perte) reporté(e) de l'exercice précédent (-)",
    ),
    (
        "9906",
        0,
        True,
        "Te bestemmen winstsaldo (verliessaldo) (-)",
        "Bénéfice (perte) à affecter (-)",
    ),
    (
        "791/2",
        1,
        False,
        "Onttrekking aan het eigen vermogen",
        "Prélèvements sur les capitaux propres",
    ),
    (
        "791",
        2,
        False,
        "Op het kapitaal en de uitgiftepremies",
        "Sur le capital et les primes d'émission",
    ),
    ("792", 2, False, "Op de reserves", "Sur les réserves"),
    ("691/2", 1, False, "Toevoeging aan het eigen vermogen", "Affectations aux capitaux propres"),
    (
        "691",
        2,
        False,
        "Aan het kapitaal en aan de uitgiftepremies",
        "Au capital et aux primes d'émission",
    ),
    ("6920", 2, False, "Aan de wettelijke reserve", "À la réserve légale"),
    ("6921", 2, False, "Aan de overige reserves", "Aux autres réserves"),
    ("(14)", 1, False, "Over te dragen winst (verlies) (-)", "Bénéfice (perte) à reporter (-)"),
    (
        "794",
        1,
        False,
        "Tussenkomst van vennoten in het verlies",
        "Intervention d'associés dans la perte",
    ),
    ("694/7", 1, True, "Uit te keren winst", "Bénéfice à distribuer"),
    ("694", 2, False, "Vergoeding van het kapitaal", "Rémunération du capital"),
    ("695", 2, False, "Bestuurders of zaakvoerders", "Administrateurs ou gérants"),
    ("696", 2, False, "Werknemers", "Travailleurs"),
    ("697", 2, False, "Andere rechthebbenden", "Autres allocataires"),
]

_DISPLAY_FA_IVA: list[tuple[str, int, bool, str, str]] = [
    (
        "8059P",
        0,
        False,
        "Aanschaffingswaarde per einde vorig boekjaar",
        "Valeur d'acquisition au terme de l'exercice précédent",
    ),
    (
        "8029",
        1,
        False,
        "Aanschaffingen, met inbegrip van de geproduceerde vaste activa",
        "Acquisitions, y compris la production immobilisée",
    ),
    ("8039", 1, False, "Afstotingen en buitengebruikstellingen", "Cessions et désaffectations"),
    (
        "8049",
        1,
        False,
        "Overboekingen van een post naar een andere",
        "Transferts d'une rubrique à une autre",
    ),
    (
        "8059",
        0,
        True,
        "Aanschaffingswaarde per einde boekjaar",
        "Valeur d'acquisition au terme de l'exercice",
    ),
    (
        "8129P",
        0,
        False,
        "Afschrijvingen per einde vorig boekjaar",
        "Amortissements au terme de l'exercice précédent",
    ),
    ("8079", 1, False, "Geboekt", "Actés"),
    ("8089", 1, False, "Teruggenomen", "Repris"),
    ("8099", 1, False, "Verworven van derden", "Acquis de tiers"),
    (
        "8109",
        1,
        False,
        "Afgeboekt na afstotingen en buitengebruikstellingen",
        "Annulés à la suite de cessions et désaffectations",
    ),
    (
        "8119",
        1,
        False,
        "Overboekingen van een post naar een andere",
        "Transferts d'une rubrique à une autre",
    ),
    ("8129", 0, True, "Afschrijvingen per einde boekjaar", "Amortissements au terme de l'exercice"),
]

_DISPLAY_FA_MVA: list[tuple[str, int, bool, str, str]] = [
    (
        "8199P",
        0,
        False,
        "Aanschaffingswaarde per einde vorig boekjaar",
        "Valeur d'acquisition au terme de l'exercice précédent",
    ),
    (
        "8169",
        1,
        False,
        "Aanschaffingen, met inbegrip van de geproduceerde vaste activa",
        "Acquisitions, y compris la production immobilisée",
    ),
    ("8179", 1, False, "Afstotingen en buitengebruikstellingen", "Cessions et désaffectations"),
    (
        "8189",
        1,
        False,
        "Overboekingen van een post naar een andere",
        "Transferts d'une rubrique à une autre",
    ),
    (
        "8199",
        0,
        True,
        "Aanschaffingswaarde per einde boekjaar",
        "Valeur d'acquisition au terme de l'exercice",
    ),
    (
        "8259P",
        0,
        False,
        "Meerwaarden per einde vorig boekjaar",
        "Plus-values au terme de l'exercice précédent",
    ),
    ("8219", 1, False, "Geboekt", "Actées"),
    ("8229", 1, False, "Verworven van derden", "Acquises de tiers"),
    ("8239", 1, False, "Afgeboekt", "Annulées"),
    (
        "8249",
        1,
        False,
        "Overboekingen van een post naar een andere",
        "Transferts d'une rubrique à une autre",
    ),
    ("8259", 0, True, "Meerwaarden per einde boekjaar", "Plus-values au terme de l'exercice"),
    (
        "8329P",
        0,
        False,
        "Afschrijvingen per einde vorig boekjaar",
        "Amortissements au terme de l'exercice précédent",
    ),
    ("8279", 1, False, "Geboekt", "Actés"),
    ("8289", 1, False, "Teruggenomen", "Repris"),
    ("8299", 1, False, "Verworven van derden", "Acquis de tiers"),
    (
        "8309",
        1,
        False,
        "Afgeboekt na afstotingen en buitengebruikstellingen",
        "Annulés à la suite de cessions et désaffectations",
    ),
    (
        "8319",
        1,
        False,
        "Overboekingen van een post naar een andere",
        "Transferts d'une rubrique à une autre",
    ),
    ("8329", 0, True, "Afschrijvingen per einde boekjaar", "Amortissements au terme de l'exercice"),
]

_DISPLAY_FA_FVA: list[tuple[str, int, bool, str, str]] = [
    (
        "8395P",
        0,
        False,
        "Aanschaffingswaarde per einde vorig boekjaar",
        "Valeur d'acquisition au terme de l'exercice précédent",
    ),
    ("8365", 1, False, "Aanschaffingen", "Acquisitions"),
    ("8375", 1, False, "Afstotingen en buitengebruikstellingen", "Cessions et désaffectations"),
    (
        "8385",
        1,
        False,
        "Overboekingen van een post naar een andere",
        "Transferts d'une rubrique à une autre",
    ),
    ("8386", 1, False, "Andere mutaties", "Autres mutations"),
    (
        "8395",
        0,
        True,
        "Aanschaffingswaarde per einde boekjaar",
        "Valeur d'acquisition au terme de l'exercice",
    ),
    (
        "8455P",
        0,
        False,
        "Meerwaarden per einde vorig boekjaar",
        "Plus-values au terme de l'exercice précédent",
    ),
    ("8415", 1, False, "Geboekt", "Actées"),
    ("8425", 1, False, "Verworven van derden", "Acquises de tiers"),
    ("8435", 1, False, "Afgeboekt", "Annulées"),
    (
        "8445",
        1,
        False,
        "Overboekingen van een post naar een andere",
        "Transferts d'une rubrique à une autre",
    ),
    ("8455", 0, True, "Meerwaarden per einde boekjaar", "Plus-values au terme de l'exercice"),
    (
        "8525P",
        0,
        False,
        "Waardeverminderingen per einde vorig boekjaar",
        "Réductions de valeur au terme de l'exercice précédent",
    ),
    ("8475", 1, False, "Geboekt", "Actées"),
    ("8485", 1, False, "Teruggenomen", "Reprises"),
    ("8495", 1, False, "Verworven van derden", "Acquises de tiers"),
    (
        "8505",
        1,
        False,
        "Afgeboekt na afstotingen en buitengebruikstellingen",
        "Annulées à la suite de cessions et désaffectations",
    ),
    (
        "8515",
        1,
        False,
        "Overboekingen van een post naar een andere",
        "Transferts d'une rubrique à une autre",
    ),
    (
        "8525",
        0,
        True,
        "Waardeverminderingen per einde boekjaar",
        "Réductions de valeur au terme de l'exercice",
    ),
    (
        "8555P",
        0,
        False,
        "Niet-opgevraagde bedragen per einde vorig boekjaar",
        "Montants non appelés au terme de l'exercice précédent",
    ),
    ("8545", 1, False, "Mutaties van het boekjaar", "Mutations de l'exercice"),
    (
        "8555",
        0,
        True,
        "Niet-opgevraagde bedragen per einde boekjaar",
        "Montants non appelés au terme de l'exercice",
    ),
]

_DISPLAY_DEBTS_MATURITY: list[tuple[str, int, bool, str, str]] = [
    (
        "(42)",
        0,
        True,
        "Schulden op meer dan één jaar die binnen het jaar vervallen",
        "Dettes à plus d'un an échéant dans l'année",
    ),
    (
        "8912",
        0,
        True,
        "Schulden met een resterende looptijd van meer dan 1 maar hoogstens 5 jaar",
        "Dettes ayant plus d'un an mais 5 ans au plus à courir",
    ),
    ("8802", 1, False, "Financiële schulden", "Dettes financières"),
    ("8862", 1, False, "Handelsschulden", "Dettes commerciales"),
    ("8892", 1, False, "Vooruitbetalingen op bestellingen", "Acomptes sur commandes"),
    ("8902", 1, False, "Overige schulden", "Autres dettes"),
    (
        "8913",
        0,
        True,
        "Schulden met een resterende looptijd van meer dan 5 jaar",
        "Dettes ayant plus de 5 ans à courir",
    ),
    ("8803", 1, False, "Financiële schulden", "Dettes financières"),
    ("8863", 1, False, "Handelsschulden", "Dettes commerciales"),
    ("8893", 1, False, "Vooruitbetalingen op bestellingen", "Acomptes sur commandes"),
    ("8903", 1, False, "Overige schulden", "Autres dettes"),
]

_DISPLAY_DEBTS_GUARANTEED: list[tuple[str, int, bool, str, str]] = [
    # Belgian public authorities
    (
        "9061",
        0,
        True,
        "Gewaarborgd door de Belgische overheid",
        "Dettes garanties par les pouvoirs publics belges",
    ),
    ("8921", 1, False, "Financiële schulden", "Dettes financières"),
    (
        "891",
        2,
        False,
        "Kredietinstellingen, leasingschulden",
        "Établissements de crédit, dettes de location-financement",
    ),
    ("901", 2, False, "Overige leningen", "Autres emprunts"),
    ("8981", 1, False, "Handelsschulden", "Dettes commerciales"),
    ("8991", 2, False, "Leveranciers", "Fournisseurs"),
    ("9001", 2, False, "Te betalen wissels", "Effets à payer"),
    ("9011", 1, False, "Vooruitbetalingen op bestellingen", "Acomptes sur commandes"),
    ("9021", 1, False, "Loon- en sociale schulden", "Dettes salariales et sociales"),
    ("9051", 1, False, "Overige schulden", "Autres dettes"),
    # Real securities on assets
    (
        "9062",
        0,
        True,
        "Gewaarborgd door zakelijke zekerheden op activa",
        "Dettes garanties par des sûretés réelles sur actifs",
    ),
    ("8922", 1, False, "Financiële schulden", "Dettes financières"),
    ("892", 2, False, "Kredietinstellingen", "Établissements de crédit"),
    ("902", 2, False, "Overige leningen", "Autres emprunts"),
    ("8982", 1, False, "Handelsschulden", "Dettes commerciales"),
    ("8992", 2, False, "Leveranciers", "Fournisseurs"),
    ("9002", 2, False, "Te betalen wissels", "Effets à payer"),
    ("9012", 1, False, "Vooruitbetalingen op bestellingen", "Acomptes sur commandes"),
    (
        "9022",
        1,
        False,
        "Fiscale, loon- en sociale schulden",
        "Dettes fiscales, salariales et sociales",
    ),
    ("9032", 2, False, "Belastingen", "Impôts"),
    ("9042", 2, False, "Bezoldigingen en sociale lasten", "Rémunérations et charges sociales"),
    ("9052", 1, False, "Overige schulden", "Autres dettes"),
]

_DISPLAY_OBS_PERSONAL: list[tuple[str, int, bool, str, str]] = [
    (
        "9149",
        0,
        True,
        "Persoonlijke zekerheden als waarborg voor schulden/verplichtingen van derden",
        "Garanties personnelles constituées pour sûreté de dettes de tiers",
    ),
    (
        "9150",
        1,
        False,
        "Waarvan geëndosseerde handelseffecten in omloop",
        "Dont effets de commerce en circulation endossés",
    ),
]

_DISPLAY_OBS_REAL: list[tuple[str, int, bool, str, str]] = [
    (
        "91611",
        1,
        False,
        "Hypotheken — boekwaarde bezwaarde activa",
        "Hypothèques — valeur comptable des immeubles grevés",
    ),
    (
        "91621",
        1,
        False,
        "Hypotheken — bedrag inschrijving",
        "Hypothèques — montant de l'inscription",
    ),
    ("91631", 1, False, "Hypotheken — mandaat", "Hypothèques — mandat irrévocable"),
    (
        "91711",
        1,
        False,
        "Pand handelsfonds — maximumbedrag",
        "Gage fonds de commerce — montant maximum",
    ),
    (
        "91721",
        1,
        False,
        "Pand handelsfonds — mandaat",
        "Gage fonds de commerce — mandat irrévocable",
    ),
    ("91811", 1, False, "Pand andere activa — boekwaarde", "Gage autres actifs — valeur comptable"),
    (
        "91821",
        1,
        False,
        "Pand andere activa — maximumbedrag",
        "Gage autres actifs — montant maximum",
    ),
    (
        "91911",
        1,
        False,
        "Zekerheden toekomstige activa — bedrag activa",
        "Sûretés actifs futurs — montant des actifs",
    ),
    (
        "91921",
        1,
        False,
        "Zekerheden toekomstige activa — maximumbedrag",
        "Sûretés actifs futurs — montant maximum",
    ),
    (
        "92011",
        1,
        False,
        "Voorrecht verkoper — boekwaarde",
        "Privilège du vendeur — valeur comptable",
    ),
    (
        "92021",
        1,
        False,
        "Voorrecht verkoper — niet-betaalde prijs",
        "Privilège du vendeur — prix non payé",
    ),
]

_DISPLAY_OBS_REAL_THIRD: list[tuple[str, int, bool, str, str]] = [
    (
        "91612",
        1,
        False,
        "Hypotheken — boekwaarde bezwaarde activa",
        "Hypothèques — valeur comptable des immeubles grevés",
    ),
    (
        "91622",
        1,
        False,
        "Hypotheken — bedrag inschrijving",
        "Hypothèques — montant de l'inscription",
    ),
    ("91632", 1, False, "Hypotheken — mandaat", "Hypothèques — mandat irrévocable"),
    (
        "91712",
        1,
        False,
        "Pand handelsfonds — maximumbedrag",
        "Gage fonds de commerce — montant maximum",
    ),
    (
        "91722",
        1,
        False,
        "Pand handelsfonds — mandaat",
        "Gage fonds de commerce — mandat irrévocable",
    ),
    ("91812", 1, False, "Pand andere activa — boekwaarde", "Gage autres actifs — valeur comptable"),
    (
        "91822",
        1,
        False,
        "Pand andere activa — maximumbedrag",
        "Gage autres actifs — montant maximum",
    ),
    (
        "91912",
        1,
        False,
        "Zekerheden toekomstige activa — bedrag activa",
        "Sûretés actifs futurs — montant des actifs",
    ),
    (
        "91922",
        1,
        False,
        "Zekerheden toekomstige activa — maximumbedrag",
        "Sûretés actifs futurs — montant maximum",
    ),
    (
        "92012",
        1,
        False,
        "Voorrecht verkoper — boekwaarde",
        "Privilège du vendeur — valeur comptable",
    ),
    (
        "92022",
        1,
        False,
        "Voorrecht verkoper — niet-betaalde prijs",
        "Privilège du vendeur — prix non payé",
    ),
]

_DISPLAY_OBS_PENSION: list[tuple[str, int, bool, str, str]] = [
    ("9220", 0, True, "Geraamd bedrag pensioenen", "Montant estimé des engagements de pension"),
]

# Affiliated-undertaking rubrics — ABRIDGED MODEL ONLY (A 6.6).  The micro model
# has no such note; its 6.4 covers the directors alone.
_DISPLAY_RELATED_AFFILIATED: list[tuple[str, int, bool, str, str]] = [
    (
        "9294",
        0,
        False,
        "Deelnemingen — verbonden ondernemingen",
        "Participations — entreprises liées",
    ),
    (
        "9295",
        0,
        False,
        "Vorderingen — verbonden ondernemingen",
        "Créances — entreprises liées",
    ),
]

# Directors/managers rubrics — in BOTH models (micro 6.4, abridged 6.6).
_DISPLAY_RELATED_ADMIN: list[tuple[str, int, bool, str, str]] = [
    (
        "9500",
        0,
        False,
        "Schuldvorderingen op bestuurders/zaakvoerders",
        "Créances sur administrateurs/gérants",
    ),
    (
        "9501",
        0,
        False,
        "Waarborgen ten gunste van bestuurders/zaakvoerders",
        "Garanties en faveur d'administrateurs/gérants",
    ),
    (
        "9502",
        0,
        False,
        "Andere belangrijke verbintenissen",
        "Autres engagements significatifs",
    ),
]

# Section 6.2 "État de l'apport" reports EIGEN AANDELEN (own/treasury shares) —
# never the company's own capital, which lives on the balance sheet.  The model
# splits them by holder: by the company itself (8721/8722) and by its
# subsidiaries (8731/8732).
_DISPLAY_CAPITAL: list[tuple[str, int, bool, str, str]] = [
    (
        "8721",
        1,
        False,
        "Gehouden door de vennootschap zelf — bedrag van het gehouden kapitaal",
        "Détenues par la société elle-même — montant du capital détenu",
    ),
    (
        "8722",
        1,
        False,
        "Gehouden door de vennootschap zelf — aantal overeenstemmende aandelen",
        "Détenues par la société elle-même — nombre d'actions correspondantes",
    ),
    (
        "8731",
        1,
        False,
        "Gehouden door haar dochtervennootschappen — bedrag van het gehouden kapitaal",
        "Détenues par ses filiales — montant du capital détenu",
    ),
    (
        "8732",
        1,
        False,
        "Gehouden door haar dochtervennootschappen — aantal overeenstemmende aandelen",
        "Détenues par ses filiales — nombre d'actions correspondantes",
    ),
]

_DISPLAY_RESULTS: list[tuple[str, int, bool, str, str]] = [
    (
        "9087",
        0,
        False,
        "Gemiddeld personeelsbestand (VTE)",
        "Effectif moyen du personnel (ETP)",
    ),
    ("76", 0, True, "Niet-recurrente opbrengsten", "Produits non récurrents"),
    (
        "(76A)",
        1,
        False,
        "Niet-recurrente bedrijfsopbrengsten",
        "Produits d'exploitation non récurrents",
    ),
    (
        "(76B)",
        1,
        False,
        "Niet-recurrente financiële opbrengsten",
        "Produits financiers non récurrents",
    ),
    ("66", 0, True, "Niet-recurrente kosten", "Charges non récurrentes"),
    (
        "(66A)",
        1,
        False,
        "Niet-recurrente bedrijfskosten",
        "Charges d'exploitation non récurrentes",
    ),
    (
        "(66B)",
        1,
        False,
        "Niet-recurrente financiële kosten",
        "Charges financières non récurrentes",
    ),
    (
        "6502",
        0,
        False,
        "Geactiveerde intercalaire interesten",
        "Intérêts portés à l'actif",
    ),
]

_DISPLAY_CSA: list[tuple[str, int, bool, str, str]] = [
    (
        "9072",
        0,
        False,
        "Vervallen belastingschulden",
        "Dettes fiscales échues",
    ),
    (
        "9076",
        0,
        False,
        "Vervallen schulden t.a.v. de RSZ",
        "Dettes échues envers l'ONSS",
    ),
    (
        "9061",
        0,
        False,
        "Door Belgische overheden gewaarborgde schulden",
        "Dettes garanties par les pouvoirs publics belges",
    ),
    (
        "9078",
        0,
        False,
        "Kapitaal- en interestsubsidies van de overheid",
        "Subsides en capitaux ou en intérêts des pouvoirs publics",
    ),
]


def write_ixbrl(
    data: dict,
    output_path: Path,
    enterprise_number: str | None = None,
    language: str = "nl",
    schema: str = "micro",
    legal_form: str = "kap",
    *,
    allow_incomplete: bool = False,
) -> None:
    """Write a BNB iXBRL document — human-readable HTML with embedded XBRL facts.

    The same accounts as :func:`write_xbrl`, so the same check first: identification,
    directors and prior figures are validated unless ``allow_incomplete=True``.
    """
    if not allow_incomplete:
        _validate_identification_for_xbrl(data)

    if enterprise_number is None:
        enterprise_number = data["entity"]["enterprise_number"]
    ent_num = enterprise_number.replace(".", "")
    year = int(data["financial_year"]["to"][:4])
    taxonomy_version = _taxonomy_version_for_year(year)
    enum_ns_map = _enum_namespaces(taxonomy_version)
    schema_href = _schema_ref(
        schema, legal_form, taxonomy_version, full=_needs_full_entry_point(data)
    )
    instant = f"{year}-12-31"
    lang = language
    esc = _html_escape
    has_prior = not data.get("first_fiscal_year", False)

    _ctx_map: dict[tuple, str] = {}
    _ctx_list: list[tuple[str, dict[str, str], dict[str, str]]] = []
    _n = [0, 0]

    # Build display key map from neutral internal key → schema-specific section number
    _display_map: dict[str, str] = {}
    for _ikey, _dkey, _, _, _ in _get_sections_for_schema(schema):
        _display_map[_ikey] = _dkey

    def _ctx(
        dims: dict[str, str],
        typed_dims: dict[str, str] | None = None,
    ) -> str:
        key = tuple(sorted(dims.items()))
        if typed_dims:
            key = key + ("_typed",) + tuple(sorted(typed_dims.items()))
        if key not in _ctx_map:
            _n[0] += 1
            _ctx_map[key] = f"c{_n[0]}"
            _ctx_list.append((_ctx_map[key], dict(dims), dict(typed_dims or {})))
        return _ctx_map[key]

    def _fmt_plain(val_str: str) -> str:
        """Format a decimal string with thousand separators (no XBRL tag)."""
        dv = Decimal(val_str).quantize(Decimal("0.01"))
        return esc(f"{dv:,.2f}")

    def _nf(rubric: str, val_str: str, dims_map: dict, prd: str, part: str) -> str:
        val = Decimal(val_str)
        if val == ZERO:
            return esc(val_str)
        if rubric not in dims_map:
            return _fmt_plain(val_str)
        is_signed = rubric in _SIGNED_RUBRICS
        if not is_signed and val < ZERO:
            return esc(val_str)
        dims = dict(dims_map[rubric])
        if po := _PART_OVERRIDES.get(rubric):
            dims["part"] = po
        elif "part" not in dims:
            dims["part"] = part
        if "prd" not in dims:
            dims["prd"] = prd
        _n[1] += 1
        metric = _METRIC_OVERRIDES.get(rubric)
        if metric:
            iv = int(Decimal(val_str))
            v = f"{iv:,}"
            return (
                f'<ix:nonFraction name="met:{metric}" contextRef="{_ctx(dims)}" '
                f'unitRef="PURE" decimals="0" format="ixt:num-comma-dot" '
                f'id="f{_n[1]}">{v}</ix:nonFraction>'
            )
        met = "met:am2" if is_signed else "met:am1"
        dv = Decimal(val_str).quantize(Decimal("0.01"))
        v = f"{dv:,.2f}"
        return (
            f'<ix:nonFraction name="{met}" contextRef="{_ctx(dims)}" '
            f'unitRef="EUR" decimals="2" format="ixt:num-comma-dot" '
            f'id="f{_n[1]}">{v}</ix:nonFraction>'
        )

    def _ns(
        value: str,
        dims: dict[str, str],
        typed_dims: dict[str, str] | None = None,
        element: str = "str2",
    ) -> str:
        _n[1] += 1
        return (
            f'<ix:nonNumeric name="met:{element}" contextRef="{_ctx(dims, typed_dims)}" '
            f'id="f{_n[1]}">{esc(value)}</ix:nonNumeric>'
        )

    def _nd(
        value: str,
        dims: dict[str, str],
    ) -> str:
        _n[1] += 1
        return (
            f'<ix:nonNumeric name="met:dte1" contextRef="{_ctx(dims)}" '
            f'id="f{_n[1]}">{esc(value)}</ix:nonNumeric>'
        )

    hidden_facts: list[str] = []

    def _ne(
        ns_prefix: str,
        value: str,
        dims: dict[str, str],
        typed_dims: dict[str, str] | None = None,
        element: str = "list1",
        display: str | None = None,
    ) -> str:
        """Render an iXBRL enum fact, returning the text to place in the body.

        A taxonomy enum value (``lgf:m014``, ``atc:m001``, ``cty:mBE``) is a
        machine token, never something a reader should see.  When *display* is
        given the fact moves into ``ix:hidden`` — the iXBRL 1.1 container for
        facts that carry no rendering — and only the human-readable label is
        returned into the body (the empty string when there is nothing to show).

        A ``display:none`` span does NOT do this: the token stays in the
        document's text stream, glued to the label, so every consumer reading
        the markup rather than a CSS-styled viewport (text extraction, PDF
        conversion, an iXBRL viewer that reveals tagged facts) printed
        ``lgf:m014 NV``, ``atc:m001`` and ``cty:mBEBE`` — the ISO code doubled
        because the token ends in it and the label repeats it.
        The facts themselves are unchanged; only where they live moves.
        """
        _n[1] += 1
        tag = (
            f'<ix:nonNumeric name="{ns_prefix}:{element}" contextRef="{_ctx(dims, typed_dims)}" '
            f'id="f{_n[1]}">{esc(value)}</ix:nonNumeric>'
        )
        if display is not None:
            hidden_facts.append(tag)
            return esc(display)
        return tag

    sections = data["sections"]
    parts: list[str] = []

    def _table(
        title: str,
        key: str,
        rows: list,
        dm: dict,
        part: str,
        prior: bool = True,
    ) -> None:
        cur = sections.get(key, {})
        pri = sections.get(f"{key}_prior", {}) if prior else {}
        h = f"<h2>{esc(title)}</h2>\n<table>\n<thead><tr>"
        h += '<th class="ref">Ref.</th><th></th>'
        h += f'<th class="amt">{"Boekjaar" if lang == "nl" else "Exercice"}</th>'
        if prior:
            h += (
                f'<th class="amt">{"Vorig boekjaar" if lang == "nl" else "Exercice précédent"}</th>'
            )
        h += "</tr></thead>\n<tbody>\n"
        for rubric, indent, bold, nl, fr in rows:
            label = nl if lang == "nl" else fr
            vc = cur.get(rubric, "0.00")
            tc = _nf(rubric, vc, dm, "prd:m1", part)
            vp = pri.get(rubric, "0.00") if prior else "0"
            all_zero = Decimal(vc) == ZERO and Decimal(vp) == ZERO
            if bold:
                cls = ' class="total"'
            elif all_zero:
                # Presentation only: the "masquer les lignes à zéro" toggle
                # CSS-hides these — the (empty) cells stay in the document,
                # so the inline-XBRL fact set is unchanged.
                cls = ' class="zero-row"'
            else:
                cls = ""
            pad = f' style="padding-left:{8 + indent * 16}px"'
            h += f'<tr{cls}><td class="ref">{rubric}</td><td{pad}>{esc(label)}</td>'
            h += f'<td class="amt">{tc}</td>'
            if prior:
                tp = _nf(rubric, vp, dm, "prd:m2", part)
                h += f'<td class="amt">{tp}</td>'
            h += "</tr>\n"
        h += "</tbody></table>\n"
        parts.append(h)

    _table(
        "3.1 — " + ("Balans — Activa" if lang == "nl" else "Bilan — Actif"),
        "3.1",
        _DISPLAY_BS_ASSETS,
        _BS_ASSETS_DIMS,
        "part:m1",
        prior=has_prior,
    )
    _table(
        "3.2 — " + ("Balans — Passiva" if lang == "nl" else "Bilan — Passif"),
        "3.2",
        _DISPLAY_BS_PASSIVA if legal_form == "kap" else _DISPLAY_BS_PASSIVA_APP,
        _BS_PASSIVA_DIMS if legal_form == "kap" else _BS_PASSIVA_DIMS_APP,
        "part:m3",
        prior=has_prior,
    )
    # Turnover-disclosure fold: identical rule to write_xbrl — a folded filing
    # confides 70 and 60/61 into the 9900 gross margin, so the human-readable
    # render must not show (or inline-tag) them either.
    _pnl_display = (
        _DISPLAY_PNL
        if data.get("pnl_disclose_turnover")
        else [row for row in _DISPLAY_PNL if row[0] not in ("70", "60/61")]
    )
    _table(
        "4 — " + ("Resultatenrekening" if lang == "nl" else "Compte de résultats"),
        "4",
        _pnl_display,
        _PNL_DIMS,
        "part:m4",
        prior=has_prior,
    )
    _table(
        "5 — " + ("Resultaatverwerking" if lang == "nl" else "Affectations et prélèvements"),
        "5",
        _DISPLAY_APPROP,
        _APPROP_DIMS,
        "part:m5",
        prior=has_prior,
    )
    for sk, disp, dm, tnl, tfr in [
        (
            "6.1.1",
            _DISPLAY_FA_IVA,
            _FA_IVA_DIMS,
            "Staat immateriële vaste activa",
            "État immobilisations incorporelles",
        ),
        (
            "6.1.2",
            _DISPLAY_FA_MVA,
            _FA_MVA_DIMS,
            "Staat materiële vaste activa",
            "État immobilisations corporelles",
        ),
        (
            "6.1.3",
            _DISPLAY_FA_FVA,
            _FA_FVA_DIMS,
            "Staat financiële vaste activa",
            "État immobilisations financières",
        ),
    ]:
        _table(
            f"{sk} — " + (tnl if lang == "nl" else tfr), sk, disp, dm, "part:m6", prior=has_prior
        )

    # Annex sections (display numbers are schema-specific)
    _dn_capital = _display_map["capital"]
    # Own-share rubrics are model-dependent: an app (BV/SRL) has no capital
    # amount, and the MICRO model reports only the shares the company holds
    # itself — 8731/8732 (held by subsidiaries) are abridged-only.
    _cap_codes = set(_CAPITAL_CODES if legal_form == "kap" else _CAPITAL_CODES_APP)
    if schema == "micro":
        _cap_codes &= {"8721", "8722"}
    _cap_dims = {k: v for k, v in _CAPITAL_DIMS.items() if k in _cap_codes}
    _cap_display = [row for row in _DISPLAY_CAPITAL if row[0] in _cap_codes]
    # Both models title this section "État de l'apport" — never "du capital":
    # it reports treasury shares, not the company's own capital.
    _cap_title = "Staat van de inbreng" if lang == "nl" else "État de l'apport"
    _table(
        f"{_dn_capital} — {_cap_title}",
        "capital",
        _cap_display,
        _cap_dims,
        "part:m6",
        prior=False,
    )
    # The debt-maturity and "Résultats" notes exist in the ABRIDGED model only.
    # Absence of the key means the schema has no such section — never fall back
    # to a default number, which silently renders an out-of-model note under a
    # number that collides with the micro model's own 6.3/6.6.
    if "debts" in _display_map:
        _dn_debts = _display_map["debts"]
        _table(
            f"{_dn_debts} — " + ("Staat schulden" if lang == "nl" else "État des dettes"),
            "debts",
            _DISPLAY_DEBTS_MATURITY,
            _DEBTS_MATURITY_DIMS,
            "part:m6",
            prior=False,
        )
        _table(
            f"{_dn_debts} — " + ("Gewaarborgde schulden" if lang == "nl" else "Dettes garanties"),
            "debts",
            _DISPLAY_DEBTS_GUARANTEED,
            _DEBTS_GUARANTEED_DIMS,
            "part:m6",
            prior=False,
        )
    if "results" in _display_map:
        _table(
            f"{_display_map['results']} — " + ("Resultaten" if lang == "nl" else "Résultats"),
            "results",
            _DISPLAY_RESULTS,
            _RESULTS_DIMS,
            "part:m6",
            prior=has_prior,
        )

    # Off-balance sheet (both schemas)
    _dn_obs = _display_map["obs"]
    for sk, disp, tnl, tfr in [
        ("obs", _DISPLAY_OBS_PERSONAL, "Persoonlijke zekerheden", "Garanties personnelles"),
    ]:
        _table(
            f"{_dn_obs} — " + (tnl if lang == "nl" else tfr),
            sk,
            disp,
            _OBS_DIMS,
            "part:m6",
            prior=False,
        )
    _table(
        f"{_dn_obs} — "
        + (
            "Zakelijke zekerheden — eigen schulden"
            if lang == "nl"
            else "Garanties réelles — dettes propres"
        ),
        "obs",
        _DISPLAY_OBS_REAL,
        _OBS_DIMS,
        "part:m6",
        prior=False,
    )
    _table(
        f"{_dn_obs} — "
        + (
            "Zakelijke zekerheden — schulden van derden"
            if lang == "nl"
            else "Garanties réelles — dettes de tiers"
        ),
        "obs",
        _DISPLAY_OBS_REAL_THIRD,
        _OBS_DIMS,
        "part:m6",
        prior=False,
    )
    _table(
        f"{_dn_obs} — " + ("Pensioenen" if lang == "nl" else "Pensions"),
        "obs",
        _DISPLAY_OBS_PENSION,
        _OBS_DIMS,
        "part:m6",
        prior=False,
    )

    # Section 6.5 — text facts in iXBRL
    obs_texts = sections.get("obs_texts", {})
    obs_text_html = ""
    for text_key, tnl, tfr in [
        ("pension_text", "Basis en methoden van de raming", "Base et méthodes d'estimation"),
        (
            "obs_nature",
            "Aard en doel van niet in de balans opgenomen verrichtingen",
            "Nature et objectif des opérations non inscrites au bilan",
        ),
        (
            "obs_rights",
            "Andere rechten en verplichtingen hors bilan",
            "Autres droits et engagements hors bilan",
        ),
    ]:
        text_val = obs_texts.get(text_key, "")
        if text_val:
            label = tnl if lang == "nl" else tfr
            text_dims = dict(_OBS_TEXT_DIMS[text_key])
            text_dims["part"] = "part:m6"
            obs_text_html += f"<p><strong>{esc(label)}:</strong> {_ns(text_val, text_dims)}</p>\n"
    if obs_text_html:
        parts.append(obs_text_html)

    # Related parties.  Abridged 6.6 covers affiliated undertakings AND the
    # directors; the micro model's 6.4 covers the directors alone.
    _dn_related = _display_map["related"]
    if schema == "micro":
        _related_rows = _DISPLAY_RELATED_ADMIN
        _related_title = (
            "Relaties met bestuurders en zaakvoerders"
            if lang == "nl"
            else "Relations avec les administrateurs et gérants"
        )
    else:
        _related_rows = _DISPLAY_RELATED_AFFILIATED + _DISPLAY_RELATED_ADMIN
        _related_title = (
            "Verbonden ondernemingen" if lang == "nl" else "Relations entreprises liées"
        )
    _table(
        f"{_dn_related} — {_related_title}",
        "related",
        _related_rows,
        _RELATED_ENTERPRISES_DIMS,
        "part:m6",
        prior=False,
    )

    related_text = data.get("related_text", {})
    _rt_keys = ("text_shareholders", "text_subsidiaries", "text_directors")
    if any(related_text.get(k) for k in _rt_keys):
        h66 = f"<h2>{_dn_related} — "
        h66 += esc(
            "Transacties buiten marktvoorwaarden"
            if lang == "nl"
            else "Transactions hors conditions de marché"
        )
        h66 += "</h2>\n"
        for text_key, dcl_member, lbl_nl, lbl_fr in [
            ("text_shareholders", "dcl:m1", "Met aandeelhouders", "Avec les actionnaires"),
            ("text_subsidiaries", "dcl:m2", "Met dochterondernemingen", "Avec les filiales"),
            ("text_directors", "dcl:m3", "Met bestuurders", "Avec les administrateurs"),
        ]:
            txt = related_text.get(text_key, "")
            if txt:
                lbl = lbl_nl if lang == "nl" else lbl_fr
                tagged = _ns(
                    txt,
                    {"part": "part:m6", "prd": "prd:m1", "dcl": dcl_member, "rls": "rls:m1"},
                )
                h66 += f"<p><strong>{esc(lbl)}</strong>: {tagged}</p>\n"
        parts.append(h66)

    # Section 7.1 — Participations
    parts_list = data.get("7.1", [])
    if parts_list:
        h71 = "<h2>7.1 — "
        h71 += esc("Deelnemingen" if lang == "nl" else "Participations")
        h71 += "</h2>\n<table>\n<thead><tr>"
        h71 += "<th>" + esc("Naam" if lang == "nl" else "Dénomination") + "</th>"
        h71 += "<th>" + esc("Ondernemingsnr." if lang == "nl" else "N° d'entreprise") + "</th>"
        h71 += '<th class="amt">' + esc("%" if lang == "nl" else "%") + "</th>"
        eq_lbl = "Eigen vermogen" if lang == "nl" else "Capitaux propres"
        h71 += f'<th class="amt">{esc(eq_lbl)}</th>'
        res_lbl = "Resultaat" if lang == "nl" else "Résultat"
        h71 += f'<th class="amt">{esc(res_lbl)}</th>'
        bv_lbl = "Boekwaarde" if lang == "nl" else "Valeur comptable"
        h71 += f'<th class="amt">{esc(bv_lbl)}</th>'
        h71 += "</tr></thead>\n<tbody>\n"
        for p in parts_list:
            h71 += "<tr>"
            h71 += f"<td>{esc(p.get('name', ''))}</td>"
            h71 += f"<td>{esc(p.get('enterprise_nr', ''))}</td>"
            h71 += f'<td class="amt">{esc(p.get("pct", ""))}</td>'
            h71 += f'<td class="amt">{esc(p.get("equity", ""))}</td>'
            h71 += f'<td class="amt">{esc(p.get("result", ""))}</td>'
            h71 += f'<td class="amt">{esc(p.get("book_value", ""))}</td>'
            h71 += "</tr>\n"
        h71 += "</tbody></table>\n"
        parts.append(h71)

    # Section 7.2 — Unlimited liability
    ul_list = data.get("7.2", [])
    if ul_list:
        h72 = "<h2>7.2 — "
        h72 += esc("Onbeperkte aansprakelijkheid" if lang == "nl" else "Responsabilité illimitée")
        h72 += "</h2>\n<table>\n<thead><tr>"
        h72 += "<th>" + esc("Naam" if lang == "nl" else "Dénomination") + "</th>"
        h72 += "<th>" + esc("Rechtsvorm" if lang == "nl" else "Forme juridique") + "</th>"
        h72 += "<th>" + esc("Adres" if lang == "nl" else "Adresse") + "</th>"
        h72 += "<th>" + esc("Ondernemingsnr." if lang == "nl" else "N° d'entreprise") + "</th>"
        h72 += "<th>" + esc("Code") + "</th>"
        h72 += "</tr></thead>\n<tbody>\n"
        for e in ul_list:
            h72 += "<tr>"
            h72 += f"<td>{esc(e.get('name', ''))}</td>"
            h72 += f"<td>{esc(e.get('legal_form', ''))}</td>"
            h72 += f"<td>{esc(e.get('address', ''))}</td>"
            h72 += f"<td>{esc(e.get('enterprise_nr', ''))}</td>"
            h72 += f"<td>{esc(e.get('code', ''))}</td>"
            h72 += "</tr>\n"
        h72 += "</tbody></table>\n"
        parts.append(h72)

    # Section 8 — Shareholder structure
    sh_list = data.get("8", [])
    if sh_list:
        h8 = "<h2>8 — "
        h8 += esc("Aandeelhoudersstructuur" if lang == "nl" else "Structure de l'actionnariat")
        h8 += "</h2>\n<table>\n<thead><tr>"
        h8 += "<th>" + esc("Naam" if lang == "nl" else "Nom") + "</th>"
        id_lbl = (
            "Ondernemingsnr. / Rijksregisternr."
            if lang == "nl"
            else "N° d'entreprise / N° national"
        )
        h8 += f"<th>{esc(id_lbl)}</th>"
        h8 += '<th class="amt">' + esc("Aandelen" if lang == "nl" else "Actions") + "</th>"
        h8 += '<th class="amt">' + esc("%" if lang == "nl" else "%") + "</th>"
        h8 += "</tr></thead>\n<tbody>\n"
        for s in sh_list:
            h8 += "<tr>"
            h8 += f"<td>{esc(s.get('name', ''))}</td>"
            h8 += f"<td>{esc(s.get('id_number', ''))}</td>"
            h8 += f'<td class="amt">{esc(s.get("shares", ""))}</td>'
            h8 += f'<td class="amt">{esc(s.get("pct", ""))}</td>'
            h8 += "</tr>\n"
        h8 += "</tbody></table>\n"
        parts.append(h8)

    # Annex free-text pages 6.5 / 6.6.  6.5 (règles d'évaluation) is the first
    # item of the micro annex per art. 3:88 AR 29/04/2019 — it is emitted
    # whenever the filer has written it, and its absence is a defective deposit.
    for _akey, _anl, _afr in [
        ("valuation", "Waarderingsregels", "Règles d'évaluation"),
        (
            "other_info",
            "Andere inlichtingen in de toelichting",
            "Autres informations à communiquer dans l'annexe",
        ),
    ]:
        _atext = annex_text(sections, _akey)
        if not _atext:
            continue
        _ahtml = f"<h2>{_display_map[_akey]} — " + esc(_anl if lang == "nl" else _afr) + "</h2>\n"
        _ahtml += '<div class="annex-text" style="white-space: pre-wrap">'
        _ahtml += _ns(_atext, dict(_ANNEX_TEXT_DIMS[_akey]), element="str1")
        _ahtml += "</div>\n"
        parts.append(_ahtml)

    _dn_csa = _display_map["csa"]
    _csa_lbl = "Andere inlichtingen WVV" if lang == "nl" else "Autres informations CSA"
    _table(
        f"{_dn_csa} — {_csa_lbl}",
        "csa",
        _DISPLAY_CSA,
        _CSA_DIMS,
        "part:m6",
        prior=has_prior,
    )

    # Bilan social (custom multi-column tables)
    _dn_social = _display_map["social"]
    s11 = sections.get("social", {})
    joint_committees = data.get("social_joint_committees") or []
    has_bs11 = any(Decimal(v) != ZERO for v in s11.values()) or bool(joint_committees)

    def _nf_bs11(key: str, val_str: str) -> str:
        """Inline fact for a bilan-social cell (taxonomy-verified coordinates)."""
        cell = _BS11_CELLS.get(key)
        val = Decimal(val_str)
        if cell is None or val == ZERO:
            return esc(val_str) if val != ZERO else ""
        concept, dims = cell
        _n[1] += 1
        if concept in ("am1", "am2"):
            dv = val.quantize(Decimal("0.01"))
            return (
                f'<ix:nonFraction name="met:{concept}" contextRef="{_ctx(dims)}" '
                f'unitRef="EUR" decimals="2" format="ixt:num-comma-dot" '
                f'id="f{_n[1]}">{dv:,.2f}</ix:nonFraction>'
            )
        if concept in ("int3", "int4"):
            iv = int(val)
            return (
                f'<ix:nonFraction name="met:{concept}" contextRef="{_ctx(dims)}" '
                f'unitRef="PURE" decimals="5" format="ixt:num-comma-dot" '
                f'id="f{_n[1]}">{iv:,}</ix:nonFraction>'
            )
        # dec1 — up to one decimal
        dv = val.quantize(Decimal("0.1")).normalize()
        return (
            f'<ix:nonFraction name="met:dec1" contextRef="{_ctx(dims)}" '
            f'unitRef="PURE" decimals="5" format="ixt:num-comma-dot" '
            f'id="f{_n[1]}">{format(dv, "f")}</ix:nonFraction>'
        )

    if has_bs11:
        _soc_lbl = esc("Sociale balans" if lang == "nl" else "Bilan social")
        sh = f"<h2>{_dn_social} — {_soc_lbl}</h2>\n"

        # Commissions paritaires
        if joint_committees:
            cp_lbl = (
                "Nummers van de paritaire comités"
                if lang == "nl"
                else "Numéros des commissions paritaires"
            )
            cp_dims = {"bas": "bas:m110", "part": "part:m8"}
            cp_tags = []
            for idx, cp in enumerate(joint_committees, start=1):
                typed = {"open": ("id", str(idx))}
                tag = _ns(cp, cp_dims, typed)
                if cp in _JCC_ENUM_MEMBERS:
                    tag += _ne(
                        "jcc-enum",
                        f"jcc:m{cp}",
                        cp_dims,
                        typed,
                        display="",
                    )
                cp_tags.append(tag)
            sh += f"<p>{esc(cp_lbl)}: " + ", ".join(cp_tags) + "</p>\n"

        # I.A — Averages during year (3 columns + prior totals)
        ft_l = "Voltijds" if lang == "nl" else "Temps plein"
        pt_l = "Deeltijds" if lang == "nl" else "Temps partiel"
        tot_l = "Totaal (T) of totaal in VTE" if lang == "nl" else "Total (T) ou total en ETP"
        prior_l = "Vorig boekjaar (T/VTE)" if lang == "nl" else "Exercice précédent (T/ETP)"
        sh += (
            "<h3>"
            + esc("I.A — Gemiddelden boekjaar" if lang == "nl" else "I.A — Moyennes de l'exercice")
            + "</h3>\n"
        )
        sh += '<table>\n<thead><tr><th></th><th class="ref">Ref.</th>'
        sh += f'<th class="amt">{esc(ft_l)}</th>'
        sh += f'<th class="amt">{esc(pt_l)}</th>'
        sh += f'<th class="amt">{esc(tot_l)}</th>'
        sh += f'<th class="amt">{esc(prior_l)}</th>'
        sh += "</tr></thead>\n<tbody>\n"
        for code, nl_l, fr_l in _DISPLAY_BS11_1A:
            label = nl_l if lang == "nl" else fr_l
            keys = (f"{code}1", f"{code}2", f"{code}3", f"{code}3_prior")
            zc = ' class="zero-row"' if all(Decimal(s11.get(k, "0")) == ZERO for k in keys) else ""
            sh += f"<tr{zc}><td>{esc(label)}</td>"
            sh += f'<td class="ref">{code}</td>'
            for cell_key in keys:
                sh += f'<td class="amt">{_nf_bs11(cell_key, s11.get(cell_key, "0"))}</td>'
            sh += "</tr>\n"
        sh += "</tbody></table>\n"

        # I.B — Workers at year-end (3 columns)
        fte_l = "Totaal VTE" if lang == "nl" else "Total ETP"
        sh += (
            "<h3>"
            + esc("I.B — Op afsluitdatum" if lang == "nl" else "I.B — À la date de clôture")
            + "</h3>\n"
        )
        sh += '<table>\n<thead><tr><th></th><th class="ref">Ref.</th>'
        sh += f'<th class="amt">{esc(ft_l)}</th>'
        sh += f'<th class="amt">{esc(pt_l)}</th>'
        sh += f'<th class="amt">{esc(fte_l)}</th>'
        sh += "</tr></thead>\n<tbody>\n"
        for code, indent, nl_l, fr_l in _DISPLAY_BS11_1B:
            label = nl_l if lang == "nl" else fr_l
            pad = f' style="padding-left:{8 + indent * 16}px"'
            keys = tuple(f"{code}{suf}" for suf in ("_ft", "_pt", "_fte"))
            zc = ' class="zero-row"' if all(Decimal(s11.get(k, "0")) == ZERO for k in keys) else ""
            sh += f"<tr{zc}><td{pad}>{esc(label)}</td>"
            sh += f'<td class="ref">{code}</td>'
            for cell_key in keys:
                sh += f'<td class="amt">{_nf_bs11(cell_key, s11.get(cell_key, "0"))}</td>'
            sh += "</tr>\n"
        sh += "</tbody></table>\n"

        # II — Staff movements
        sh += (
            "<h3>"
            + esc("II — Personeelsverloop" if lang == "nl" else "II — Mouvements du personnel")
            + "</h3>\n"
        )
        sh += '<table>\n<thead><tr><th></th><th class="ref">Ref.</th>'
        sh += f'<th class="amt">{esc(ft_l)}</th>'
        sh += f'<th class="amt">{esc(pt_l)}</th>'
        sh += f'<th class="amt">{esc(fte_l)}</th>'
        sh += "</tr></thead>\n<tbody>\n"
        for code, nl_l, fr_l in _DISPLAY_BS11_2:
            label = nl_l if lang == "nl" else fr_l
            keys = tuple(f"{code}{suf}" for suf in ("_ft", "_pt", "_fte"))
            zc = ' class="zero-row"' if all(Decimal(s11.get(k, "0")) == ZERO for k in keys) else ""
            sh += f"<tr{zc}><td>{esc(label)}</td>"
            sh += f'<td class="ref">{code}</td>'
            for cell_key in keys:
                sh += f'<td class="amt">{_nf_bs11(cell_key, s11.get(cell_key, "0"))}</td>'
            sh += "</tr>\n"
        sh += "</tbody></table>\n"

        # III — Training
        men_l = "Mannen" if lang == "nl" else "Hommes"
        women_l = "Vrouwen" if lang == "nl" else "Femmes"
        sh += "<h3>" + esc("III — Opleiding" if lang == "nl" else "III — Formation") + "</h3>\n"
        sh += "<table>\n<thead><tr><th></th>"
        sh += f'<th class="amt">{esc(men_l)}</th>'
        sh += f'<th class="amt">{esc(women_l)}</th>'
        sh += "</tr></thead>\n<tbody>\n"
        for cm, cw, indent, nl_l, fr_l in _DISPLAY_BS11_3:
            label = nl_l if lang == "nl" else fr_l
            pad = f' style="padding-left:{8 + indent * 16}px"'
            both_zero = Decimal(s11.get(cm, "0")) == ZERO and Decimal(s11.get(cw, "0")) == ZERO
            zc = ' class="zero-row"' if both_zero else ""
            sh += f"<tr{zc}><td{pad}>{esc(label)}</td>"
            sh += f'<td class="amt">{_nf_bs11(cm, s11.get(cm, "0"))}</td>'
            sh += f'<td class="amt">{_nf_bs11(cw, s11.get(cw, "0"))}</td>'
            sh += "</tr>\n"
        sh += "</tbody></table>\n"
        parts.append(sh)

    # Section 13 (micro) / 14 (abridged) — conflits d'intérêts et contrats
    # (art. 7:103 / 5:77 / 7:231 al. 3 CSA).  Same shape as the
    # free-text annex pages: emitted only when the filer wrote it.
    _conflicts_text = annex_text(sections, "conflicts_of_interest")
    if _conflicts_text:
        _ck = conflicts_section_key(schema)
        _c_lbl = (
            "Belangenconflicten en overeenkomsten"
            if lang == "nl"
            else "Conflits d'intérêts et contrats"
        )
        _chtml = f"<h2>{_display_map[_ck]} — {esc(_c_lbl)}</h2>\n"
        _chtml += '<div class="annex-text" style="white-space: pre-wrap">'
        _chtml += _ns(_conflicts_text, dict(_CONFLICTS_TEXT_DIMS), element="str1")
        _chtml += "</div>\n"
        parts.append(_chtml)

    # Identification section
    ident = data.get("identification", {})
    fy = data["financial_year"]
    ih = (
        "<h2>1 — "
        + esc("Identificatiegegevens" if lang == "nl" else "Données d'identification")
        + "</h2>\n"
    )
    ih += '<table class="ident">\n'
    ih += f"<tr><td>{esc(_ident_label('enterprise_number', lang))}</td><td>"
    ih += _ns(ent_num, {"bas": "bas:m26", "part": "part:m2", "psn": "psn:m1", "qlt": "qlt:m1"})
    ih += "</td></tr>\n"
    name_val = ident.get("name") or data["entity"].get("name", "")
    if name_val:
        name_dims = {"bas": "bas:m29", "part": "part:m2", "psn": "psn:m1"}
        ih += f"<tr><td>{esc(_ident_label('name', lang))}</td>"
        ih += f"<td>{_ns(name_val, name_dims)}</td></tr>\n"
    lf_val = ident.get("legal_form") or data["entity"].get("legal_form", "")
    if lf_val:
        lgf_code = legal_form_code(lf_val)
        lf_dims = {"bas": "bas:m30", "part": "part:m2", "psn": "psn:m1"}
        ih += f"<tr><td>{esc(_ident_label('legal_form', lang))}</td><td>"
        if lgf_code:
            ih += _ne(
                "lgf-enum",
                f"lgf:{lgf_code}",
                lf_dims,
                element="list2",
                display=legal_form_label(lf_val, lang),
            )
        else:
            ih += _ns(lf_val, lf_dims)
        ih += "</td></tr>\n"
    for field, ctc in [
        ("street", "ctc:m1"),
        ("street_number", "ctc:m2"),
        ("postal_code", "ctc:m4"),
        ("city", "ctc:m5"),
        ("country", "ctc:m6"),
    ]:
        v = ident.get(field, "")
        if v:
            ih += f"<tr><td>{esc(_ident_label(field, lang))}</td><td>"
            ih += _ns(v, {"bas": "bas:m31", "ctc": ctc, "part": "part:m2", "psn": "psn:m1"})
            ih += "</td></tr>\n"
    if court := ident.get("court", ""):
        ih += f"<tr><td>{esc(_ident_label('court', lang))}</td><td>"
        ih += _ns(court, {"bas": "bas:m32", "part": "part:m2"})
        ih += "</td></tr>\n"
    if ad := ident.get("approval_date", ""):
        ih += f"<tr><td>{esc(_ident_label('approval_date', lang))}</td><td>"
        ih += _nd(ad, {"bas": "bas:m27", "evt": "evt:m1", "part": "part:m2"})
        ih += "</td></tr>\n"
    if dd := ident.get("deposit_date", ""):
        ih += f"<tr><td>{esc(_ident_label('deposit_date', lang))}</td><td>"
        ih += _nd(dd, {"bas": "bas:m27", "evt": "evt:m2", "part": "part:m2"})
        ih += "</td></tr>\n"
    ih += f"<tr><td>{esc(_ident_label('fy_from', lang))}</td><td>"
    ih += _nd(fy["from"], {"bas": "bas:m27", "mmt": "mmt:m1", "part": "part:m2", "prd": "prd:m1"})
    ih += f"</td></tr>\n<tr><td>{esc(_ident_label('fy_to', lang))}</td><td>"
    ih += _nd(fy["to"], {"bas": "bas:m27", "mmt": "mmt:m2", "part": "part:m2", "prd": "prd:m1"})
    ih += "</td></tr>\n"
    py = data.get("prior_year")
    if py:
        ih += f"<tr><td>{esc(_ident_label('prior_fy_from', lang))}</td><td>"
        ih += _nd(
            py["from"], {"bas": "bas:m27", "mmt": "mmt:m1", "part": "part:m2", "prd": "prd:m2"}
        )
        ih += f"</td></tr>\n<tr><td>{esc(_ident_label('prior_fy_to', lang))}</td><td>"
        ih += _nd(py["to"], {"bas": "bas:m27", "mmt": "mmt:m2", "part": "part:m2", "prd": "prd:m2"})
        ih += "</td></tr>\n"
    ih += "</table>\n"

    # Section 2.1 — Directors (natural persons, psn:m12 per BNB taxonomy)
    directors = data.get("directors", [])
    if directors:
        dh = "<h2>2.1 — " + esc("Bestuurders" if lang == "nl" else "Administrateurs") + "</h2>\n"
        dh += "<table>\n<thead><tr>"
        dh += f"<th>{'Naam' if lang == 'nl' else 'Nom'}</th>"
        dh += f"<th>{'Functie' if lang == 'nl' else 'Fonction'}</th>"
        dh += f"<th>{'Adres' if lang == 'nl' else 'Adresse'}</th>"
        dh += f"<th>{'Begin mandaat' if lang == 'nl' else 'Début mandat'}</th>"
        dh += f"<th>{'Einde mandaat' if lang == 'nl' else 'Fin mandat'}</th>"
        dh += "</tr></thead>\n<tbody>\n"
        for director in directors:
            first_name = director.get("first_name", "")
            last_name = director.get("last_name", "")
            if not first_name and not last_name and (full := director.get("name", "")):
                parts_n = full.split(None, 1)
                first_name = parts_n[0]
                last_name = parts_n[1] if len(parts_n) > 1 else ""
            if not last_name:
                continue
            display_name = f"{first_name} {last_name}".strip()
            function = director.get("function", "")
            start = director.get("start", "")
            end = director.get("end", "")
            name_typed = {"afnp": first_name, "annp": last_name}
            ab = {"bas": "bas:m31", "part": "part:m2", "psn": "psn:m12"}
            dh += "<tr>"
            dh += f"<td>{esc(display_name)}</td>"
            if function:
                d = {"bas": "bas:m28", "dcl": "dcl:m27", "part": "part:m2", "psn": "psn:m12"}
                dh += (
                    f"<td>{_ns(director_function_label(function, lang), d, typed_dims=name_typed)}"
                    "</td>"
                )
            else:
                dh += "<td></td>"
            addr_parts = []
            atc_code = director.get("address_type", "m001")
            atc_val = f"atc:{atc_code}"
            # The address-type enum is a tagged fact the deposit needs, but the
            # visible table already heads the column "Adresse"/"Adres" — render
            # it hidden, with no textual prefix (the old prefix printed an
            # invented Dutch label, "Woonadres", regardless of the filing
            # language).
            addr_parts.append(
                _ne(
                    "atc-enum",
                    atc_val,
                    {**ab, "dcl": "dcl:m7"},
                    typed_dims=name_typed,
                    display="",
                )
            )
            if s := director.get("street"):
                addr_parts.append(_ns(s, {**ab, "ctc": "ctc:m1"}, typed_dims=name_typed))
            if sn := director.get("street_number"):
                addr_parts.append(_ns(sn, {**ab, "ctc": "ctc:m2"}, typed_dims=name_typed))
            dcountry = director.get("country", "BE")
            if pc := director.get("postal_code"):
                if dcountry == "BE":
                    addr_parts.append(
                        _ne(
                            "pcd-enum",
                            f"pcd:m{pc}",
                            {**ab, "ctc": "ctc:m4"},
                            typed_dims=name_typed,
                            display=pc,
                        )
                    )
                else:
                    addr_parts.append(_ns(pc, {**ab, "ctc": "ctc:m4"}, typed_dims=name_typed))
            if ct := director.get("city"):
                addr_parts.append(_ns(ct, {**ab, "ctc": "ctc:m5"}, typed_dims=name_typed))
            addr_parts.append(
                _ne(
                    "cty-enum",
                    f"cty:m{dcountry}",
                    {**ab, "ctc": "ctc:m6"},
                    typed_dims=name_typed,
                    display=dcountry,
                )
            )
            # The address-type enum renders as nothing (its fact is hidden), so
            # drop the empty segment rather than joining a leading space in.
            dh += f"<td>{' '.join(p for p in addr_parts if p)}</td>"
            dh += f"<td>{esc(start)}</td>"
            dh += f"<td>{esc(end)}</td>"
            dh += "</tr>\n"
        dh += "</tbody></table>\n"
        parts.insert(0, dh)

    # Identification page — document type checkboxes and prior year declaration
    id_base = {"bas": "bas:m28", "part": "part:m2"}

    def _add_ixbrl_bln(value: bool, dims: dict[str, str]) -> str:
        _n[1] += 1
        return (
            f'<ix:nonNumeric name="met:bln1" contextRef="{_ctx(dims)}" '
            f'id="f{_n[1]}">{"true" if value else "false"}</ix:nonNumeric>'
        )

    for dcl_member, answer in _identification_declarations(data):
        ih += _add_ixbrl_bln(answer, {**id_base, "dcl": dcl_member})

    # Section 2.2 — Accountant declaration
    acct_verified = data.get("accountant_verified", False)
    acct_dims = {"bas": "bas:m28", "dcl": "dcl:m28", "part": "part:m2", "psn": "psn:m16"}
    _n[1] += 1
    acct_val = "true" if acct_verified else "false"
    acct_lbl = "Nazicht of correctie" if lang == "nl" else "Vérification ou correction"
    acct_title = "Verklaring accountant" if lang == "nl" else "Déclaration comptable"
    acct_html = (
        f"<h2>2.2 — {esc(acct_title)}</h2>\n"
        f"<p>{esc(acct_lbl)}: "
        f'<ix:nonNumeric name="met:bln1" contextRef="{_ctx(acct_dims)}" '
        f'id="f{_n[1]}">{acct_val}</ix:nonNumeric></p>\n'
    )
    parts.insert(1 if directors else 0, acct_html)

    # Build context XML for ix:resources
    cx = []
    for cid, dims, typed in _ctx_list:
        cx.append(f'      <xbrli:context id="{cid}">')
        cx.append("        <xbrli:entity>")
        cx.append(
            f'          <xbrli:identifier scheme="{_ENTITY_SCHEME}">{ent_num}</xbrli:identifier>'
        )
        cx.append("        </xbrli:entity>")
        cx.append("        <xbrli:period>")
        cx.append(f"          <xbrli:instant>{instant}</xbrli:instant>")
        cx.append("        </xbrli:period>")
        if dims or typed:
            cx.append("        <xbrli:scenario>")
            for dk, dv in sorted(dims.items()):
                em = f"dim:{dk}"
                cx.append(
                    f"          <xbrldi:explicitMember"
                    f' dimension="{em}">'
                    f"{dv}</xbrldi:explicitMember>"
                )
            for dk, dv in sorted(typed.items()):
                elem, text = dv if isinstance(dv, tuple) else ("str", dv)
                cx.append(
                    f'          <xbrldi:typedMember dimension="dim:{dk}">'
                    f"<open:{elem}>{_html_escape(text)}</open:{elem}>"
                    f"</xbrldi:typedMember>"
                )
            cx.append("        </xbrli:scenario>")
        cx.append("      </xbrli:context>")
    ctx_xml = "\n".join(cx)

    # ix:hidden holds the enum facts whose token must never reach the body
    # .  It is a sequence of one or more facts and comes first in
    # ix:header, per the iXBRL 1.1 content model (hidden, references, resources).
    hidden_xml = (
        "  <ix:hidden>\n" + "".join(f"    {tag}\n" for tag in hidden_facts) + "  </ix:hidden>\n"
        if hidden_facts
        else ""
    )

    # The hidden facts carry the only occurrence of their own enum prefixes
    # (lgf:, atc:, cty:, …), so they must be scanned for the xmlns declarations
    # too — otherwise moving them out of the body emits undeclared prefixes.
    _all_content = ctx_xml + hidden_xml + ih + "".join(parts)
    all_ns = {**_DIM_NAMESPACES, **enum_ns_map}
    ns_attrs = "\n".join(
        f'  xmlns:{p}="{u}"' for p, u in sorted(all_ns.items()) if f"{p}:" in _all_content
    )
    name = esc(data["entity"]["name"])
    ttl = f"{'Jaarrekening' if lang == 'nl' else 'Comptes annuels'} {year} — {name}"

    html = f"""<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml"
  xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
  xmlns:ixt="http://www.xbrl.org/inlineXBRL/transformation/2020-02-12"
  xmlns:xbrli="{_XBRL_NS}"
  xmlns:xbrldi="{_XBRLDI_NS}"
  xmlns:link="{_LINK_NS}"
  xmlns:xlink="{_XLINK_NS}"
  xmlns:iso4217="{_ISO4217_NS}"
{ns_attrs}
  xml:lang="{lang}">
<head>
<meta charset="UTF-8"/>
<title>{ttl}</title>
<style>
{_IXBRL_CSS}</style>
</head>
<body>
<ix:header>
{hidden_xml}  <ix:references>
    <link:schemaRef xlink:type="simple" xlink:href="{schema_href}"/>
  </ix:references>
  <ix:resources>
{ctx_xml}
    <xbrli:unit id="EUR">
      <xbrli:measure>iso4217:EUR</xbrli:measure>
    </xbrli:unit>
    <xbrli:unit id="PURE">
      <xbrli:measure>xbrli:pure</xbrli:measure>
    </xbrli:unit>
  </ix:resources>
</ix:header>
<div class="header">
  <h1>{ttl}</h1>
  <p class="subtitle">{data["model"]} · {_ixbrl_subtitle(schema, legal_form, lang)}</p>
  <label class="zero-toggle"><input type="checkbox"
    onclick="document.body.className = this.checked ? 'hide-zeros' : ''"/> {
        "Nullijnen verbergen" if lang == "nl" else "Masquer les lignes à zéro"
    }</label>
</div>
{ih}
{"".join(parts)}
</body>
</html>"""
    Path(output_path).write_text(html, "utf-8")


# ---------------------------------------------------------------------------
# Section status for the filing preparation UI
# ---------------------------------------------------------------------------


@dataclass
class SectionStatus:
    key: str
    display_key: str
    label_nl: str
    label_fr: str
    section_type: str
    status: str
    has_data: bool


# Schema-specific section lists: (internal_key, display_key, label_nl, label_fr, type)
# For common sections, internal_key == display_key (no ambiguity).
# For annex/post-annex, internal_key is a neutral name, display_key is schema-specific.
_COMMON_SECTIONS = [
    ("identification", "1", "Identificatiegegevens", "Données d'identification", "semi"),
    ("2.1", "2.1", "Bestuurders", "Administrateurs", "semi"),
    ("2.2", "2.2", "Verklaring accountant", "Déclaration de vérification", "manual"),
    ("3.1", "3.1", "Balans — Activa", "Bilan — Actif", "auto"),
    ("3.2", "3.2", "Balans — Passiva", "Bilan — Passif", "auto"),
    ("4", "4", "Resultatenrekening", "Compte de résultats", "auto"),
    ("5", "5", "Resultaatverwerking", "Affectations et prélèvements", "auto"),
    ("6.1.1", "6.1.1", "Staat IVA", "État immob. incorporelles", "auto"),
    ("6.1.2", "6.1.2", "Staat MVA", "État immob. corporelles", "auto"),
    ("6.1.3", "6.1.3", "Staat FVA", "État immob. financières", "auto"),
]

_MICRO_ANNEX = [
    ("capital", "6.2", "Staat inbreng", "État de l'apport", "semi"),
    ("obs", "6.3", "Hors bilan", "Droits et engagements hors bilan", "semi"),
    # Same storage key as the abridged model's 6.6 — the micro note keeps only
    # the directors' rubrics (9500/9501/9502); 9294/9295 are abridged-only.
    ("related", "6.4", "Relaties bestuurders", "Relations administrateurs et gérants", "semi"),
    ("valuation", "6.5", "Waarderingsregels", "Règles d'évaluation", "manual"),
    ("other_info", "6.6", "Andere inlichtingen", "Autres informations annexe", "manual"),
]

_ABRIDGED_ANNEX = [
    ("capital", "6.2", "Staat kapitaal", "État du capital", "semi"),
    ("debts", "6.3", "Staat schulden", "État des dettes", "semi"),
    ("results", "6.4", "Resultaten", "Résultats", "auto"),
    ("obs", "6.5", "Hors bilan", "Droits et engagements hors bilan", "semi"),
    ("related", "6.6", "Verbonden ondernemingen", "Relations entreprises liées", "semi"),
    ("consolidation", "6.7", "Verklaring consolidatie", "Déclaration comptes consolidés", "manual"),
    ("valuation", "6.8", "Waarderingsregels", "Règles d'évaluation", "manual"),
    ("other_info", "6.9", "Andere inlichtingen", "Autres informations annexe", "manual"),
]

_MICRO_POST_ANNEX = [
    ("7.1", "7.1", "Deelnemingen", "Participations", "semi"),
    ("7.2", "7.2", "Onbeperkte aansprakelijkheid", "Responsabilité illimitée", "semi"),
    ("csa", "8", "Andere inlichtingen WVV", "Autres informations CSA", "semi"),
    ("9", "9", "Jaarverslag", "Rapport de gestion", "manual"),
    ("10", "10", "Verslag commissarissen", "Rapport des commissaires", "manual"),
    ("social", "11", "Sociale balans", "Bilan social", "semi"),
    ("12", "12", "Bezoldigingsverslag", "Rapport de rémunération", "manual"),
    ("13", "13", "Belangenconflicten", "Conflits d'intérêts et contrats", "manual"),
    ("14", "14", "Verslag raad van toezicht", "Rapport du conseil de surveillance", "manual"),
    (
        "15",
        "15",
        "Jaarrekening onbeperkte aansprakelijkheid",
        "Comptes annuels responsabilité illimitée",
        "manual",
    ),
    ("16", "16", "Andere documenten", "Autres documents", "manual"),
]

_ABRIDGED_POST_ANNEX = [
    ("7.1", "7.1", "Deelnemingen", "Participations", "semi"),
    ("7.2", "7.2", "Onbeperkte aansprakelijkheid", "Responsabilité illimitée", "semi"),
    ("csa", "9", "Andere inlichtingen WVV", "Autres informations CSA", "semi"),
    ("10", "10", "Jaarverslag", "Rapport de gestion", "manual"),
    ("11", "11", "Verslag commissarissen", "Rapport des commissaires", "manual"),
    ("social", "12", "Sociale balans", "Bilan social", "semi"),
    ("13", "13", "Bezoldigingsverslag", "Rapport de rémunération", "manual"),
    ("14", "14", "Belangenconflicten", "Conflits d'intérêts et contrats", "manual"),
    ("15", "15", "Verslag raad van toezicht", "Rapport du conseil de surveillance", "manual"),
    (
        "16",
        "16",
        "Jaarrekening onbeperkte aansprakelijkheid",
        "Comptes annuels responsabilité illimitée",
        "manual",
    ),
    ("17", "17", "Andere documenten", "Autres documents", "manual"),
]


def _get_sections_for_schema(schema: str) -> list[tuple[str, str, str, str, str]]:
    """Return full ordered section list for the given schema."""
    if schema == "micro":
        return _COMMON_SECTIONS + _MICRO_ANNEX + _MICRO_POST_ANNEX
    return _COMMON_SECTIONS + _ABRIDGED_ANNEX + _ABRIDGED_POST_ANNEX


def filing_section_status(
    conn: Connection, year: int, schema: str = "micro"
) -> list[SectionStatus]:
    """Return status of each filing section for the given year."""
    require_corporate(conn)
    filing_data = load_all_filing_data(conn, year)

    result = []
    for key, display_key, nl, fr, stype in _get_sections_for_schema(schema):
        has_data = key in filing_data
        sans_objet = filing_data.get(key, {}).get("sans_objet", False)

        if stype == "auto":
            status = "computed"
        elif sans_objet:
            status = "sans_objet"
        elif has_data:
            status = "filled"
        else:
            status = "empty"

        result.append(
            SectionStatus(
                key=key,
                display_key=display_key,
                label_nl=nl,
                label_fr=fr,
                section_type=stype,
                status=status,
                has_data=has_data,
            )
        )
    return result
