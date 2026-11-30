-- Echeance de l'assurance des locataires : date saisie dans la fiche locataire, utilisee par
-- relance_assurances.py (mail au locataire avant l'echeance, puis relance).
-- A executer une fois dans l'editeur SQL de Supabase. Ajoute deux colonnes vides, ne modifie aucune donnee.

alter table public.tenants add column if not exists assurance_fin date;
alter table public.tenants add column if not exists assurance_relance jsonb;

comment on column public.tenants.assurance_fin is 'Date d''echeance de l''attestation d''assurance du locataire';
comment on column public.tenants.assurance_relance is 'Mails automatiques deja envoyes pour cette echeance';

notify pgrst, 'reload schema';

select 'Colonnes assurance : ' || count(*) || ' sur 2' as resultat
from information_schema.columns
where table_schema = 'public' and table_name = 'tenants' and column_name in ('assurance_fin', 'assurance_relance');

-- Retour en arriere (efface les dates saisies) :
--   alter table public.tenants drop column if exists assurance_relance;
--   alter table public.tenants drop column if exists assurance_fin;
