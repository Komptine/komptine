-- A financial year may close on another day than 31 December (company_info.financial_year_end,
-- MM-DD). The closed-year triggers read an entry's year from its date: they now give the
-- exercise it falls in, named after the year it closes in. Without the setting nothing changes.
DROP TRIGGER IF EXISTS trg_journal_entries_closed_year_insert;
DROP TRIGGER IF EXISTS trg_journal_entries_closed_year_delete;
DROP TRIGGER IF EXISTS trg_journal_entry_lines_closed_year_insert;
DROP TRIGGER IF EXISTS trg_journal_entry_lines_closed_year_delete;
DROP TRIGGER IF EXISTS trg_journal_entries_closed_year_update;
DROP TRIGGER IF EXISTS trg_journal_entry_lines_closed_year_update;

CREATE TRIGGER trg_journal_entries_closed_year_insert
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

CREATE TRIGGER trg_journal_entries_closed_year_delete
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

CREATE TRIGGER trg_journal_entry_lines_closed_year_insert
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

CREATE TRIGGER trg_journal_entry_lines_closed_year_delete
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
CREATE TRIGGER trg_journal_entries_closed_year_update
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

CREATE TRIGGER trg_journal_entry_lines_closed_year_update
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
