-- 10/12/2026 : sous-chantiers (ex. "Installation poele a bois" dans "Renovation totale BOUVET").
alter table chantiers add column if not exists parent_id uuid references chantiers(id) on delete set null;
