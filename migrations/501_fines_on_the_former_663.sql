-- Account 663 was the earlier chart's « Pénalités et amendes exceptionnelles », and every
-- 663x was non-deductible by its prefix. The legal chart reads 663 as losses on disposal
-- of fixed assets, which are deductible, so the prefix rule moved to 6640. A book that
-- still labels 663 as the earlier chart did, and posted on it, booked fines there: each
-- posted account keeps its 0 % through an override, which the deductibility page shows.
-- Move the fines to 6640, then remove the override.
INSERT OR IGNORE INTO account_income_deductibility (account_code, rate, note)
SELECT DISTINCT jel.account_code, '0',
       'Fines booked on 663 under the earlier chart (art. 53, 6° CIR92). The legal chart '
       || 'reads 663 as losses on disposal of fixed assets: move the fines to 6640, then '
       || 'remove this override.'
FROM journal_entry_lines jel
WHERE jel.account_code LIKE '663%'
  AND EXISTS (
      SELECT 1 FROM accounts
      WHERE code = '663' AND label = 'Pénalités et amendes exceptionnelles'
  );
