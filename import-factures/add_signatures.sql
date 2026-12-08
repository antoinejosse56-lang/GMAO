-- Signature electronique "simple" des documents par les locataires et garants
-- (08/12/2026). Une ligne par signataire. Seul l'administrateur la lit depuis
-- l'application ; la page publique passe uniquement par la fonction "signature",
-- qui ne stocke que des empreintes du lien, du code et de la session.
create table if not exists public.signature_demandes (
  id               uuid primary key default gen_random_uuid(),
  lot              uuid not null,
  tenant_id        uuid references public.tenants(id) on delete set null,
  logement         text,
  role             text not null check (role in ('locataire','colocataire','garant')),
  nom              text not null,
  email            text not null,
  documents        jsonb not null,
  token_hash       text not null unique,
  expire_le        timestamptz not null,
  code_hash        text,
  code_expire      timestamptz,
  code_essais      int not null default 0,
  codes_envoyes    int not null default 0,
  code_envoye_le   timestamptz,
  session_hash     text,
  session_expire   timestamptz,
  envoye_le        timestamptz,
  ouvert_le        timestamptz,
  consultes        jsonb not null default '{}'::jsonb,
  signe_le         timestamptz,
  ip               text,
  appareil         text,
  attestation_url  text,
  annule_le        timestamptz,
  cree_le          timestamptz not null default now(),
  -- {name, email} fournis par l'application au moment de l'envoi
  expediteur       jsonb not null default '{}'::jsonb
);
alter table public.signature_demandes enable row level security;
revoke all on public.signature_demandes from anon;
drop policy if exists gmao_admin on public.signature_demandes;
create policy gmao_admin on public.signature_demandes for all to authenticated
  using ((select gmao.admin())) with check ((select gmao.admin()));

-- Paraphes sur chaque page, mention manuscrite et signature a distance des
-- actes : bail, etat des lieux, complement, cautionnement (08/12/2026).
--   nature 'attestation' = premiere version ; 'lecture' = documents a lire ;
--   'acte' = un document signe par plusieurs personnes (meme "lot").
alter table public.signature_demandes
  add column if not exists nature           text not null default 'attestation',
  add column if not exists type_acte        text,
  add column if not exists reference_id     text,
  add column if not exists cases            jsonb,
  add column if not exists mention          text,
  add column if not exists mention_attendue text not null default 'Lu et approuvé',
  add column if not exists paraphe_chemin   text,
  add column if not exists signature_chemin text,
  add column if not exists exemplaires      jsonb not null default '{}'::jsonb,
  add column if not exists finalise_le      timestamptz;
alter table public.signature_demandes drop constraint if exists signature_demandes_nature_check;
alter table public.signature_demandes add constraint signature_demandes_nature_check
  check (nature in ('attestation','lecture','acte'));
alter table public.signature_demandes drop constraint if exists signature_demandes_role_check;
alter table public.signature_demandes add constraint signature_demandes_role_check
  check (role in ('locataire','colocataire','garant','bailleur'));

-- Mention de caution ecrite a la main (relue par le bailleur) et defauts signales
-- par le locataire pour completer l'etat des lieux d'entree (08/12/2026).
--   nature 'constats' = demande de defauts, sans document ni signature.
alter table public.signature_demandes
  add column if not exists mention_chemin     text,
  add column if not exists mention_validee_le timestamptz,
  add column if not exists constats           jsonb,
  add column if not exists depose_le          timestamptz,
  add column if not exists traite_le          timestamptz;
alter table public.signature_demandes drop constraint if exists signature_demandes_nature_check;
alter table public.signature_demandes add constraint signature_demandes_nature_check
  check (nature in ('attestation','lecture','acte','constats'));
