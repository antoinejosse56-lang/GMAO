-- Document du bien rattache a un artisan (ex : attestation decennale d'un artisan).
-- Le fichier reste classe avec le bien (NAS et GMAO) ; fournisseur_id ne sert qu'a l'afficher dans la fiche de l'artisan.
alter table bien_documents add column if not exists fournisseur_id uuid references fournisseurs(id) on delete set null;
create index if not exists bien_documents_fournisseur_idx on bien_documents(fournisseur_id);
