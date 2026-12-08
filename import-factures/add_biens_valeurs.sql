-- Valeur estimee de chaque bien (appliquee le 08/12/2026).
-- Table a part de logement_fiches : seul l'administrateur y a acces.
create table if not exists public.biens_valeurs (
  bien       text primary key,
  valeur     numeric not null,
  estime_le  date,
  remarque   text,
  updated_at timestamptz not null default now()
);
alter table public.biens_valeurs enable row level security;
revoke all on public.biens_valeurs from anon;
drop policy if exists gmao_admin on public.biens_valeurs;
create policy gmao_admin on public.biens_valeurs for all to authenticated
  using ((select gmao.admin())) with check ((select gmao.admin()));
