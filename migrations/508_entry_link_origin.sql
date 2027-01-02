-- Who wrote an entry–document link: 'book_unpaid' for the closing entry of an invoice booked
-- unpaid at a closing date (open_items.book_unpaid), NULL for every other writer. The link is
-- deleted with its entry, so an entry id SQLite gives again after a deletion starts without it:
-- the identity never follows a reused id. Read by company._check_closing_change and
-- open_items.closing_link_hold.
ALTER TABLE entry_document_links ADD COLUMN origin TEXT;

-- The closing links written before this column: book_unpaid's audit row names the entry and
-- the invoice, in the transaction that wrote the link. A link written later on an entry id
-- reused since is newer than that row, and stays NULL.
UPDATE entry_document_links SET origin = 'book_unpaid'
WHERE origin IS NULL AND EXISTS (
    SELECT 1 FROM audit_log a
    WHERE a.action = 'book_unpaid' AND a.entity_type = 'document'
      AND a.entity_id = entry_document_links.document_id
      AND json_extract(a.changes, '$.entry_id.new') = entry_document_links.entry_id
      AND entry_document_links.created_at <= a.created_at
);
