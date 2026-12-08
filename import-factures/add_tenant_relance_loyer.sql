-- Relance automatique du loyer (relance_loyers.py), appliquee le 08/12/2026.
-- relance_loyer : case de la fiche locataire (false = jamais de rappel automatique).
-- loyer_relance : memoire des envois du mois {"mois":"2026-12","liste":...,"rappel":...,"montant":...}.
alter table public.tenants add column if not exists relance_loyer boolean not null default true;
alter table public.tenants add column if not exists loyer_relance jsonb;
