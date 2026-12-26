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
