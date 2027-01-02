-- Who wrote an entry–document link: 'book_unpaid' for the closing entry of an invoice booked
-- unpaid at a closing date (open_items.book_unpaid), NULL for every other writer. The link is
-- deleted with its entry, so an entry id SQLite gives again after a deletion starts without it:
-- the identity never follows a reused id. Read by company._check_closing_change and
-- open_items.closing_link_hold.
ALTER TABLE entry_document_links ADD COLUMN origin TEXT;

-- The closing links written before this column: book_unpaid's audit row names the entry and
-- the invoice, in the transaction that wrote the link. The link is still that one unless
-- something removed it since, and the audit's own order (its ids, never its one-second
-- clock) says what came after: the entry deleted by hand, the link unlinked, the invoice
-- voided. A deletion the audit does not hold leaves its entry_deletions row: later by the
-- clock, or in the same second and of that closing entry (its date and its description).
-- A link written by hand again, on the same entry or on an entry id given again, stays NULL,
-- as a new database records it.
UPDATE entry_document_links SET origin = 'book_unpaid'
WHERE origin IS NULL AND EXISTS (
    SELECT 1 FROM audit_log a
    WHERE a.action = 'book_unpaid' AND a.entity_type = 'document'
      AND a.entity_id = entry_document_links.document_id
      AND json_extract(a.changes, '$.entry_id.new') = entry_document_links.entry_id
      AND entry_document_links.created_at <= a.created_at
      AND NOT EXISTS (
          SELECT 1 FROM audit_log b
          WHERE b.id > a.id AND (
              (b.entity_type = 'journal_entry' AND b.action = 'delete'
               AND b.entity_id = entry_document_links.entry_id)
              OR (b.entity_type = 'entry_document_link' AND b.action = 'delete'
                  AND b.entity_id = entry_document_links.entry_id
                  AND json_extract(b.changes, '$.document_id.old')
                      = entry_document_links.document_id)
              OR (b.entity_type = 'document' AND b.action = 'void'
                  AND b.entity_id = entry_document_links.document_id)
          )
      )
      AND NOT EXISTS (
          SELECT 1 FROM entry_deletions x
          WHERE x.original_entry_id = entry_document_links.entry_id
            AND (x.deleted_at > a.created_at
                 OR (x.deleted_at = a.created_at
                     AND x.entry_date = json_extract(a.changes, '$.closing.new')
                     AND x.description LIKE 'Unpaid on %'))
      )
);
