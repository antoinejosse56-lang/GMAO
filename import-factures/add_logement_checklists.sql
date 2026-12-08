-- Check-lists de depart et d'arrivee par logement, avec photos (08/12/2026).
-- Reservees a l'administrateur. Les photos sont dans le coffre prive
-- documents-locataires/biens/<logement>/checklists/<id>/ (rangees par la
-- sauvegarde NAS cote SAVADUR ou Perso d'apres le nom du logement).
-- "points" garde le libelle de chaque case : une ancienne check-list reste
-- lisible meme si la liste change ensuite.
create table if not exists public.logement_checklists (
  id           uuid primary key default gen_random_uuid(),
  logement     text not null,
  type         text not null check (type in ('depart','arrivee')),
  tenant_id    uuid references public.tenants(id) on delete set null,
  locataire    text,
  infos        jsonb not null default '{}'::jsonb,
  points       jsonb not null default '[]'::jsonb,
  photos       jsonb not null default '[]'::jsonb,
  notes        text,
  terminee_le  date,
  version      int not null default 1,   -- deux appareils ne s'ecrasent pas
  cree_le      timestamptz not null default now(),
  modifie_le   timestamptz not null default now()
);
alter table public.logement_checklists enable row level security;
revoke all on public.logement_checklists from anon;
drop policy if exists gmao_admin on public.logement_checklists;
create policy gmao_admin on public.logement_checklists for all to authenticated
  using ((select gmao.admin())) with check ((select gmao.admin()));
