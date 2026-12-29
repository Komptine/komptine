-- The first annuity of an asset: pro rata temporis from the acquisition date (0, the rule a
-- company must follow, art. 196 §2 CIR92), or a whole annuity in the year of acquisition (1),
-- which a sole proprietor may take. Writers: fixed_assets.add_asset / write_asset_fields.
ALTER TABLE fixed_assets ADD COLUMN full_first_year INTEGER NOT NULL DEFAULT 0;
