-- Frais de garde / periscolaire par enfant (factures Ville de Lorient) :
-- une ligne par facture, avec le detail des lignes (repas scolaires, centre de loisirs, accueil matin/soir...).
-- Lecture reservee aux comptes qui ont l'onglet Famille.
create table if not exists public.frais_enfants (
  id uuid primary key default gen_random_uuid(),
  famille_id uuid not null,
  facture_numero text not null,
  date_facture date,
  periode_debut date,
  periode_fin date,
  nature text,                       -- 'periscolaire' ou 'creche'
  total_ttc numeric(10,2) not null,
  lignes jsonb not null default '[]'::jsonb,  -- [{libelle, categorie, nombre, tarif, montant}]
  source_url text,
  created_at timestamptz default now(),
  unique (famille_id, facture_numero)
);
alter table public.frais_enfants enable row level security;
drop policy if exists gmao_admin on public.frais_enfants;
create policy gmao_admin on public.frais_enfants for all to authenticated using ((select gmao.admin()));
drop policy if exists gmao_ecran on public.frais_enfants;
create policy gmao_ecran on public.frais_enfants for all to authenticated using ((select gmao.onglet(variadic array['famille'::text])));
