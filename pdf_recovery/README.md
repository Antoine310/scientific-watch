# Récupération des PDF de la veille scientifique

Programme Python local : **Notion → recherche de PDF accessibles → Google Drive + Zotero Web**. Il lit toute la base Notion paginée, traite les articles un par un et enregistre la progression dans SQLite après chaque étape. Il ne modifie pas Notion, les workflows existants ni le reste du dépôt.

## Ce que le programme fait

- Déduplique les références par DOI, puis par titre normalisé et année compatible ; fusionne les thèmes. Priorité aux références marquées Haute.
- Recherche un PDF déjà présent dans Zotero Web, une copie déjà créée par le programme dans Drive, un PDF ajouté manuellement et des copies publiques (DOI via Unpaywall, Crossref pour retrouver le DOI, liens PDF Notion, arXiv, IACR ePrint, HAL ; OpenAlex en option).
- Valide le PDF (lecture des premières pages, titre ou DOI, texte extractible, taille au plus 50 Mio). Ne contourne pas les paywalls ni les obstacles d'accès ; ne télécharge pas de simples pages HTML.
- Envoie chaque PDF vérifié dans un dossier **privé** de Google Drive via l'API, puis joint le PDF à la référence Zotero avec l'API Zotero Web. Les références et les pièces jointes existantes ne sont ni remplacées ni supprimées.
- Classe les références importées dans la collection personnelle **Veille scientifique**, avec une sous-collection par thème Notion (une même référence peut appartenir à plusieurs collections). Les articles sans thème vont dans **Sans thème**.
- Sauvegarde l'état local et publie les rapports CSV dans Drive toutes les dix tentatives ainsi qu'à la fin. Un article sans PDF n'est pas créé dans Zotero par ce programme.
- En cas d'échec Zotero, garde le PDF dans Drive et note l'import restant à faire, sans bloquer toute la collecte.

## 1. Installation locale

Python 3.10 ou plus récent. Si le dépôt est déjà cloné, exécuter `git pull` depuis sa racine. Sinon, le cloner :

```bash
git clone https://github.com/Antoine310/scientific-watch.git
cd scientific-watch
```

Sous macOS/Linux :

```bash
cd pdf_recovery
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest -v
```

Sous Windows PowerShell, après être entré dans `pdf_recovery` :

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest -v
```

Dans les commandes ci-dessous, utiliser ` .\.venv\Scripts\python.exe` à la place de `python` sous Windows si le venv n'est pas activé.

## 2. Notion (lecture seule)

- Dans https://www.notion.so/profile/integrations, utiliser une intégration interne existante ou créer une intégration réservée à cette collecte, avec accès en lecture.
- Dans la base de veille Notion, ajouter cette intégration via le menu **Connexions**.
- Conserver le jeton sur son ordinateur. Le programme le demande dans le terminal, en saisie masquée ; il accepte aussi la variable d'environnement `NOTION_TOKEN`.
- Utiliser l'identifiant du **data source** de la base (distinct de l'identifiant de la base de données) ; le programme le demande si `--notion-source` n'est pas fourni. Il accepte aussi `NOTION_DATA_SOURCE_ID`.
- Les propriétés attendues sont celles de la base de veille : Titre, DOI, Lien article, Auteurs, Date de publication, Type publication, Thèmes, Priorité, Pertinence.

Guide : https://developers.notion.com/reference/query-a-data-source

## 3. Zotero (une clé d'écriture dédiée)

1. Ouvrir https://www.zotero.org/settings/keys.
2. Choisir **Create new private key**.
3. Donner un nom, par exemple `Veille PDF local`.
4. Autoriser la lecture de la bibliothèque personnelle et **Allow write access**. Il n'est pas nécessaire d'autoriser les bibliothèques de groupes.
5. Le programme demandera la clé en saisie masquée (ou via `ZOTERO_WRITE_API_KEY`).

Ne pas remplacer une clé de lecture utilisée dans un workflow existant. Ce programme utilise Zotero Web, pas l'API locale du bureau : l'application Zotero peut rester fermée pendant l'exécution. Synchroniser ensuite Zotero sur son ordinateur si souhaité. Les PDF sont de véritables pièces jointes stockées, pas des liens vers Drive.

**Attention :** Zotero propose 300 Mo gratuits pour les fichiers synchronisés. Une grande bibliothèque peut demander davantage d'espace. Si Zotero refuse l'envoi (quota/droits), les PDF restent dans Drive et la liste des références à compléter est sauvegardée. Relancer ensuite avec suffisamment de stockage et une clé valide. Le programme n'achète aucun abonnement.

Documentation : https://www.zotero.org/support/dev/web_api/v3/file_upload ; https://www.zotero.org/storage

## 4. Google Drive (OAuth de type application de bureau)

Cette étape est à effectuer une seule fois dans le navigateur, avec son propre compte Google.

1. Ouvrir https://console.cloud.google.com/.
2. Créer un projet, par exemple `Veille scientifique PDF`.
3. Dans **API et services → Bibliothèque**, activer **Google Drive API**.
4. Configurer l'écran de consentement OAuth / Google Auth Platform (nom de l'application, adresse de support ; pour un compte Google personnel, audience externe). Si l'application est en mode test, ajouter son adresse Google parmi les utilisateurs de test.
5. Dans **Clients / Identifiants**, créer un **ID client OAuth** de type **Application de bureau** (Desktop app).
6. Télécharger le fichier JSON du client OAuth. Ne pas partager le fichier et ne pas le placer dans le dépôt Git.
7. Le fournir avec `--google-client /chemin/vers/le/fichier.json`, ou le placer sous le nom `google-client.json` dans le dossier utilisateur `~/.veille-pdf/`.

Le premier lancement en mode `--apply` ouvre une fenêtre Google pour sélectionner son compte et autoriser l'application. Le périmètre OAuth utilisé est `drive.file` : accès limité aux fichiers créés ou ouverts avec l'application. Le script crée son propre dossier : il ne parcourt pas le contenu complet de Drive. Le jeton de reconnexion reste local dans `~/.veille-pdf/google-token.json` (sous Windows, le répertoire utilisateur). Selon le statut de publication et les politiques du compte, Google peut demander une nouvelle consentement OAuth, notamment après expiration d'un jeton d'une application en mode test.

Guide officiel : https://developers.google.com/workspace/drive/api/quickstart/python

## 5. Lancer

Depuis `pdf_recovery`, le mode aperçu ne fait que lire les références Notion et Zotero et affiche les rapprochements :

```bash
python veille_pdf.py
```

Pour une première validation réelle sur 10 articles (facultatif, recommandé car les tests automatiques utilisent des API simulées) :

```bash
python veille_pdf.py --apply --limit 10 --google-client "/chemin/fichier-client.json"
```

Pour traiter **tous les articles**, avec reprise automatique :

```bash
python veille_pdf.py --apply --google-client "/chemin/fichier-client.json"
```

Les jetons Notion/Zotero sont demandés si leurs variables d'environnement n'ont pas été définies. L'adresse e-mail de contact exigée pour Unpaywall et Crossref est aussi demandée. Elle est envoyée à ces services lors des recherches. Optionnel : définir `OPENALEX_API_KEY` avant le lancement pour ajouter OpenAlex aux sources de PDF (vérifier le quota et la tarification liés à sa clé). Le programme n'utilise pas d'API de LLM.

Pour continuer plus tard, relancer la même commande depuis le même ordinateur et compte. Le programme saute les articles terminés, réutilise les PDF déjà présents dans son dossier Drive, retente les erreurs et les importations Zotero incomplètes ; les recherches sans résultat sont ignorées par défaut jusqu'à indication contraire.

```bash
python veille_pdf.py --apply --retry-missing
python veille_pdf.py --apply --watch 3600
```

La première commande retente les PDF introuvables ; la deuxième surveille Notion toutes les heures, pour détecter les nouvelles références, tant que l'ordinateur et le programme sont actifs. `Ctrl+C` arrête le programme et la progression reste disponible. `--recheck` recontrôle aussi les articles déjà terminés, par exemple après une modification manuelle des destinations. On peut combiner les options avec `--google-client` si nécessaire. Pour consulter toutes les options : `python veille_pdf.py --help`.

## 6. Résultats

Dans Google Drive :

```text
Veille scientifique — PDF/
├── PDF/
│   └── année - titre - identifiant.pdf
├── progression.csv
└── À traiter manuellement/
    ├── PDF_introuvables.csv
    ├── Zotero_a_completer.csv
    └── Erreurs_a_reessayer.csv
