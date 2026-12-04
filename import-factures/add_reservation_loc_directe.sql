-- "Loc en direct" : une reservation courte duree annulee, une periode fermee ('ferme') ou une periode bloquee
-- Lodgify ("Closed Period", "Not Available"...) n'entre PAS dans les totaux de nuits / statistiques, sauf si
-- cette case est cochee (location faite en direct, saisie comme periode bloquee). Colonne additive, defaut false :
-- gestion.html et saisie.html n'ecrivent jamais cette colonne (PATCH partiels), les synchros Lodgify non plus.
alter table reservations add column if not exists loc_directe boolean not null default false;
