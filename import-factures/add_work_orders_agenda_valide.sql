-- BT de gamme coche comme fait dans Google Tasks (liste "GMAO Pro" d'Antoine ou de Pauline) : sync_gamme_calendar.py
-- renseigne ces 2 colonnes ; GMAO Pro (index.html, a l'ouverture) termine alors le BT avec la meme logique que le
-- bouton "Terminer" (validerGamme : met a jour la gamme et cree le BT suivant).
alter table work_orders add column if not exists agenda_valide_at timestamptz;
alter table work_orders add column if not exists agenda_valide_par text;
