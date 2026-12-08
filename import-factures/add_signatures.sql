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
