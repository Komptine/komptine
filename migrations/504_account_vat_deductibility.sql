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
