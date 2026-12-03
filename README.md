# Veille LMR – Règlement (CE) n° 396/2005

Outil de veille automatique des amendements des limites maximales de résidus (LMR) de pesticides,
centré sur nos fruits : agrumes, pommes, poires, abricots, pêches, prunes, fraises, fruits de la passion,
bananes, mangues, grenades, goyaves, litchis, ananas.

Pour chaque nouveau règlement, l'outil répond automatiquement à nos 5 questions :

| # | Question | Source / méthode |
|---|----------|------------------|
| 0 | Quels pesticides sont concernés ? | Titre du règlement + en-têtes des tableaux d'annexe |
| 1 | Nos fruits sont-ils touchés ? Quelle nouvelle LMR ? | Lignes des tableaux d'annexe (codes produits de l'annexe I) + mentions dans les considérants |
| 2 | À partir de quand ? | Article final : entrée en vigueur (« vingtième jour… ») et « It shall apply from… » |
| 3 | Les produits mis sur le marché / importés avant la date sont-ils OK ? | Article transitoire « …shall continue to apply to products… before… », **y compris les exceptions** (ex. « except for ethephon in or on apples ») analysées couple par couple |
| 4 | Le pesticide est-il autorisé dans l'UE ? | API officielle de la base de données pesticides de l'UE (DG SANTE), avec repli sur les considérants |

## Fonctionnement

```
GitHub Actions (jours ouvrés, 2×/jour)
   └─ scripts/veille.py
        1. interroge Cellar (Office des publications de l'UE, SPARQL) : actes qui modifient/corrigent 32005R0396
        2. télécharge le texte de chaque nouvel acte (Cellar, repli EUR-Lex)
        3. l'analyse (scripts/parse_act.py) pour les fruits de config.json
        4. interroge la base UE pour le statut d'approbation
        5. écrit public/data.json + public/feed.xml, commit → Vercel redéploie la page
        6. alerte : issue GitHub (e-mail GitHub automatique) + e-mail SMTP / webhook Teams-Slack (optionnels)
```

La première exécution analyse tout l'historique depuis `start_date` (2024-01-01 par défaut) sans déclencher
une alerte par acte ancien (une seule issue récapitulative).

## Mise en place (≈ 15 minutes)

### 1. GitHub
1. Créez un dépôt (privé possible), par ex. `veille-lmr`, et poussez-y ce dossier :
   ```bash
   cd veille-lmr
   git init && git add . && git commit -m "Veille LMR"
   git branch -M main
   git remote add origin https://github.com/<votre-compte>/veille-lmr.git
   git push -u origin main
   ```
2. **Settings → Actions → General → Workflow permissions** : cochez *Read and write permissions*.
3. Onglet **Actions** → *Veille LMR* → **Run workflow** pour lancer la première analyse (quelques minutes).
4. Pour recevoir les alertes par e-mail via GitHub : bouton **Watch → All Activity** sur le dépôt
   (chaque personne de l'équipe qui doit être alertée le fait), ou ajoutez les identifiants GitHub dans
   `github_mentions` de `config.json`.

### 2. Vercel
1. Sur vercel.com : **Add New → Project → Import** le dépôt GitHub.
2. Framework : *Other*. Aucun réglage à changer (`vercel.json` publie le dossier `public/`).
3. Copiez l'URL obtenue et ajoutez-la dans GitHub : **Settings → Secrets and variables → Actions → Variables**
   → `SITE_URL` = `https://votre-projet.vercel.app` (pour les liens dans les alertes et le flux RSS).
4. Pour un dépôt et une page privés : activez *Vercel Authentication* (Settings → Deployment Protection).

### 3. Alertes e-mail directes (optionnel)
Dans **Settings → Secrets and variables → Actions → Secrets** :

| Secret | Exemple |
|---|---|
| `SMTP_HOST` | `smtp.office365.com` ou `smtp.gmail.com` |
| `SMTP_PORT` | `587` |
| `SMTP_USER` / `SMTP_PASSWORD` | compte d'envoi (mot de passe d'application) |
| `SMTP_FROM` | `veille-lmr@votre-societe.com` |
| `ALERT_EMAIL_TO` | `qualite@…, achats@…` |
| `WEBHOOK_URL` | URL de webhook entrant Teams / Slack (optionnel) |

Le flux `https://votre-projet.vercel.app/feed.xml` peut aussi être ajouté dans Outlook (dossier « Flux RSS ») ou Teams.

## Utilisation courante

- **Ajouter / retirer un fruit** : modifiez `config.json` (codes de l'annexe I du Règlement 396/2005 + motif de
  recherche en anglais), puis lancez *Run workflow* avec **reprocess_all** coché.
- **Forcer l'analyse d'un acte** : *Run workflow* avec le champ `celex` (ex. `32026R0215`), ou ajoutez-le dans
  `data/manual_celex.txt`.
- **Notes internes** sur un règlement (décision, fournisseurs contactés…) : `data/overrides.json`
  (`{"32026R0215": "Fournisseurs Espagne contactés le 12/02"}`), affichées sur la fiche.
- **Tester le parseur en local** : `pip install -r requirements.txt && python -m unittest discover -s tests`.
- Analyser un fichier HTML téléchargé depuis EUR-Lex :
  `python scripts/veille.py --html acte.html --celex 32026R0215 --no-alerts`.

## Lire le tableau de bord

- **Nouvelle LMR** : valeur en mg/kg lue dans l'annexe du règlement. `(*)` = limite de quantification (case orange) ;
  `(+)` = note de bas de page dans l'annexe (à lire dans le texte).
- **Avant (connue)** : dernière valeur vue par l'outil dans un amendement précédent. Pour la valeur actuellement en
  vigueur, le lien « LMR actuelles » ouvre la base UE.
- **Transition** : « non » (cadre rouge) = ce couple pesticide/fruit est exclu de la période transitoire : la
  nouvelle LMR vaut aussi pour la marchandise déjà importée.
- Un remplacement de colonne dans l'annexe fait apparaître **toutes** les valeurs du pesticide, y compris celles
  qui ne changent pas : regardez « Avant », les considérants et la base UE pour confirmer un vrai changement.

## Limites connues

- L'analyse est automatique : elle sert à trier et à alerter, **le texte publié au JO fait foi**. Les fiches
  incomplètes sont marquées « À vérifier ».
- Les textes sont lus en anglais (les citations restent en anglais) ; liens FR fournis.
- Si les sources de l'UE changent de format, une issue « ❌ Veille LMR : erreur » est ouverte automatiquement.
