-- Who wrote an entry–document link: 'book_unpaid' for the closing entry of an invoice booked
-- unpaid at a closing date (open_items.book_unpaid), NULL for every other writer. The link is
-- deleted with its entry, so an entry id SQLite gives again after a deletion starts without it:
-- the identity never follows a reused id. Read by company._check_closing_change and
-- open_items.closing_link_hold.
ALTER TABLE entry_document_links ADD COLUMN origin TEXT;

-- The closing links written before this column. book_unpaid's audit row names the entry and
-- the invoice, in the transaction that wrote the link; the link is still that one unless
-- something removed it since.
--
-- 1. What the audit holds is placed by its own order (its ids), never by its one-second clock:
--    after the row, the entry deleted by hand, the link unlinked or written by hand (UNIQUE on
--    the entry and the invoice: a link written again means the first one went), the invoice
--    voided. A deletion the audit places before the latest booking never undoes it.
-- 2. A deletion the audit does not hold leaves only its entry_deletions row. Each audited
--    deletion answers for one row (the same name and reason, in order), never for two. Later
--    by the clock, the deletion came after. In the same second, the count tells: each closing
--    entry on an id is deleted before the next takes it, so the entry holding the id now is a
--    closing one while the closing entries deleted from it are fewer than those booked on it.
--    A deleted closing entry is read from the booking itself: no bank transaction, the
--    booking's closing date, and the description book_unpaid gives it.
-- A link written by hand again, on the same entry or on an entry id given again, stays NULL,
-- as a new database records it.
UPDATE entry_document_links SET origin = 'book_unpaid'
WHERE origin IS NULL AND EXISTS (
    SELECT 1 FROM audit_log a
    WHERE a.action = 'book_unpaid' AND a.entity_type = 'document'
      AND a.entity_id = entry_document_links.document_id
      AND json_extract(a.changes, '$.entry_id.new') = entry_document_links.entry_id
      AND entry_document_links.created_at <= a.created_at
      -- 1.
      AND NOT EXISTS (
          SELECT 1 FROM audit_log b
          WHERE b.id > a.id AND (
              (b.entity_type = 'journal_entry' AND b.action = 'delete'
               AND b.entity_id = entry_document_links.entry_id)
              OR (b.entity_type = 'entry_document_link' AND b.action IN ('create', 'delete')
                  AND b.entity_id = entry_document_links.entry_id
                  AND coalesce(json_extract(b.changes, '$.document_id.new'),
                               json_extract(b.changes, '$.document_id.old'))
                      = entry_document_links.document_id)
              OR (b.entity_type = 'document' AND b.action = 'void'
                  AND b.entity_id = entry_document_links.document_id)
          )
      )
      -- 2.
      AND NOT EXISTS (
          SELECT 1 FROM entry_deletions x
          WHERE x.original_entry_id = entry_document_links.entry_id
            -- not one an audited deletion answers for
            AND (SELECT COUNT(*) FROM entry_deletions z
                 WHERE z.original_entry_id = x.original_entry_id
                   AND z.deleted_by IS x.deleted_by AND z.reason = x.reason AND z.id <= x.id)
                > (SELECT COUNT(*) FROM audit_log h
                   WHERE h.entity_type = 'journal_entry' AND h.action = 'delete'
                     AND h.entity_id = x.original_entry_id
                     AND h.username IS x.deleted_by
                     AND json_extract(h.changes, '$.reason.new') = x.reason)
            AND (x.deleted_at > a.created_at
                 OR (x.deleted_at = a.created_at
                     AND x.bank_transaction_id IS NULL
                     AND EXISTS (
                         SELECT 1 FROM audit_log c
                         WHERE c.action = 'book_unpaid' AND c.entity_type = 'document'
                           AND json_extract(c.changes, '$.entry_id.new') = x.original_entry_id
                           AND x.entry_date = json_extract(c.changes, '$.closing.new')
                           AND x.description
                               LIKE 'Unpaid on ' || json_extract(c.changes, '$.closing.new') || ':%'
                     )
                     AND (SELECT COUNT(*) FROM entry_deletions y
                          WHERE y.original_entry_id = x.original_entry_id
                            AND y.bank_transaction_id IS NULL
                            AND EXISTS (
                                SELECT 1 FROM audit_log c
                                WHERE c.action = 'book_unpaid' AND c.entity_type = 'document'
                                  AND json_extract(c.changes, '$.entry_id.new')
                                      = y.original_entry_id
                                  AND y.entry_date = json_extract(c.changes, '$.closing.new')
                                  AND y.description LIKE 'Unpaid on '
                                      || json_extract(c.changes, '$.closing.new') || ':%'
                            ))
                         >= (SELECT COUNT(*) FROM audit_log c
                             WHERE c.action = 'book_unpaid' AND c.entity_type = 'document'
                               AND json_extract(c.changes, '$.entry_id.new')
                                   = x.original_entry_id)))
      )
);
