-- komptine database schema
-- Belgian double-entry accounting system (PCMN / Belgian VAT)

CREATE TABLE IF NOT EXISTS _migrations (
    name TEXT PRIMARY KEY,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS accounts (
    code TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    account_type TEXT NOT NULL CHECK(account_type IN ('asset', 'liability', 'equity', 'income', 'expense')),
    parent_code TEXT,
    is_active INTEGER DEFAULT 1,
    doc_required INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);


CREATE TABLE IF NOT EXISTS bank_accounts (
    iban TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'EUR',
    account_code TEXT NOT NULL REFERENCES accounts(code),
    label TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (iban, currency)
);

CREATE TABLE IF NOT EXISTS bank_transactions (
    id INTEGER PRIMARY KEY,
    bank_account TEXT NOT NULL,
    tx_date TEXT NOT NULL,
    booking_date TEXT NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'EUR',
    counterparty_name TEXT,
    counterparty_account TEXT,
    structured_comm TEXT,
    free_comm TEXT,
    bank_ref TEXT,
    raw_data TEXT,
    import_batch TEXT NOT NULL,
    account_locked INTEGER DEFAULT 0,
    doc_not_required INTEGER DEFAULT 0,
    entity_id INTEGER REFERENCES entities(id),
    account_code TEXT REFERENCES accounts(code),
    notes TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(bank_account, currency, bank_ref)
);

-- One statement of an account imported from CODA or a statement file, with or
-- without movements: its balances, dates and number, so that the next import is
-- chained to it (a missing statement netting to zero cannot pass) and a second,
-- different reading of it is refused. `statement_key` is the prefix of the
-- `bank_ref` of its movements. Written only by `bank.import_bank_csv` (through
-- `statements.record_statements`).
CREATE TABLE IF NOT EXISTS bank_statements (
    id INTEGER PRIMARY KEY,
    bank_account TEXT NOT NULL,
    currency TEXT NOT NULL,
    statement_key TEXT NOT NULL,
    number TEXT NOT NULL,
    sequence INTEGER,
    opening_date TEXT NOT NULL,
    opening_balance TEXT NOT NULL,
    closing_date TEXT NOT NULL,
    closing_balance TEXT NOT NULL,
    movements INTEGER NOT NULL,
    import_batch TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(bank_account, currency, statement_key)
);

CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    composite_hash TEXT NOT NULL,
    document_type TEXT NOT NULL CHECK(document_type IN (
        'purchase_invoice', 'sale_invoice',
        'credit_note_purchase_reversal', 'credit_note_sale_reversal',
        'tax_govt', 'receipt', 'other'
    )),
    supplier_or_customer TEXT NOT NULL,
    document_number TEXT NOT NULL,
    document_date TEXT NOT NULL,
    due_date TEXT,
    amount_excl_vat TEXT NOT NULL,
    vat_amount TEXT NOT NULL,
    amount_incl_vat TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'EUR',
    description TEXT,
    source_file TEXT NOT NULL,
    structured_comm TEXT,
    supplier_country_code TEXT,
    supplier_vat TEXT,
    import_batch TEXT,
    file_key TEXT NOT NULL DEFAULT '',
    payment_reference TEXT,
    document_date_extracted TEXT,
    is_void INTEGER DEFAULT 0,
    not_invoice_or_assimilated INTEGER DEFAULT 0,
    duplicate_of TEXT REFERENCES documents(id),
    entity_id INTEGER REFERENCES entities(id),
    addressee_entity_id INTEGER REFERENCES entities(id),
    -- No vat_deducted* here: whether the accountant deducted an invoice's input
    -- VAT is DERIVED from accountant_journal_bookings at read time
    -- (vat.vat_timebar_states), never stored.
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS document_vat_lines (
    id INTEGER PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(id),
    vat_rate TEXT NOT NULL,
    base_amount TEXT NOT NULL,
    vat_amount TEXT NOT NULL,
    vat_grid_code TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS journal_entries (
    id INTEGER PRIMARY KEY,
    entry_date TEXT NOT NULL,
    journal_code TEXT NOT NULL,
    description TEXT NOT NULL,
    bank_transaction_id INTEGER REFERENCES bank_transactions(id),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(bank_transaction_id)  -- each bank tx may produce at most one journal entry (NULLs exempt)
);

CREATE TABLE IF NOT EXISTS entry_deletions (
    id INTEGER PRIMARY KEY,
    original_entry_id INTEGER NOT NULL,
    entry_date TEXT NOT NULL,
    journal_code TEXT NOT NULL,
    description TEXT NOT NULL,
    bank_transaction_id INTEGER,
    lines_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    deleted_by TEXT,
    deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS journal_entry_lines (
    id INTEGER PRIMARY KEY,
    entry_id INTEGER NOT NULL REFERENCES journal_entries(id),
    account_code TEXT NOT NULL REFERENCES accounts(code),
    debit TEXT NOT NULL DEFAULT '0',
    credit TEXT NOT NULL DEFAULT '0',
    description TEXT,
    original_currency TEXT,
    original_amount TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS allocations (
    id INTEGER PRIMARY KEY,
    bank_transaction_id INTEGER NOT NULL REFERENCES bank_transactions(id),
    document_id TEXT NOT NULL REFERENCES documents(id),
    allocated_amount TEXT NOT NULL,
    journal_entry_id INTEGER REFERENCES journal_entries(id),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(bank_transaction_id, document_id)
);

CREATE TABLE IF NOT EXISTS entry_document_links (
    id INTEGER PRIMARY KEY,
    entry_id INTEGER NOT NULL REFERENCES journal_entries(id),
    document_id TEXT NOT NULL REFERENCES documents(id),
    allocated_amount TEXT NOT NULL,
    vat_date TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    -- 'book_unpaid' for the closing entry of an invoice booked unpaid, NULL otherwise
    -- (migrations/508_entry_link_origin.sql)
    origin TEXT,
    UNIQUE(entry_id, document_id)
);

CREATE INDEX IF NOT EXISTS idx_edl_entry ON entry_document_links(entry_id);
CREATE INDEX IF NOT EXISTS idx_edl_document ON entry_document_links(document_id);

CREATE TABLE IF NOT EXISTS bank_transaction_implied_vat (
    bank_transaction_id INTEGER PRIMARY KEY REFERENCES bank_transactions(id),
    source_bank_transaction_id INTEGER NOT NULL REFERENCES bank_transactions(id),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_implied_vat_source
    ON bank_transaction_implied_vat(source_bank_transaction_id);

CREATE TABLE IF NOT EXISTS bank_transaction_offsets (
    id INTEGER PRIMARY KEY,
    bank_transaction_id INTEGER NOT NULL REFERENCES bank_transactions(id),
    offset_transaction_id INTEGER NOT NULL REFERENCES bank_transactions(id),
    amount TEXT NOT NULL,
    note TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE(bank_transaction_id, offset_transaction_id)
);

CREATE INDEX IF NOT EXISTS idx_bto_bank_tx ON bank_transaction_offsets(bank_transaction_id);
CREATE INDEX IF NOT EXISTS idx_bto_offset_tx ON bank_transaction_offsets(offset_transaction_id);

CREATE TABLE IF NOT EXISTS exchange_rates (
    id INTEGER PRIMARY KEY,
    from_currency TEXT NOT NULL,
    to_currency TEXT NOT NULL,
    rate_date TEXT NOT NULL,
    rate TEXT NOT NULL,
    source TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(from_currency, to_currency, rate_date)
);

CREATE TABLE IF NOT EXISTS vat_submissions (
    id INTEGER PRIMARY KEY,
    period_type TEXT NOT NULL,
    year INTEGER NOT NULL,
    period INTEGER NOT NULL,
    submission_date TEXT NOT NULL,
    grid_data TEXT NOT NULL,
    amount_due TEXT,
    reference TEXT,
    notes TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(year, period, period_type)
);

-- Regularisations of a periodic VAT return (grid 61: in favour of the State, 62: in
-- favour of the company), for the companies whose returns komptine prepares
-- (komptine.vat_filing). Each carries its basis — the explanatory notice asks for the
-- supporting documents to be kept. Written only by vat_filing.add_regularisation /
-- delete_regularisation (audited, refused once the quarter is filed); never raw SQL.
CREATE TABLE IF NOT EXISTS vat_regularisations (
    id INTEGER PRIMARY KEY,
    period_type TEXT NOT NULL CHECK (period_type IN ('quarter', 'month')),
    year INTEGER NOT NULL,
    period INTEGER NOT NULL,
    grid TEXT NOT NULL CHECK (grid IN ('61', '62')),
    amount TEXT NOT NULL,
    basis TEXT NOT NULL,
    document_id TEXT REFERENCES documents(id),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_vat_regularisations_period
    ON vat_regularisations(period_type, year, period);

-- A quarterly VAT return filed from komptine (komptine.vat_filing.record_filing, from the stored
-- export of the file uploaded): the exact grids (in vat_submissions, which every
-- reconciliation reads), when, under which Intervat reference, and the SHA-256 of the XML
-- uploaded. vat_filing_lines is its manifest: what each source put in each grid
-- ('placed'), and what each document contributes in its own right ('natural') — so that a
-- later change becomes a regularisation in the next return, never a change of a filed
-- one. unabsorbed: credit notes received the grids could not absorb, deducted from the
-- next return (SPF notice n° 163; per credit note in the 'carried_out' placed lines).
-- Written only by record_filing (audited); never raw SQL.
CREATE TABLE IF NOT EXISTS vat_filings (
    id INTEGER PRIMARY KEY,
    submission_id INTEGER NOT NULL UNIQUE REFERENCES vat_submissions(id),
    period_type TEXT NOT NULL CHECK (period_type IN ('quarter', 'month')),
    year INTEGER NOT NULL,
    period INTEGER NOT NULL,
    xml_sha256 TEXT NOT NULL,
    restitution INTEGER NOT NULL,
    client_listing_nihil INTEGER NOT NULL,
    filed_on TEXT NOT NULL,
    intervat_reference TEXT,
    recorded_by TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now')),
    unabsorbed TEXT NOT NULL DEFAULT '{}',
    UNIQUE (period_type, year, period)
);
CREATE TABLE IF NOT EXISTS vat_filing_lines (
    filing_id INTEGER NOT NULL REFERENCES vat_filings(id),
    kind TEXT NOT NULL CHECK (kind IN ('placed', 'natural')),
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    line_id INTEGER,
    grid TEXT NOT NULL,
    amount TEXT NOT NULL,
    -- The contribution's note and the figures of the document line behind
    -- it, as declared (a replaced line's id is reused).
    note TEXT NOT NULL DEFAULT '',
    line_rate TEXT,
    line_base TEXT,
    line_vat TEXT,
    line_grid TEXT
);
CREATE INDEX IF NOT EXISTS idx_vat_filing_lines_filing ON vat_filing_lines(filing_id);
CREATE INDEX IF NOT EXISTS idx_vat_filing_lines_source ON vat_filing_lines(source, source_id);

-- Every VAT return file komptine hands out, with what it declares: the
-- SHA-256 of its bytes, the grids, the manifest of every contribution with its line's
-- figures, the carry, the refund and « client listing nil » answers, who and when. One
-- row per export whose file or manifest differs from the file's last export (the same
-- bytes can stand for other documents). The filing is recorded from the
-- latest export of the file uploaded, never from a re-render. Written only by
-- vat_filing.export_return; never raw SQL.
CREATE TABLE IF NOT EXISTS vat_exports (
    id INTEGER PRIMARY KEY,
    period_type TEXT NOT NULL CHECK (period_type IN ('quarter', 'month')),
    year INTEGER NOT NULL,
    period INTEGER NOT NULL,
    xml_sha256 TEXT NOT NULL,
    grid_data TEXT NOT NULL,
    manifest TEXT NOT NULL,
    unabsorbed TEXT NOT NULL,
    restitution INTEGER NOT NULL,
    client_listing_nihil INTEGER NOT NULL,
    exported_by TEXT NOT NULL,
    exported_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_vat_exports_file
    ON vat_exports(period_type, year, period, xml_sha256);

-- The playbook steps only the agent can say are done (komptine doctor done): the review
-- (06) and the handover (09) of a year. Writer: komptine.doctor.mark_done, audited.
-- books_fingerprint: the digest of the books the mark covered; doctor
-- reads a mark whose books changed since, or NULL, as stale.
CREATE TABLE IF NOT EXISTS playbook_steps (
    year INTEGER NOT NULL,
    step TEXT NOT NULL CHECK (step IN ('06', '09')),
    done_by TEXT NOT NULL,
    note TEXT NOT NULL,
    done_at TEXT NOT NULL DEFAULT (datetime('now')),
    books_fingerprint TEXT,
    PRIMARY KEY (year, step)
);

CREATE TABLE IF NOT EXISTS counterparty_rules (
    id INTEGER PRIMARY KEY,
    entity_id INTEGER REFERENCES entities(id),
    category TEXT,
    default_account_code TEXT NOT NULL REFERENCES accounts(code),
    description TEXT,
    account_code_incoming TEXT REFERENCES accounts(code),
    account_code_outgoing TEXT REFERENCES accounts(code),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_counterparty_rules_category ON counterparty_rules(category);

CREATE TABLE IF NOT EXISTS company_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Indexes for common query patterns
CREATE INDEX IF NOT EXISTS idx_bank_tx_date ON bank_transactions(tx_date);
CREATE INDEX IF NOT EXISTS idx_bank_tx_entity ON bank_transactions(entity_id);
CREATE INDEX IF NOT EXISTS idx_documents_date ON documents(document_date);
CREATE INDEX IF NOT EXISTS idx_documents_composite ON documents(composite_hash);
CREATE INDEX IF NOT EXISTS idx_documents_type ON documents(document_type);
CREATE INDEX IF NOT EXISTS idx_documents_entity ON documents(entity_id);
CREATE INDEX IF NOT EXISTS idx_documents_addressee ON documents(addressee_entity_id) WHERE addressee_entity_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_documents_live_duplicate
    ON documents(duplicate_of) WHERE is_void = 0 AND duplicate_of IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_documents_dedup ON documents(supplier_or_customer, document_date, amount_incl_vat) WHERE is_void = 0;
CREATE INDEX IF NOT EXISTS idx_documents_structured_comm ON documents(structured_comm) WHERE is_void = 0 AND structured_comm IS NOT NULL AND structured_comm != '';
CREATE INDEX IF NOT EXISTS idx_journal_entries_date ON journal_entries(entry_date);
CREATE INDEX IF NOT EXISTS idx_journal_entries_bank_tx ON journal_entries(bank_transaction_id);
CREATE INDEX IF NOT EXISTS idx_entry_deletions_original ON entry_deletions(original_entry_id);
CREATE INDEX IF NOT EXISTS idx_entry_deletions_date ON entry_deletions(deleted_at);
CREATE INDEX IF NOT EXISTS idx_journal_entries_journal ON journal_entries(journal_code);
CREATE INDEX IF NOT EXISTS idx_journal_entries_code_date ON journal_entries(journal_code, entry_date);
CREATE INDEX IF NOT EXISTS idx_journal_entry_lines_entry ON journal_entry_lines(entry_id);
CREATE INDEX IF NOT EXISTS idx_journal_entry_lines_account ON journal_entry_lines(account_code);
CREATE INDEX IF NOT EXISTS idx_document_vat_lines_doc ON document_vat_lines(document_id);
CREATE INDEX IF NOT EXISTS idx_exchange_rates_lookup ON exchange_rates(from_currency, to_currency, rate_date);
CREATE INDEX IF NOT EXISTS idx_jel_entry_account ON journal_entry_lines(entry_id, account_code);
CREATE INDEX IF NOT EXISTS idx_je_date_banktx ON journal_entries(entry_date, bank_transaction_id);

CREATE TABLE IF NOT EXISTS fixed_assets (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    asset_account TEXT NOT NULL REFERENCES accounts(code),
    depreciation_account TEXT NOT NULL REFERENCES accounts(code),
    accumulated_account TEXT NOT NULL REFERENCES accounts(code),
    acquisition_date TEXT NOT NULL,
    acquisition_cost TEXT NOT NULL,
    useful_life_years INTEGER NOT NULL CHECK(useful_life_years > 0),
    method TEXT NOT NULL DEFAULT 'linear' CHECK(method IN ('linear')),
    residual_value TEXT NOT NULL DEFAULT '0',
    prior_accumulated_depreciation TEXT NOT NULL DEFAULT '0',
    prior_accumulated_through_year INTEGER NOT NULL DEFAULT 0,
    depreciation_rate REAL,
        -- e.g. 3.00 for 3%, 3.33 for 3.33%; when set, annual = cost × rate / 100
    is_depreciable INTEGER NOT NULL DEFAULT 1,
    document_id TEXT REFERENCES documents(id),
    disposal_date TEXT,
    notes TEXT,
    is_void INTEGER DEFAULT 0,
    bank_transaction_id INTEGER REFERENCES bank_transactions(id),
    deduction_category TEXT,
        -- investment deduction category: NULL = unclassified (blocks the filing 275U), or 'standard', 'digital', 'energy', 'patent', 'none'
    deduction_attestation TEXT,
        -- reference of the REGIONAL attestation behind an enhanced deduction
        -- ('energy'). NULL = none held, so the asset falls back to the ordinary
        -- 275U column instead of the enhanced rate (art. 69 CIR92).
    recoverable_vat_override TEXT,
        -- NULL = derive the recoverable VAT from the linked documents (default);
        -- '0' = none is recoverable, depreciate the GROSS (non-deductible VAT is
        -- part of the acquisition value, art. 3:13 KB WVV).
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    vehicle_id TEXT REFERENCES vehicles(id),
        -- the registered vehicle this asset IS: its depreciation is capped at
        -- that vehicle's art. 66 CIR92 rate (BizTax 1205). NULL = not a car.
    full_first_year INTEGER NOT NULL DEFAULT 0
        -- 0 = first annuity pro rata temporis from the acquisition date (a company
        -- has no choice, art. 196 §2 CIR92); 1 = a whole annuity in the year of
        -- acquisition, which a sole proprietor may take.
);
CREATE INDEX IF NOT EXISTS idx_fixed_assets_acq ON fixed_assets(acquisition_date);
CREATE INDEX IF NOT EXISTS idx_fixed_assets_doc ON fixed_assets(document_id);
CREATE INDEX IF NOT EXISTS idx_fixed_assets_bank_tx ON fixed_assets(bank_transaction_id);
CREATE INDEX IF NOT EXISTS idx_allocations_bank ON allocations(bank_transaction_id);
CREATE INDEX IF NOT EXISTS idx_allocations_doc ON allocations(document_id);

CREATE TABLE IF NOT EXISTS entities (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    entity_type TEXT NOT NULL DEFAULT 'supplier' CHECK(entity_type IN ('customer', 'supplier', 'both', 'other')),
    notes TEXT,
    category TEXT,
    is_intermediary INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS entity_aliases (
    id INTEGER PRIMARY KEY,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    alias TEXT NOT NULL UNIQUE COLLATE NOCASE,
    source TEXT NOT NULL DEFAULT 'bank' CHECK(source IN ('bank', 'document', 'manual')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_entity_aliases_entity ON entity_aliases(entity_id);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_alias ON entity_aliases(alias);
CREATE INDEX IF NOT EXISTS idx_entities_category ON entities(category);

CREATE TABLE IF NOT EXISTS entity_vat_numbers (
    id INTEGER PRIMARY KEY,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    vat_number TEXT NOT NULL,
    country_code TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(vat_number)
);

CREATE INDEX IF NOT EXISTS idx_entity_vat_numbers_entity ON entity_vat_numbers(entity_id);
CREATE INDEX IF NOT EXISTS idx_entity_vat_numbers_vat ON entity_vat_numbers(vat_number);

CREATE TABLE IF NOT EXISTS entity_ibans (
    id INTEGER PRIMARY KEY,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    iban TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(iban)
);

CREATE INDEX IF NOT EXISTS idx_entity_ibans_entity ON entity_ibans(entity_id);
CREATE INDEX IF NOT EXISTS idx_entity_ibans_iban ON entity_ibans(iban);

CREATE TABLE IF NOT EXISTS document_files (
    id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    content_type TEXT,
    file_size INTEGER NOT NULL,
    document_id TEXT REFERENCES documents(id),
    skip_parse INTEGER DEFAULT 0,
    page_count INTEGER,
    notes TEXT,
    parse_error TEXT,
    -- SHA-256 of the stored object. Null until those bytes are hashed and
    -- checked against this row's MD5 and size.
    sha256 TEXT CHECK (
        sha256 IS NULL OR (
            length(sha256) = 64 AND sha256 GLOB '[0-9a-f]*' AND sha256 NOT GLOB '*[^0-9a-f]*'
        )
    ),
    -- The MD5 of each scan part this PDF was merged from, in order, as a JSON list
    -- (komptine doc ingest --merge); NULL for a file stored as it came.
    merged_from TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_document_files_doc ON document_files(document_id);

CREATE TABLE IF NOT EXISTS bank_transaction_notes (
    id INTEGER PRIMARY KEY,
    tx_id INTEGER NOT NULL REFERENCES bank_transactions(id),
    username TEXT NOT NULL,
    comment TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_bank_tx_notes_tx_id ON bank_transaction_notes(tx_id);

CREATE TABLE IF NOT EXISTS document_notes (
    id INTEGER PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(id),
    username TEXT NOT NULL,
    comment TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_document_notes_doc_id ON document_notes(document_id);

-- Archive of accountant purchase-journal bookings parsed by accountant_journal.py
-- matched_document_id NULL = invoice not in komptine yet.
CREATE TABLE IF NOT EXISTS accountant_journal_bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    year INTEGER NOT NULL,
    quarter INTEGER,
    period TEXT,
    booking_no TEXT,
    document_number TEXT,
    booking_date TEXT,
    is_credit_note INTEGER DEFAULT 0,
    supplier TEXT,
    total TEXT,
    deducted_vat TEXT,
    nondeductible_vat TEXT,
    has_reverse_charge INTEGER DEFAULT 0,
    matched_document_id TEXT REFERENCES documents(id),
    match_method TEXT,
    imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_ajb_source_period ON accountant_journal_bookings(source, period);
CREATE INDEX IF NOT EXISTS idx_ajb_matched ON accountant_journal_bookings(matched_document_id);
CREATE INDEX IF NOT EXISTS idx_ajb_booking_no ON accountant_journal_bookings(booking_no);

-- Register-linked VAT write-off overlay:
-- timebar state D booked as a definitive charge, split deductible/DNA.
CREATE TABLE IF NOT EXISTS vat_write_offs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    expiry_year INTEGER NOT NULL UNIQUE,
    amount TEXT NOT NULL,
    deductible_amount TEXT NOT NULL,
    dna_amount TEXT NOT NULL,
    document_count INTEGER NOT NULL,
    breakdown_json TEXT NOT NULL,
    entry_id INTEGER NOT NULL REFERENCES journal_entries(id),
    basis TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Two-tier write-off pool: an expired, bank-allocated
-- UNKNOWN document in a FILED quarter joins the lost-VAT pool only by this
-- recorded per-document decision (mandatory basis, audited); never-filed
-- quarters join automatically.
CREATE TABLE IF NOT EXISTS lost_deduction_confirmations (
    document_id TEXT PRIMARY KEY REFERENCES documents(id),
    expiry_year INTEGER NOT NULL,
    basis TEXT NOT NULL,
    confirmed_by TEXT NOT NULL,
    confirmed_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Per-document income-deductibility decision for the lost-VAT split: a pièce in a BNB-filed year can never be matched to its
-- payment, so its booked nature is underivable — the recorded rate replaces
-- the split's prudent full-DNA default. Mandatory basis, audited, final.
CREATE TABLE IF NOT EXISTS lost_vat_rate_overrides (
    document_id TEXT PRIMARY KEY REFERENCES documents(id),
    rate TEXT NOT NULL,
    basis TEXT NOT NULL,
    decided_by TEXT NOT NULL,
    decided_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Register-linked tax write-off overlay:
-- the definitive charge a lapsed AER calls for, owning the OD entry it created.
CREATE TABLE IF NOT EXISTS tax_write_offs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    year INTEGER NOT NULL UNIQUE,
    aer_reference TEXT NOT NULL,
    enrolled_amount TEXT NOT NULL,
    borne_amount TEXT,
    computed_total TEXT NOT NULL,
    amount TEXT NOT NULL,
    entry_id INTEGER NOT NULL REFERENCES journal_entries(id),
    booked_year INTEGER NOT NULL,
    basis TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS document_parse_attempts (
    id INTEGER PRIMARY KEY,
    file_hash TEXT NOT NULL,
    parsed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    source TEXT NOT NULL DEFAULT 'parse' CHECK(source IN ('parse', 'reparse')),
    document_type TEXT,
    supplier_or_customer TEXT,
    document_number TEXT,
    document_date TEXT,
    due_date TEXT,
    amount_excl_vat TEXT,
    vat_amount TEXT,
    amount_incl_vat TEXT,
    currency TEXT,
    description TEXT,
    supplier_country_code TEXT,
    supplier_vat TEXT,
    structured_comm TEXT,
    payment_reference TEXT,
    vat_lines_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_parse_attempts_file ON document_parse_attempts(file_hash, parsed_at);

-- Every API reading of a stored file (komptine doc ingest --read) that was billed, or may
-- have been, and gave no document: its calls, their usage when known, what it cost (a
-- call that failed after it was sent counts at its bound) and why it failed. Such a file
-- is not read again unless the run asks for it (--retry-failed). Written only by
-- komptine.ingest.read.
CREATE TABLE IF NOT EXISTS document_read_failures (
    id INTEGER PRIMARY KEY,
    file_id TEXT NOT NULL REFERENCES document_files(id) ON DELETE CASCADE,
    failed_at TEXT NOT NULL DEFAULT (datetime('now')),
    model TEXT NOT NULL,
    calls INTEGER NOT NULL CHECK (calls >= 1),
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL,
    cost_usd TEXT NOT NULL,
    cost_known INTEGER NOT NULL CHECK (cost_known IN (0, 1)),
    error TEXT NOT NULL,
    import_batch TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_document_read_failures_file ON document_read_failures(file_id);

CREATE TABLE IF NOT EXISTS api_tokens (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL,
    label TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_used_at TIMESTAMP,
    revoked_at TIMESTAMP
);

-- Server-side login sessions (stateful, revocable).
-- One row per login; the cookie carries an opaque random token stored here as
-- a SHA-256 hash (same posture as api_tokens.token_hash). Revocation = set
-- revoked_at; password changes revoke the user's other sessions.
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_seen_at TIMESTAMP,
    expires_at TIMESTAMP NOT NULL,
    revoked_at TIMESTAMP,
    ip TEXT,
    user_agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_username ON sessions(username);

CREATE TABLE IF NOT EXISTS login_links (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMP NOT NULL,
    used_at TIMESTAMP,
    used_ip TEXT,
    revoked_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY,
    account_code TEXT NOT NULL REFERENCES accounts(code),
    currency TEXT NOT NULL,
    open_date TEXT NOT NULL,
    quantity TEXT NOT NULL,
    remaining_quantity TEXT,
    cost_rate_eur TEXT NOT NULL,
    cost_eur TEXT NOT NULL,
    revaluation_rule TEXT NOT NULL CHECK(revaluation_rule IN ('frozen', 'impairment_only', 'mark_to_market')),
    paired_position_id INTEGER REFERENCES positions(id),
    description TEXT,
    notes TEXT,
    journal_entry_id INTEGER REFERENCES journal_entries(id),
    closed_date TEXT,
    realized_pnl_eur TEXT,
    is_void INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_positions_account ON positions(account_code);
CREATE INDEX IF NOT EXISTS idx_positions_open_date ON positions(open_date);
CREATE INDEX IF NOT EXISTS idx_positions_pair ON positions(paired_position_id);

CREATE TABLE IF NOT EXISTS position_closures (
    id INTEGER PRIMARY KEY,
    position_id INTEGER NOT NULL REFERENCES positions(id),
    journal_entry_id INTEGER REFERENCES journal_entries(id),
    closure_date TEXT NOT NULL,
    quantity_consumed TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_position_closures_position ON position_closures(position_id);
CREATE INDEX IF NOT EXISTS idx_position_closures_entry ON position_closures(journal_entry_id);

-- Year-close snapshots: frozen reference for published annual accounts.
-- Historized: each close inserts a new row; reopening marks the current row
-- superseded (never deletes), so reopen/reclose cycles keep a full audit trail.
-- The CURRENT snapshot for a year is the single row with superseded_at IS NULL;
-- "year is closed" is derived from the existence of that current row.
CREATE TABLE IF NOT EXISTS year_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    year INTEGER NOT NULL,
    closed_at TEXT NOT NULL,
    closed_by TEXT,
    balance_sheet_json TEXT NOT NULL,
    pnl_json TEXT NOT NULL,
    trial_balance_json TEXT NOT NULL,
    vat_snapshots_json TEXT NOT NULL,
    metadata_json TEXT,
    superseded_at TEXT,
    superseded_by TEXT
);
-- At most one current (non-superseded) snapshot per year.
CREATE UNIQUE INDEX IF NOT EXISTS idx_year_snapshots_current
    ON year_snapshots(year) WHERE superseded_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_year_snapshots_year ON year_snapshots(year);

CREATE TABLE IF NOT EXISTS integrity_waivers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    year INTEGER NOT NULL,
    section TEXT NOT NULL,
    account_or_grid TEXT NOT NULL,
    snapshot_value TEXT NOT NULL,
    computed_value TEXT NOT NULL,
    delta TEXT NOT NULL,
    waiver_type TEXT NOT NULL,
    reason TEXT NOT NULL,
    waived_by TEXT NOT NULL,
    waived_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(year, section, account_or_grid)
);

-- User-validated explanations for wage reconciliation discrepancies
-- (document-driven wage breakdown: gaps must be explained and validated,
-- never absorbed by a balancing entry).
CREATE TABLE IF NOT EXISTS wage_reconciliation_waivers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    year INTEGER NOT NULL,
    item_type TEXT NOT NULL,           -- 'document' | 'bank_tx' | 'residual'
    ref_id TEXT NOT NULL,              -- document id / bank tx id / 'residual'
    amount TEXT NOT NULL,
    explanation TEXT NOT NULL,
    validated_by TEXT NOT NULL,
    validated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(year, item_type, ref_id)
);

CREATE TABLE IF NOT EXISTS bnb_filing_data (
    year INTEGER NOT NULL,
    section_key TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (year, section_key)
);

CREATE TABLE IF NOT EXISTS biztax_filing_data (
    year INTEGER NOT NULL,
    section_key TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (year, section_key)
);

-- The tax advice of one fiscal year, as the agent keeping the books wrote it from
-- `komptine tax facts` (docs/playbook/08-tax-advice.md); the dashboard shows it on the
-- « Conseil fiscal » page. Written only by tax_advice.publish_advice, which keeps the
-- earlier text in the audit log; never raw SQL.
CREATE TABLE IF NOT EXISTS tax_advice (
    year INTEGER PRIMARY KEY,
    content TEXT NOT NULL,
    published_by TEXT NOT NULL,
    published_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Filing status, separate from the accounting close (year_snapshots). Two
-- independent, sequential stages: the BNB annual accounts are filed first
-- (bnb_filed_at set, creating the row), then the ISoc/BizTax return
-- (biztax_filed_at set). The year is "fully filed" only when both are set. See
-- design/biztax.md.
CREATE TABLE IF NOT EXISTS annual_filings (
    year INTEGER PRIMARY KEY,
    bnb_filed_at TEXT,
    bnb_filed_by TEXT,
    bnb_reference TEXT,
    biztax_filed_at TEXT,
    biztax_filed_by TEXT,
    biztax_reference TEXT,
    notes TEXT,
    biztax_rules TEXT  -- JSON list of the ISoc rules the return was filed with (year_close.BIZTAX_RULES); NULL: none
);

CREATE TABLE IF NOT EXISTS wage_redistributions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    year INTEGER NOT NULL UNIQUE,
    entry_id INTEGER NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Management-fee VAT carried by the wage redistribution. The OD entry books a
-- real 411 line; these grid lines feed the VAT return (grid 81/82/83 base +
-- grid 59 deductible), recognized in the redistribution entry's period.
CREATE TABLE IF NOT EXISTS wage_redistribution_vat (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    redistribution_id INTEGER NOT NULL
        REFERENCES wage_redistributions(id) ON DELETE CASCADE,
    vat_grid_code TEXT NOT NULL,
    base_amount TEXT NOT NULL,
    vat_amount TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_wage_redistribution_vat_redist
    ON wage_redistribution_vat(redistribution_id);

-- Year end: what is open at a closing date, and the answers no document can give.
--
-- open_item_settlements: the payment (or, without one, the stated reason) that settles an
-- invoice booked on 400 / 440 at a closing date. Its payment is booked on that account, never
-- on the result a second time. Writers: komptine.open_items (audited), never raw SQL.
CREATE TABLE IF NOT EXISTS open_item_settlements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES documents(id),
    bank_transaction_id INTEGER REFERENCES bank_transactions(id),
    amount TEXT NOT NULL,
    settled_on TEXT NOT NULL,
    reason TEXT,
    created_by TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_open_item_settlements_document
    ON open_item_settlements(document_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_open_item_settlements_payment
    ON open_item_settlements(bank_transaction_id, document_id)
    WHERE bank_transaction_id IS NOT NULL;

-- year_end_answers: the closing stock and the provisions of one year, as the human gave them,
-- each with its basis and the entry komptine booked from it. Writers: komptine.year_end
-- (audited), never raw SQL.
CREATE TABLE IF NOT EXISTS year_end_answers (
    year INTEGER NOT NULL,
    question TEXT NOT NULL CHECK (question IN ('stock', 'provisions')),
    answer TEXT NOT NULL,
    basis TEXT NOT NULL,
    entry_id INTEGER,
    recorded_by TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (year, question)
);

-- receivable_write_downs: the part of one customer invoice judged lost at one closing date
-- (0 = looked at, nothing lost), its reason and its tax treatment. The latest year's row of
-- an invoice stands until a later one replaces it. Writer: komptine.year_end.set_write_down
-- (audited), never raw SQL.
CREATE TABLE IF NOT EXISTS receivable_write_downs (
    document_id TEXT NOT NULL REFERENCES documents(id),
    year INTEGER NOT NULL,
    amount TEXT NOT NULL,
    reason TEXT NOT NULL,
    tax_treatment TEXT NOT NULL CHECK (tax_treatment IN ('exempt', 'taxed', 'none')),
    tax_basis TEXT,
    entry_id INTEGER,
    recorded_by TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (document_id, year)
);

CREATE TABLE IF NOT EXISTS accruals (
    id INTEGER PRIMARY KEY,
    bank_transaction_id INTEGER NOT NULL REFERENCES bank_transactions(id),
    direction TEXT NOT NULL CHECK(direction IN ('forward', 'backward')),
    percentage TEXT NOT NULL,
    amount TEXT NOT NULL,
    accrual_account TEXT NOT NULL REFERENCES accounts(code),
    pnl_account TEXT NOT NULL REFERENCES accounts(code),
    entry_id_source INTEGER NOT NULL REFERENCES journal_entries(id),
    entry_id_target INTEGER NOT NULL REFERENCES journal_entries(id),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS vehicles (
    id TEXT PRIMARY KEY,
    license_plate TEXT,
    description TEXT NOT NULL,
    fuel_type TEXT NOT NULL CHECK(fuel_type IN ('diesel', 'gasoline', 'electric', 'hybrid_diesel', 'hybrid_gasoline', 'plugin_hybrid_diesel', 'plugin_hybrid_gasoline')),
    co2_gkm INTEGER,
    acquisition_date TEXT NOT NULL,
    disposal_date TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,
    order_date TEXT  -- ordered, or lease signed, that day: decides the art. 66 regime (NULL: the acquisition date)
);

CREATE TABLE IF NOT EXISTS vehicle_expense_mapping (
    account_code TEXT NOT NULL REFERENCES accounts(code),
    vehicle_id TEXT NOT NULL REFERENCES vehicles(id),
    PRIMARY KEY (account_code, vehicle_id)
);
CREATE INDEX IF NOT EXISTS idx_vehicle_expense_mapping_vehicle ON vehicle_expense_mapping(vehicle_id);

CREATE TABLE IF NOT EXISTS intercompany_account_mappings (
    local_account_code TEXT NOT NULL REFERENCES accounts(code),
    remote_account_code TEXT NOT NULL,
    label TEXT,
    mapping_type TEXT NOT NULL DEFAULT 'cc',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (local_account_code, remote_account_code, mapping_type)
);

-- Sanctioned override for posting corrective entries into closed years.
-- When a row is present, the closed-year safety triggers below stand down for
-- the duration of a post_closed_year_correction() transaction (see year_close).
CREATE TABLE IF NOT EXISTS closed_year_correction_active (
    token TEXT
);

-- Audit log for tracking user modifications to data
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    username TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    changes TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_log_entity ON audit_log(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_audit_log_created ON audit_log(created_at);

-- AI-assisted random review of document<->entry bookings, launched from the
-- Sanity tab (superuser/user only). Independent second read:
-- Sonnet re-reads the source document and reconciles it against the booking.
-- Control surface only -- reads the ledger, writes only its own findings here;
-- never mutates bookings. See design/ai-review.md.
CREATE TABLE IF NOT EXISTS ai_document_check_runs (
    id INTEGER PRIMARY KEY,
    year INTEGER NOT NULL,
    requested_n INTEGER NOT NULL,
    universe_size INTEGER NOT NULL,
    sampled_n INTEGER NOT NULL,
    seed INTEGER NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',   -- running | completed | failed
    created_by TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    completed_at TEXT,
    error TEXT,
    ok_count INTEGER NOT NULL DEFAULT 0,
    suspect_count INTEGER NOT NULL DEFAULT 0,
    wrong_count INTEGER NOT NULL DEFAULT 0,
    unverifiable_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ai_document_check_results (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES ai_document_check_runs(id),
    link_type TEXT NOT NULL,                  -- alloc | edl
    link_id INTEGER NOT NULL,
    entry_id INTEGER,
    entry_date TEXT,
    document_id TEXT NOT NULL,
    bank_transaction_id INTEGER,
    supplier TEXT,
    booked_amount TEXT,
    verdict TEXT NOT NULL,                     -- ok | suspect | wrong | unverifiable
    confidence TEXT,                           -- high | medium | low
    error_types TEXT,                          -- JSON array of type codes
    checks_json TEXT,                          -- full per-field detail (JSON object)
    summary TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_ai_check_results_run
    ON ai_document_check_results(run_id);

CREATE INDEX IF NOT EXISTS idx_ai_check_runs_year
    ON ai_document_check_runs(year, created_at);

-- Legacy, undated input VAT override for a full account code. Kept for historical
-- calculations. New decisions go to account_vat_deductibility_periods.
CREATE TABLE IF NOT EXISTS account_vat_deductibility (
    account_code TEXT PRIMARY KEY,
    rate TEXT NOT NULL,
    note TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Dated input VAT decisions for a full purchase account. The legacy override
-- is the baseline before the first decision. Writer: accounts.set_vat_deductibility.
CREATE TABLE IF NOT EXISTS account_vat_deductibility_periods (
    account_code TEXT NOT NULL REFERENCES accounts(code),
    effective_from TEXT NOT NULL,
    rate TEXT NOT NULL,
    basis TEXT NOT NULL,
    username TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (account_code, effective_from)
);

-- Per-account INCOME-deductibility override — the art. 49/53 CIR92 sibling of
-- account_vat_deductibility. A row sets an explicit
-- rate for a FULL account code that WINS over the flat
-- DNA_INCOME_DEDUCTIBILITY prefix cap (see resolve_income_deductibility in
-- vat.py); the per-vehicle CO2 mapping stays more specific and wins over both.
-- Used where a chart hangs a different nature under a capped prefix (e.g. a
-- six-digit fees account under "6131" réception, a bank-charges account under
-- "658" amendes). With zero rows the resolver is byte-identical to the pure prefix
-- behaviour.
CREATE TABLE IF NOT EXISTS account_income_deductibility (
    account_code TEXT PRIMARY KEY,
    rate TEXT NOT NULL,
    note TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Art. 75, 3° CIR92 cession-of-use verdict per fixed asset.
-- The deduction is refused for assets whose right of use is ceded to another
-- taxpayer; a partly-let building keeps it on its own share, hence a KEPT
-- FRACTION rather than a flag. ``basis`` is mandatory. A missing row means
-- "never assessed" and retains in full; 'a_verifier' computes as claimed but
-- marks the asset as unfinished work (Cadre VI page, and the 275U refuses).
CREATE TABLE IF NOT EXISTS fixed_asset_deduction_verdicts (
    asset_id INTEGER PRIMARY KEY REFERENCES fixed_assets(id),
    verdict TEXT NOT NULL CHECK (verdict IN ('ok', 'partiel', 'exclu', 'a_verifier')),
    kept_fraction TEXT NOT NULL,
    occupant TEXT,
    occupant_type TEXT,
    basis TEXT NOT NULL,
    username TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- The price one disposed asset fetched, excluding VAT. A
-- disposal entry books the result of everything it sells on one line, so the
-- ledger cannot give one car's own loss or gain — which art. 66 §1 CIR92
-- limits in the ratio of accepted to booked depreciation. ``basis`` is
-- mandatory; written only through ``fixed_assets.set_disposal_proceeds``.
-- Zero rows = no disposal result limited = the behaviour before.
CREATE TABLE IF NOT EXISTS fixed_asset_disposal_proceeds (
    asset_id INTEGER PRIMARY KEY REFERENCES fixed_assets(id),
    proceeds TEXT NOT NULL,
    basis TEXT NOT NULL,
    username TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 281.50 fee-fiches (Belcotax) beneficiary-identity enrichment: the
-- human-confirmed layer (person/company flag, name split, address, ONSS/NIS
-- numeric country code, one clean fiscal ID, dispense/code overrides). One
-- row per entity, persists year-over-year. See komptine/fiches.py.
CREATE TABLE IF NOT EXISTS fiche_beneficiaries (
    entity_id INTEGER PRIMARY KEY REFERENCES entities(id),
    is_individual INTEGER NOT NULL DEFAULT 0 CHECK (is_individual IN (0, 1)),
    first_name TEXT,                -- individuals only (f2114_voornamen)
    last_name TEXT,                 -- surname, or the company name (f2013_naam)
    address TEXT,                   -- street + number (f2015_adres)
    city TEXT,                      -- f2017_gemeente
    postcode TEXT,                  -- foreign postcode (f2112, '0000' if none)
    nis_country_code INTEGER,       -- Belcotax/ONSS numeric landcode (f2018)
    fiscal_id TEXT,                 -- one clean confirmed ID (f50_2109)
    fiscal_id_country TEXT,         -- ISO alpha-2 of the fiscal_id issuer
    dispense_override INTEGER CHECK (dispense_override IN (0, 1)),
                                    -- NULL = auto (EEA+invoice), 1 = dispensed, 0 = fiche due
    fiche_code_override TEXT CHECK (fiche_code_override IN ('2.060', '2.061')),
                                    -- NULL = filing convention decides
    notes TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Per-year filing data for the fiches export (filer envelope overrides,
-- code_convention, filed marker). Same shape as biztax_filing_data.
CREATE TABLE IF NOT EXISTS fiches_filing_data (
    year INTEGER NOT NULL,
    section_key TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (year, section_key)
);

-- Form 275F — declaration of payments > €100,000 to tax-haven jurisdictions
-- (art. 307 §1/2 + 198 §1 10° CIR92). See komptine/form275f.py.
-- The confirmed beneficiary-jurisdiction layer (entities have no clean field);
-- code paths tolerate this table being absent (empty scope).
CREATE TABLE IF NOT EXISTS form_275f_beneficiaries (
    entity_id INTEGER PRIMARY KEY REFERENCES entities(id),
    jurisdiction_code TEXT,          -- confirmed ISO 3166-1 alpha-2 code
    beneficiary_name TEXT,           -- confirmed declaration name (else entity name)
    address TEXT,                    -- beneficiary / establishment / bank address
    nature TEXT,                     -- nature of the payments (services, loan, ...)
    notes TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Per-year 275F filing data (manual declaration fields + filed marker). Same
-- shape as fiches_filing_data / biztax_filing_data.
CREATE TABLE IF NOT EXISTS form_275f_data (
    year INTEGER NOT NULL,
    section_key TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (year, section_key)
);

-- Year-closed safety-net triggers: prevent journal mutations in closed years,
-- unless a closed_year_correction_active marker row is held (sanctioned bypass).
-- An entry belongs to the exercise its date falls in, named after the year it closes in:
-- komptine.exercise.Closing.year_of, in SQL (financial_year_end, 31 December without it).
CREATE TRIGGER IF NOT EXISTS trg_journal_entries_closed_year_insert
BEFORE INSERT ON journal_entries
WHEN EXISTS (
    SELECT 1 FROM year_snapshots
    WHERE year = CAST(SUBSTR(NEW.entry_date, 1, 4) AS INTEGER) + (SUBSTR(NEW.entry_date, 6, 2) > COALESCE(
        (SELECT SUBSTR(value, 1, 2) FROM company_info WHERE key = 'financial_year_end'), '12'
    ))
      AND superseded_at IS NULL
) AND NOT EXISTS (SELECT 1 FROM closed_year_correction_active)
BEGIN
    SELECT RAISE(ABORT, 'Cannot modify a closed fiscal year');
END;

CREATE TRIGGER IF NOT EXISTS trg_journal_entries_closed_year_delete
BEFORE DELETE ON journal_entries
WHEN EXISTS (
    SELECT 1 FROM year_snapshots
    WHERE year = CAST(SUBSTR(OLD.entry_date, 1, 4) AS INTEGER) + (SUBSTR(OLD.entry_date, 6, 2) > COALESCE(
        (SELECT SUBSTR(value, 1, 2) FROM company_info WHERE key = 'financial_year_end'), '12'
    ))
      AND superseded_at IS NULL
) AND NOT EXISTS (SELECT 1 FROM closed_year_correction_active)
BEGIN
    SELECT RAISE(ABORT, 'Cannot modify a closed fiscal year');
END;

CREATE TRIGGER IF NOT EXISTS trg_journal_entry_lines_closed_year_insert
BEFORE INSERT ON journal_entry_lines
WHEN EXISTS (
    SELECT 1 FROM year_snapshots ys
    JOIN journal_entries je ON je.id = NEW.entry_id
    WHERE ys.year = CAST(SUBSTR(je.entry_date, 1, 4) AS INTEGER) + (SUBSTR(je.entry_date, 6, 2) > COALESCE(
        (SELECT SUBSTR(value, 1, 2) FROM company_info WHERE key = 'financial_year_end'), '12'
    ))
      AND ys.superseded_at IS NULL
) AND NOT EXISTS (SELECT 1 FROM closed_year_correction_active)
BEGIN
    SELECT RAISE(ABORT, 'Cannot modify a closed fiscal year');
END;

CREATE TRIGGER IF NOT EXISTS trg_journal_entry_lines_closed_year_delete
BEFORE DELETE ON journal_entry_lines
WHEN EXISTS (
    SELECT 1 FROM year_snapshots ys
    JOIN journal_entries je ON je.id = OLD.entry_id
    WHERE ys.year = CAST(SUBSTR(je.entry_date, 1, 4) AS INTEGER) + (SUBSTR(je.entry_date, 6, 2) > COALESCE(
        (SELECT SUBSTR(value, 1, 2) FROM company_info WHERE key = 'financial_year_end'), '12'
    ))
      AND ys.superseded_at IS NULL
) AND NOT EXISTS (SELECT 1 FROM closed_year_correction_active)
BEGIN
    SELECT RAISE(ABORT, 'Cannot modify a closed fiscal year');
END;

-- UPDATE too: an entry judged by its old and new
-- date, on the columns that make the books; a line by its entry, old and new.
CREATE TRIGGER IF NOT EXISTS trg_journal_entries_closed_year_update
BEFORE UPDATE OF entry_date, journal_code, description, bank_transaction_id ON journal_entries
WHEN EXISTS (
    SELECT 1 FROM year_snapshots
    WHERE year IN (
        CAST(SUBSTR(OLD.entry_date, 1, 4) AS INTEGER) + (SUBSTR(OLD.entry_date, 6, 2) > COALESCE(
        (SELECT SUBSTR(value, 1, 2) FROM company_info WHERE key = 'financial_year_end'), '12'
    )),
        CAST(SUBSTR(NEW.entry_date, 1, 4) AS INTEGER) + (SUBSTR(NEW.entry_date, 6, 2) > COALESCE(
        (SELECT SUBSTR(value, 1, 2) FROM company_info WHERE key = 'financial_year_end'), '12'
    ))
    )
      AND superseded_at IS NULL
) AND NOT EXISTS (SELECT 1 FROM closed_year_correction_active)
BEGIN
    SELECT RAISE(ABORT, 'Cannot modify a closed fiscal year');
END;

CREATE TRIGGER IF NOT EXISTS trg_journal_entry_lines_closed_year_update
BEFORE UPDATE ON journal_entry_lines
WHEN EXISTS (
    SELECT 1 FROM year_snapshots ys
    JOIN journal_entries je ON je.id IN (OLD.entry_id, NEW.entry_id)
    WHERE ys.year = CAST(SUBSTR(je.entry_date, 1, 4) AS INTEGER) + (SUBSTR(je.entry_date, 6, 2) > COALESCE(
        (SELECT SUBSTR(value, 1, 2) FROM company_info WHERE key = 'financial_year_end'), '12'
    ))
      AND ys.superseded_at IS NULL
) AND NOT EXISTS (SELECT 1 FROM closed_year_correction_active)
BEGIN
    SELECT RAISE(ABORT, 'Cannot modify a closed fiscal year');
END;
