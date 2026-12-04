# Ajouter une application au catalogue

Le store n'héberge aucun APK : il les télécharge **dans les releases GitHub du projet d'origine**.
Une application peut donc être ajoutée si son dépôt GitHub publie des fichiers `.apk` dans ses releases.

## 1. Créer la fiche

Créez `apps/<nom.de.paquet>.json` (le nom du fichier **doit** être l'`applicationId`) :

```json
{
  "$schema": "../schema/app.schema.json",
  "id": "org.exemple.app",
  "name": "Exemple",
  "repo": "proprietaire/projet",
  "summary": "Ce que fait l'app, en une ligne.",
  "categories": ["Outils"],
  "addedAt": "2026-11-28"
}
```

Seuls `id`, `name` et `repo` sont obligatoires. Le reste (résumé, licence, auteur, icône, étoiles,
version, notes de version) est complété automatiquement depuis GitHub. La liste complète des champs
est dans [`schema/app.schema.json`](schema/app.schema.json) ; VS Code la propose en autocomplétion
grâce à la ligne `$schema`.

## 2. Choisir les bons APK (`apkPattern`)

Beaucoup de projets publient plusieurs variantes. `apkPattern` est une expression régulière Python
appliquée au nom des fichiers de la release :

| Cas | Exemple de fichiers | `apkPattern` |
|---|---|---|
| Une seule variante | `app-release.apk` | *(inutile)* |
| Exclure la variante F-Droid | `app-arm64-v8a-release.apk`, `app-arm64-v8a-fdroid-release.apk` | `^app-(?!.*fdroid).*release\.apk$` |
| Garder la variante « libre » | `KeePassDX-4.5.9-free.apk`, `KeePassDX-4.5.9-libre.apk` | `-libre\.apk$` |
| Garder l'APK universel | `app-release-universal.apk`, `app-release-fdroid.apk` | `universal\.apk$` |

Les APK découpés par architecture (`arm64-v8a`, `armeabi-v7a`, `x86_64`…) sont tous gardés :
l'application choisit celui qui correspond au téléphone. Un APK dont le nom de paquet ne correspond
pas à `id` est écarté automatiquement.

## 3. Épingler le certificat de signature (recommandé)

Si `signingCertSha256` est renseigné, tout APK signé par une autre clé est refusé par le catalogue
**et** par l'application — ce qui protège les utilisateurs si le compte GitHub d'origine est compromis.

Pour obtenir l'empreinte d'un APK officiel :

```bash
apksigner verify --print-certs app.apk | grep "SHA-256"
# ou
keytool -printcert -jarfile app.apk | grep "SHA256:"   # puis retirer les « : » et passer en minuscules
```

## 4. Proposer un fichier de configuration (facultatif)

Le store peut proposer un fichier de configuration à importer dans l'application (bouton
« Installer la configuration » sur sa fiche). Android isole les applications : le store enregistre
le fichier dans **Téléchargements**, puis l'utilisateur l'importe en suivant les étapes affichées.

1. Exportez la configuration depuis l'application elle-même (sa fonction de sauvegarde ou d'export).
2. Placez le fichier dans `configs/<id de l'application>/` (5 Mo maximum).
3. Ajoutez le champ `config` à la fiche :

```json
"config": {
  "file": "configs/dev.kerballone.spamblocker/SpamBlocker.THE-PHONE.gz",
  "title": "Règles THE PHONE",
  "description": "Règles anti-spam recommandées pour les téléphones THE PHONE.",
  "steps": [
    "Ouvrez SpamBlocker Extended, onglet Paramètres.",
    "Dans la section Divers, ouvrez Sauvegarde.",
    "Touchez « Importer » et choisissez le fichier dans Téléchargements."
  ]
}
```

Le catalogue publie le fichier et inscrit son empreinte SHA-256 dans `index.json` : le store refuse
un fichier qui ne correspond pas. Ne mettez jamais de mot de passe ni de clé privée dans un fichier
de configuration : le catalogue est public.

## 5. Proposer un fond d'écran (facultatif)

Le store affiche les fonds d'écran du catalogue dans l'onglet « Aujourd'hui » : un bouton les
applique à l'écran d'accueil et/ou de verrouillage, un autre les enregistre dans Photos.

1. Placez l'image dans `wallpapers/` : JPEG, PNG ou WebP, en portrait, idéalement 1440×3200
   (20 Mo maximum).
2. Créez `wallpapers/<id>.json` :

```json
{
  "$schema": "../schema/wallpaper.schema.json",
  "id": "c-cure-systems",
  "title": "C-Cure Systems",
  "description": "Fond d'écran officiel des téléphones THE PHONE.",
  "file": "wallpapers/c-cure-systems.jpg",
  "addedAt": "2026-12-04"
}
```

La publication vérifie l'image (lisible, portrait, définition suffisante), inscrit son empreinte
SHA-256 dans `index.json` et génère un aperçu léger pour le store.

## 6. Ouvrir la Pull Request

Le contrôle automatique valide la fiche, télécharge les APK retenus, vérifie le nom de paquet et la
signature, puis affiche un résumé dans l'onglet **Checks**. Une fois fusionnée, l'application apparaît
dans le store à la publication suivante (quelques minutes).

Vous pouvez aussi simplement [proposer une application](../../issues/new?template=proposer-une-app.yml)
via le formulaire d'issue.

## Tester en local

```bash
pip install -r scripts/requirements.txt
python scripts/build_index.py --check-only            # validation des fiches, sans réseau
GITHUB_TOKEN=... python scripts/build_index.py --only org.exemple.app --strict --out /tmp/out
python -m unittest discover -s tests -v
```

L'inspection des APK utilise `aapt2` et `apksigner` du SDK Android (variable `ANDROID_HOME`).
Sans eux, ajoutez `--no-inspect` : l'index est produit sans `versionCode`, ABI ni signature.