```

Les rapports contiennent les titres, DOI, liens Notion/article, noms de fichier attendus, sources et motifs. Il ne s'agit pas de PDF fictifs pour les articles introuvables : uniquement de listes de travail.

Dans Zotero :

```text
Ma bibliothèque/
└── Veille scientifique/
    ├── [thème Notion 1]
    ├── [thème Notion 2]
    └── ...
```

Les rapports sont aussi disponibles dans `~/.veille-pdf/rapports/`. Pour un PDF récupéré manuellement avec un accès autorisé, mettre le fichier sous le **nom de fichier attendu** du CSV dans `~/.veille-pdf/manuels/`, puis relancer `--apply`. Le script le validera et l'intégrera, même si sa recherche précédente avait échoué. Les fichiers manuels ne sont pas supprimés. Les PDF ne sont jamais ajoutés à Git ni à Notion.

## Limites / sécurité

- Aucun moteur ne permet de garantir la récupération de tous les PDF. Les articles sous paywall, les PDF scannés, les fichiers de plus de 50 Mio, les titres ambigus et les versions différentes à contrôler peuvent rester à traiter. Les sources/règles conservatrices privilégient la précision plutôt que la quantité ; ne pas assimiler le titre/DOI confirmé à une garantie bibliographique absolue. Certaines copies libres peuvent être des prépublications ou manuscrits acceptés.
- Les fichiers téléchargés sont conservés dans le dossier Drive privé, et la copie Zotero Web est confirmée par empreinte. Les PDF obtenus automatiquement utilisent des liens publics ; le programme n'utilise pas les cookies du navigateur ni l'accès institutionnel. Respecter les conditions de diffusion, notamment pour tout PDF ajouté manuellement.
- Le dépôt peut être public : ne jamais commiter un jeton, le JSON OAuth, les rapports, l'état SQLite ou les PDF. Garder `~/.veille-pdf/` hors du dépôt et le sauvegarder (ce répertoire contient le jeton Google). Ne jamais envoyer les secrets dans une conversation.
- Les tests `unittest` valident la logique locale, la déduplication, le contrôle du PDF, les checkpoints et le comportement de la collecte face au quota Zotero avec des API simulées. Les véritables autorisations et transferts doivent encore être validés localement avec les comptes de l'utilisateur.
