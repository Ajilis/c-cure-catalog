# c-cure-catalog — le backend du store

Ce dépôt **est** le backend de l'application Android : il ne contient que des fiches JSON et des
GitHub Actions. Aucun serveur, aucune base de données, aucun APK hébergé.

```
apps/*.json  ──(GitHub Actions toutes les 6 h + à chaque fusion)──►  GitHub Pages
  fiches            │ interroge l'API GitHub des projets d'origine        index.json
  rédigées          │ télécharge et inspecte leurs APK                        │
  à la main         ▼ (paquet, versionCode, ABI, signature, SHA-256)          ▼
                                                                    Application Android
                                       télécharge l'APK ◄── releases GitHub du projet d'origine
```

L'application ne lit qu'**un seul fichier statique** (`index.json`, servi par le CDN de GitHub Pages).
Elle n'appelle jamais l'API GitHub, donc pas de limite de 60 requêtes/heure côté utilisateurs.

## Mise en route (une seule fois)

1. Pousser ce dossier dans un dépôt public `Ajilis/c-cure-catalog`.
2. **Settings → Pages → Build and deployment → Source : GitHub Actions**.
3. **Actions → Publier le catalogue → Run workflow**.
4. Le catalogue est servi à `https://ajilis.github.io/c-cure-catalog/index.json`
   (et une page lisible à `https://ajilis.github.io/c-cure-catalog/`).

## Organisation

| Chemin | Rôle |
|---|---|
| `apps/<id>.json` | Une fiche par application (voir [CONTRIBUTING.md](CONTRIBUTING.md)) |
| `configs/<id>/` | Fichiers de configuration proposés par le store pour une application (champ `config`) |
| `wallpapers/` | Fonds d'écran proposés par le store : `<id>.json` + l'image |
| `site/` | Pages statiques publiées avec le catalogue (page d'installation `installer/`) |
| `schema/app.schema.json` | Schéma des fiches (validation + autocomplétion dans VS Code) |
| `scripts/build_index.py` | Génère `index.json` à partir des fiches et de GitHub |
| `tests/` | Tests hors ligne du script |
| `.github/workflows/validate.yml` | Contrôle des Pull Requests (télécharge et inspecte les APK ajoutés) |
| `.github/workflows/publish.yml` | Publication sur GitHub Pages (main, toutes les 6 h, manuel) |
| `docs/index.sample.json` | Exemple d'index généré (données fictives pour les étoiles et empreintes) |

## Format de `index.json` (contrat avec l'application)

`formatVersion` vaut `1`. Toute modification incompatible doit l'incrémenter, et l'application
doit être mise à jour en conséquence (`data/CatalogModels.kt`).

```jsonc
{
  "formatVersion": 1,
  "name": "C-Cure Store",
  "generatedAt": "2026-11-28T12:00:00Z",
  "apps": [{
    "id": "org.fossify.gallery",          // nom de paquet Android
    "name": "…", "summary": "…", "description": "…",
    "categories": ["Photo"], "license": "GPL-3.0", "author": "…",
    "repo": "FossifyOrg/Gallery", "repoUrl": "https://github.com/FossifyOrg/Gallery",
    "website": null, "iconUrl": "https://…", "stars": 1200, "archived": false,
    "antiFeatures": [], "signingCertSha256": [], "addedAt": "2026-11-28",
    "config": {                            // null si aucun fichier de configuration n'est proposé
      "path": "configs/org.fossify.gallery/reglages.gz",   // relatif à l'adresse de index.json
      "fileName": "reglages.gz", "size": 1234, "sha256": "…",   // vérifié par l'app avant enregistrement
      "title": "…", "description": "…", "steps": ["…", "…"]
    },
    "release": {                           // null si le projet n'a pas (encore) de release avec APK
      "tag": "1.14.3", "name": "…", "publishedAt": "…", "url": "…", "prerelease": false, "notes": "…",
      "assets": [{
        "name": "gallery-52-foss-arm64-v8a-release.apk",
        "url": "https://github.com/…/releases/download/…",   // téléchargement direct depuis le projet d'origine
        "size": 17511219, "assetId": 123, "updatedAt": "…",
        "sha256": "…",                     // empreinte du fichier, vérifiée par l'app avant installation
        "packageName": "org.fossify.gallery", "versionCode": 52, "versionName": "1.14.3",
        "minSdk": 26, "abis": ["arm64-v8a"], // [] = universel
        "signer": "…"                      // SHA-256 du certificat de signature
      }]
    }
  }],
  "wallpapers": [{                         // fonds d'écran (liste vide s'il n'y en a pas)
    "id": "c-cure-systems", "title": "C-Cure Systems", "description": "…",
    "path": "wallpapers/c-cure-systems.jpg", "fileName": "c-cure-systems.jpg",
    "size": 1234567, "sha256": "…", "width": 1440, "height": 3200,
    "preview": "wallpapers/c-cure-systems.<début du sha256>.preview.jpg", "addedAt": "2026-12-04"
  }]
}
```

Les champs issus de l'inspection (`sha256`, `versionCode`, `abis`, `signer`…) peuvent valoir `null`
si l'inspection n'a pas été possible ; l'application se replie alors sur le nom des fichiers et le
numéro de version.

## Règles de publication

- Une fiche invalide bloque la Pull Request et la publication.
- En publication, un projet en échec (dépôt supprimé, APK mal signé, GitHub indisponible) est écarté
  ou garde ses données précédentes, sans bloquer le reste du catalogue. Le détail apparaît dans le
  résumé du workflow.
- Les APK déjà inspectés ne sont pas retéléchargés : le script réutilise l'index déjà publié.
