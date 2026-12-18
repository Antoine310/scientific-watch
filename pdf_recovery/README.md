# Récupération des PDF de la veille scientifique

Programme Python local : **Notion → recherche de PDF accessibles → Google Drive + Zotero Web**. Il lit toute la base Notion paginée, traite les articles un par un et enregistre la progression dans SQLite après chaque étape. Il ne modifie pas Notion, les workflows existants ni le reste du dépôt.

## Ce que le programme fait

- Déduplique les références par DOI, puis par titre normalisé et année compatible ; fusionne les thèmes. Priorité aux références marquées Haute.
- Recherche un PDF déjà présent dans Zotero Web, une copie déjà créée par le programme dans Drive, un PDF ajouté manuellement et des copies publiques (DOI via Unpaywall, Crossref pour retrouver le DOI, liens PDF Notion, arXiv, IACR ePrint, HAL, USENIX, archives DSpace et pages officielles d’articles ; OpenAlex en option).
- Tente également les anciens liens HTTP en HTTPS, et détecte les liens PDF publics dans les métadonnées et les pages d’articles lorsqu’aucune copie directe n’a été trouvée (requêtes bornées, sans connexion ni contournement des accès restreints).
- Valide le PDF (lecture des premières pages, titre ou DOI, texte extractible, taille au plus 50 Mio). Ne contourne pas les paywalls ni les obstacles d'accès ; ne télécharge pas de simples pages HTML.
- Dépose chaque PDF vérifié dans un dossier local **privé** synchronisé par Google Drive pour ordinateur, puis crée ou réutilise la référence bibliographique Zotero avec l'API Zotero Web. Par défaut, aucune nouvelle pièce jointe PDF n'est créée ni envoyée à Zotero. Les références et les pièces jointes existantes ne sont ni remplacées ni supprimées.
- Classe les références importées dans la collection personnelle **Veille scientifique**, avec une sous-collection par thème Notion (une même référence peut appartenir à plusieurs collections). Les articles sans thème vont dans **Sans thème**.
- Sauvegarde l'état local et publie les rapports CSV dans Drive toutes les dix tentatives ainsi qu'à la fin. Un article sans PDF n'est pas créé dans Zotero par ce programme.
- En cas d'échec Zotero, garde le PDF dans Drive et note l'import restant à faire, sans bloquer toute la collecte.

## 1. Installation locale

Python 3.10 ou plus récent. Si le dépôt est déjà cloné, exécuter `git pull` depuis sa racine. Sinon, le cloner :

```bash
git clone https://github.com/Antoine310/scientific-watch.git
cd scientific-watch
```

Sous macOS (ou Linux avec un dossier Drive synchronisé par un moyen compatible) :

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

Dans les commandes ci-dessous, utiliser `.\.venv\Scripts\python.exe` à la place de `python` sous Windows si le venv n'est pas activé.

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

Ne pas remplacer une clé de lecture utilisée dans un workflow existant. Ce programme utilise Zotero Web, pas l'API locale du bureau : l'application Zotero peut rester fermée pendant l'exécution. Synchroniser ensuite Zotero sur son ordinateur si souhaité. Les PDF sont archivés dans Drive, et les métadonnées sont classées dans Zotero. Les pièces jointes existantes restent intactes. L'option `--upload-zotero-pdfs` permet, si souhaité, de créer de véritables pièces jointes Zotero stockées.

**Attention :** Zotero propose 300 Mo gratuits pour les fichiers synchronisés. Une grande bibliothèque peut demander davantage d'espace. Le mode par défaut évite toute nouvelle consommation du quota de stockage Zotero pour les PDF. Pour ajouter les PDF à Zotero plus tard, une fois le stockage suffisant, relancer avec `--upload-zotero-pdfs` : les fichiers déjà archivés dans Drive seront réutilisés, et le fichier `Zotero_a_completer.csv` indique les pièces jointes manquantes. Le programme n'achète aucun abonnement.

Documentation : https://www.zotero.org/support/dev/web_api/v3/file_upload ; https://www.zotero.org/storage

## 4. Google Drive pour ordinateur (sans API Google)

1. Télécharger l'application depuis https://www.google.com/drive/download/ et l'installer.
2. Ouvrir Google Drive pour ordinateur, se connecter à son compte Google et attendre qu'il soit prêt.
3. Dans l'Explorateur Windows ou le Finder macOS, ouvrir **Google Drive → Mon Drive**. Le chemin dépend du compte et de la configuration ; le copier depuis l'Explorateur ou le Finder.
4. Vérifier que le dossier de destination n'est pas partagé et qu'il reste suffisamment de stockage local et dans Google Drive. Le script crée automatiquement un dossier `Veille scientifique — PDF` dans le dossier Mon Drive indiqué.

**Aucun projet Google Cloud, client OAuth ou fichier JSON nécessaire.** L'application Google Drive se charge de la synchronisation avec le cloud. Le programme contrôle seulement les fichiers locaux (empreinte MD5 après copie), pas la fin de la synchronisation distante ni les droits de partage. Attendre la fin de la synchronisation et vérifier les fichiers sur https://drive.google.com/drive/my-drive.

