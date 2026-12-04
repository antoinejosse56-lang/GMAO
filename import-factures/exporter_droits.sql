-- Releve des regles d'acces actuelles (tableaux et fichiers). LECTURE SEULE : ne modifie rien.
-- Supabase > SQL Editor > coller > Run > Export > Download CSV.
-- Sert a preparer la fermeture de la base et son retour arriere.

select 'tableau' as genre, n.nspname as schema, c.relname as nom,
       jsonb_build_object('rls', c.relrowsecurity)::text as detail
  from pg_class c join pg_namespace n on n.oid = c.relnamespace
 where n.nspname = 'public' and c.relkind = 'r'
union all
select 'regle', schemaname, tablename, to_jsonb(p)::text
  from pg_policies p
 where schemaname in ('public', 'storage')
union all
select 'espace', 'storage', id, jsonb_build_object('public', public)::text
  from storage.buckets
order by 1, 2, 3;
