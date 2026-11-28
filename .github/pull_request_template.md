## Application ajoutée ou modifiée

- Dépôt d'origine : https://github.com/…
- Fiche : `apps/<id>.json`

## Vérifications

- [ ] Le fichier s'appelle exactement `<nom de paquet>.json`
- [ ] Les releases du projet contiennent des APK et `apkPattern` ne retient que la bonne variante
- [ ] Le projet est sous licence libre
- [ ] (Recommandé) `signingCertSha256` est renseigné avec l'empreinte du certificat du développeur

Le contrôle automatique télécharge les APK retenus et vérifie le nom de paquet et la signature.
Le résultat apparaît dans l'onglet **Checks** de la Pull Request.
