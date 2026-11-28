# Dashboard Menubar

Une app macOS qui vit dans la barre de menu et qui affiche en un coup d'oeil :

- **Google Calendar** : prochain événement (titre, horaire, lieu)
- **Gmail** : nombre de mails non lus + expéditeur et résumé IA du dernier mail

## Fonctionnement

```
menubar.py (toujours actif via LaunchAgent)
   └──(toutes les 1 min, in-process)── dashboard_update.main() ──> dashboard.json
                                ├── gws ── Calendar + Gmail
                                └── summarize_mail.main() ── Azure OpenAI
```

- `menubar.py` est le chef d'orchestre : un seul process, maintenu en vie par un LaunchAgent (`KeepAlive`). Il déclenche la collecte in-process toutes les 1 min, relit `dashboard.json` toutes les 10 s, affiche Gmail, et le chiffre sur la cloche.
- `load_env.py` charge le fichier `.env` au démarrage (stdlib, pas de dépendance `python-dotenv`).
- `dashboard_update.py` appelle les APIs Google Calendar et Gmail via [`gws`](https://github.com/nicholasgasior/gws), et écrit le résultat dans `dashboard.json`.
- `gws_errors.py` détecte les échecs OAuth de gws (token révoqué, `invalid_grant`, credentials absents).
- `summarize_mail.py` envoie le corps du dernier mail Gmail à Azure OpenAI et écrit un résumé d'une phrase.

## Menu

| Item                     | Action au clic                                           |
| ------------------------ | -------------------------------------------------------- |
| Prochain événement       | Ouvre Google Calendar                                    |
| Gmail : X non lus        | Ouvre Gmail                                              |
| Dernière mise à jour     | Ouvre le fichier JSON                                    |
| Marquer le mail comme lu | Retire UNREAD du dernier mail, puis relance une collecte |
| Supprimer le mail        | Supprime le dernier mail, puis relance une collecte      |
| Forcer la mise à jour    | Appelle Google et réécrit le JSON                        |
| Quitter                  | Quitter l'app                                            |

### Indicateurs de connexion dans le menu

| Suffixe | Condition                        | Action suggérée       |
| ------- | -------------------------------- | --------------------- |
| ✈️      | `connectivity` = `offline`       | Réseau indisponible.  |
| ⚠️      | `gmail_status` = `error`         | Vérifier API ou logs. |
| 🔑      | `gws_auth_status` = `auth_error` | Reconnecter Google.   |

## Structure

```
dashboard-menubar/
├── menubar.py              # App barre de menus (rumps)
├── dashboard_update.py     # Collecte Calendar + Gmail
├── gws_errors.py           # Détection erreurs OAuth gws
├── mail_trash.py           # Actions écriture vedette (lu / corbeille ; Gmail gws)
├── load_env.py             # Charge .env au démarrage
├── .env.example            # Modèle d'identifiants
├── summarize_mail.py       # Résumé du dernier mail Gmail via Azure OpenAI
├── dashboard.json          # Données collectées (gitignored)
├── assets/
│   ├── bell.svg            # Icône source (SVG)
│   └── bell.png            # Icône menubar (PNG 44×44, template)
├── logs/                   # Logs LaunchAgents (gitignored)
├── .gitignore
└── README.md
```
