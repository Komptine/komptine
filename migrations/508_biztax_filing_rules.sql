-- The ISoc computation rules a return was filed with (a JSON list, year_close.BIZTAX_RULES),
-- recorded when it is marked filed. A return recorded before this column (NULL) was filed
-- without every rule listed there, whatever its date, and keeps that form until it is
-- withdrawn and filed again.
ALTER TABLE annual_filings ADD COLUMN biztax_rules TEXT;
