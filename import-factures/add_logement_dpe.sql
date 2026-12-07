-- DPE sur la fiche du logement (applique le 07/12/2026).
alter table public.logement_fiches
  add column if not exists dpe_classe text,
  add column if not exists ges_classe text,
  add column if not exists dpe_conso numeric,
  add column if not exists ges_emission numeric,
  add column if not exists dpe_date date,
  add column if not exists dpe_remarque text;