Le dossier de sélection doit déjà exister. Indiquer son chemin avec `--drive-dir` ou répondre à la question du terminal lors du premier lancement. Le chemin est mémorisé dans l'état local pour les lancements suivants. Les chemins ci-dessous sont des exemples à remplacer par le chemin réel :

- Windows : `G:\Mon Drive` (la lettre et le nom du dossier peuvent varier).
- macOS : le chemin du dossier Mon Drive visible via Google Drive dans le Finder.

Pour une première validation, déposer temporairement un petit fichier non sensible dans le dossier Mon Drive et vérifier sa présence sur Drive Web ; il est ensuite possible de le retirer.

Si une ancienne version utilisant l'API Drive a réellement été lancée, utiliser un nouveau dossier d'état via `--state-dir` pour séparer les deux configurations. Les PDF précédents portant le même nom dans le dossier de destination seront reconnus ; ne pas déplacer, supprimer ou renommer les fichiers automatiquement.

## 5. Lancer

Depuis `pdf_recovery`, le mode aperçu ne fait que lire les références Notion et Zotero et affiche les rapprochements :

```bash
python veille_pdf.py
```

Pour une première validation réelle sur 10 articles (facultatif, recommandé car les tests automatiques utilisent des API simulées) :

```bash
python veille_pdf.py --apply --limit 10
```

Pour traiter **tous les articles**, avec reprise automatique :

```bash
python veille_pdf.py --apply
```

Lors du premier lancement, le chemin du dossier Mon Drive est demandé (sauf si `--drive-dir` est précisé). Les jetons Notion/Zotero sont demandés si leurs variables d'environnement n'ont pas été définies. L'adresse e-mail de contact exigée pour Unpaywall et Crossref est aussi demandée. Elle est envoyée à ces services lors des recherches. Optionnel : définir `OPENALEX_API_KEY` avant le lancement pour ajouter OpenAlex aux sources de PDF (vérifier le quota et la tarification liés à sa clé). Le programme n'utilise pas d'API de LLM.

Pour continuer plus tard, relancer la même commande depuis le même ordinateur et compte. Le programme saute les articles terminés (`done` : PDF présent dans les deux services ; `metadata_done` : PDF dans Drive et référence dans Zotero), réutilise les PDF déjà présents dans son dossier Drive, retente les erreurs et les imports de références Zotero incomplètes ; les recherches sans résultat sont ignorées par défaut jusqu'à indication contraire.

```bash
python veille_pdf.py --apply --retry-missing
python veille_pdf.py --apply --watch 3600
```

La première commande retente les PDF introuvables ; la deuxième surveille Notion toutes les heures, pour détecter les nouvelles références, tant que l'ordinateur et le programme sont actifs. `Ctrl+C` arrête le programme et la progression reste disponible. `--recheck` recontrôle aussi les articles déjà terminés, par exemple après une modification manuelle des destinations. En mode normal, `metadata_done` est une réussite et signifie que le PDF est vérifié dans le dossier local Drive et que la référence est confirmée dans Zotero Web. `done` indique un PDF également confirmé dans Zotero Web. La synchronisation Google Drive vers Internet reste gérée par Google Drive pour ordinateur. Pour consulter toutes les options : `python veille_pdf.py --help`.

## 6. Résultats

Dans Google Drive :

```text
Veille scientifique — PDF/
├── PDF/
│   └── année - titre - identifiant.pdf
├── progression.csv
├── Correspondance_Zotero_Drive.csv
└── À traiter manuellement/
    ├── PDF_introuvables.csv
    ├── Zotero_a_completer.csv
    └── Erreurs_a_reessayer.csv
```

Les rapports contiennent les titres, DOI, liens Notion/article, chemins relatifs des fichiers Drive, noms de fichier attendus, sources et motifs. Le fichier `Correspondance_Zotero_Drive.csv` relie chaque référence Zotero reconnue à son chemin de PDF dans Drive. Le fichier `Zotero_a_completer.csv` liste les références avec PDF dans Drive mais sans la même pièce jointe Zotero Web, y compris les archives volontaires en mode métadonnées seules. Il ne s'agit pas de PDF fictifs pour les articles introuvables : uniquement de listes de travail.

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
- Les fichiers téléchargés sont conservés dans le dossier Drive choisi, dont la confidentialité et la synchronisation Web doivent être vérifiées dans Google Drive. La copie locale est confirmée par empreinte, ainsi que l'éventuelle copie Zotero Web si l'envoi est activé. Les PDF obtenus automatiquement utilisent des liens publics ; le programme n'utilise pas les cookies du navigateur ni l'accès institutionnel. Respecter les conditions de diffusion, notamment pour tout PDF ajouté manuellement.
- Le dépôt peut être public : ne jamais commiter un jeton, les rapports, l'état SQLite ou les PDF. Garder `~/.veille-pdf/` hors du dépôt et le sauvegarder. Les clés des API Notion et Zotero sont saisies localement et ne sont pas sauvegardées par le programme. Ne jamais envoyer les secrets dans une conversation.
- Les tests `unittest` valident la logique locale, la déduplication, le contrôle du PDF, les checkpoints, la copie vers un vrai dossier local, la protection des doublons et le comportement de la collecte face au quota Zotero avec des API simulées. Les véritables autorisations et transferts doivent encore être validés localement avec les comptes de l'utilisateur.
