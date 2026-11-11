# Historique Nextcloud

## 1.6.0 - 2026-11-11

Limite constatée le 11/11/2026 en créant le wiki Hermine : aucune capacité sur
l'application Collectifs, création et identifiant d'URL obtenus par le navigateur.

- `nextcloud_list_collectives(include_members=True)` : nom, id, slug, `url_path`
  (ex. `Hermine-25`), `url`, `folder` WebDAV, équipe et membres. Une équipe
  illisible donne `members=null` et `members_error` sans faire échouer la liste.
- `nextcloud_create_collective(name, emoji="", members=None)` : création par l'API de
  l'application, puis ajout des membres à l'équipe. Membres mal formés refusés avant
  toute écriture ; échec des membres après création signalé sans masquer le collectif
  créé ; création jamais rejouée après une réponse perdue.
- `nextcloud_get_collective_page_url(collective, page_path="", page_id=0)` : adresse
  d'un collectif ou d'une page, calculée comme l'application (slug et id, ou titre et
  `fileId` pour un collectif ancien), à partir du chemin WebDAV, d'un chemin relatif
  avec ou sans `.md`, ou de l'id.
- Messages d'erreur : le motif d'une enveloppe OCS v2 (`ocs.meta.message`) est extrait
  au lieu du dictionnaire brut.

## 1.5.2 - 2026-11-11

Défauts constatés le 10/11/2026 en classant une attestation reçue par mail.

- `nextcloud_upload_file(local_path=...)` cherche le fichier sous la racine d'envoi
  `NEXTCLOUD_UPLOAD_DIR`, puis sous la racine de téléchargement `NEXTCLOUD_DOWNLOAD_DIR`.
  Avec la racine d'envoi réglée sur le dossier synchronisé, une pièce jointe enregistrée
  par un connecteur mail ne pouvait partir qu'en base64. Même confinement sur chaque
  racine ; `NEXTCLOUD_SAVE_DIRS` reste hors lecture. La réponse ajoute `local_root`, un
  refus ajoute `upload_roots` (`upload_root` et `upload_root_configured` conservés).
- `nextcloud_search(path=...)` enchaîne les pages serveur jusqu'à remplir une page
  filtrée, épuiser les résultats ou lire 8 pages. Nouveaux champs `pages_scanned` et,
  avec un filtre, `conclusive` et `warning` : un zéro non concluant n'est plus muet.
  Sans filtre, une seule page, comme avant. Schémas d'entrée inchangés.

## 1.5.1 - 2026-11-06

- Recette réelle de la 1.5.0 : Claude Desktop transmet `${user_config.x}` tel quel
  quand un réglage optionnel sans valeur par défaut n'est pas renseigné. Le texte
  devenait la racine de téléchargement, relative au répertoire du processus.
- Les quatre réglages optionnels concernés portent `"default": ""`.
- Un dossier configuré relatif ou resté en gabarit est ignoré, avec un avertissement
  au journal. Un plafond non numérique reprend sa valeur par défaut au lieu de faire
  échouer l'import du serveur.

## 1.5.0 - 2026-11-05

- `nextcloud_download_file` lit en flux. Après une coupure, il reprend par une plage
  à l'octet atteint, sans attendre tant que les requêtes apportent des octets, puis
  tente un GET sans `Range` si plus rien n'avance.
- Un fichier lu en entier est comparé au `Content-Length`, au `Content-Range` et au
  `getcontentlength` WebDAV (`size_checks`, `size_verified`). Un fichier incomplet
  rend une erreur avec `incomplete`, `bytes_received`, `expected_size`, `last_error`.
  Rien n'est écrit, et un fichier existant reste intact.
- `Accept-Encoding: identity` : plages et tailles portent sur le fichier lui-même.
- `save_path` accepte un chemin absolu ou en `~` sous la racine de téléchargement et
  sous les dossiers de `NEXTCLOUD_SAVE_DIRS` (réglage `nextcloud_save_dirs`). Un
  dossier reprend le nom du fichier distant. Les refus rendent `allowed_roots`.
- La cible est jugée avant le réseau. Un fichier au-delà du plafond est refusé dès
  les en-têtes. Un `Range` ignoré ne rend plus le début du fichier pour un `offset`.
- Champs ajoutés seulement : aucun champ existant renommé, schéma d'entrée inchangé.

## 1.4.1 - 2026-10-17

- Reprise de 183a2a0 : les refus de lecture d'un fichier local rendent la racine
  résolue (`upload_root`) et la racine configurée (`upload_root_configured`).
- La description précise que le chemin est local au poste exécutant le connecteur.
- Les protections de chemins et les règles de transport de main sont conservées.
