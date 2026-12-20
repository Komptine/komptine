-- The rows a new database starts with, on top of src/komptine/schema.sql: six accounts the
-- code books to, and the company's two settings with a default. A later change of the
-- schema is a new file here, numbered from 501, and the same change in schema.sql.
INSERT OR IGNORE INTO accounts (code, label, account_type, parent_code, doc_required) VALUES
    ('4112', 'TVA déductible 21%', 'asset', '411', 0),
    ('6122', 'Petit outillage et entretien', 'expense', '612', 1),
    ('6232', 'Éco-chèques et chèques sport/culture (DNA)', 'expense', '623', 1),
    ('6403', 'TVA irrécupérable (forclusion art. 4 AR n°3)', 'expense', '640', 0),
    ('6404', 'TVA irrécupérable non admise (DNA)', 'expense', '640', 0),
    ('7562', 'Reprises de réductions de valeur sur actifs circulants', 'income', '756', 0);

INSERT OR IGNORE INTO company_info (key, value) VALUES
    ('is_sme', 'false'),
    ('legal_form', 'kap');
