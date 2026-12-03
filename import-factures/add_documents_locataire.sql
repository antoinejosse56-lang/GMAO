  -- Un document classe (documents a valider, ou facture a valider reclassee en
  -- document) peut concerner un local ET, en plus, un locataire de ce local :
  -- contrat, courrier, attestation... Le local reste choisi en premier (colonne
  -- `bien`), le locataire est optionnel.
  --   - bien_documents.tenant_id      : lien du document classe vers le locataire
  --   - documents_a_valider.tenant_id : choix memorise pendant le classement
  -- Aucune donnee existante n'est modifiee (colonnes vides par defaut).
  -- Si le locataire est supprime, le document reste rattache au local.
  alter table bien_documents add column if not exists tenant_id uuid references tenants(id) on delete set null;
  alter table documents_a_valider add column if not exists tenant_id uuid references tenants(id) on delete set null;
  
  -- Retour arriere (a n'executer que pour annuler) :
  --   alter table bien_documents drop column if exists tenant_id;
  --   alter table documents_a_valider drop column if exists tenant_id;
