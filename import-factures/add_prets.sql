-- Echeanciers des prets (ecran « Couts & Revenus »). Applique le 13/12/2026.
-- echeances : [[date, total preleve, interets, assurance, capital restant du], ...]
create table if not exists public.prets (
  id uuid primary key default gen_random_uuid(),
  libelle text not null,
  preteur text,
  bien text not null,
  compte text not null check (compte in ('savadur', 'perso')),
  montant numeric,
  taux numeric,
  source text,
  echeances jsonb not null default '[]'::jsonb,
  created_at timestamptz not null default now()
);

alter table public.prets enable row level security;
revoke all on public.prets from anon;

-- administrateur : tout ; profil SAVADUR : lecture des prets SAVADUR seulement
create policy gmao_admin on public.prets for all to authenticated
  using ((select gmao.admin())) with check ((select gmao.admin()));
create policy gmao_savadur_lecture on public.prets for select to authenticated
  using (compte = 'savadur' and (select gmao.savadur()));
