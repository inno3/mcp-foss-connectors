# Changelog Kanboard

## 0.19.2 (non publié, 30/11/2026)

- Documentation de `kanboard_get_board`, comportement inchangé. `is_active` veut dire
  « carte ouverte », pas « en cours » : une carte rangée en colonne de fin reste active
  tant qu'elle n'est pas fermée. Relevé du 30/11/2026 sur le projet 262 : 82 cartes
  actives dans les colonnes « ✅ Fait », dont la 7925, ouverte, sans date_completed.
- `tasks_per_column`, `task_count`, `total` et `shown` portent sur chaque cellule
  swimlane x colonne, pas sur la colonne du projet. Documenté plutôt que changé : c'est
  la forme du tableau Kanboard, et la réponse reste une liste de swimlanes.
- Tests : `tests/test_kanboard_board_perimetre.py`.

## 0.19.1 (01/11/2026)

- La complétude de `with_columns` exige la colonne et la swimlane. Une carte
  déjà pourvue de sa colonne peut donc compléter sa swimlane manquante ;
  `swimlane_resolved` annonce séparément cette résolution.
- Un tableau malformé conserve les cartes et les résultats des autres projets,
  avec la raison `invalid_board`. Les positions d'un tableau invalide sont ignorées.
- `columns_board_calls` compte les appels commencés, sans inclure les projets
  restés en attente lorsque le budget expire.

## 0.19.0 (01/11/2026)

- `kanboard_my_overdue` prend `with_columns` (faux par défaut) : colonne et
  swimlane sont résolues par un seul `getBoard` par projet concerné, et non un
  appel par tâche. Budget global de 20 secondes, au plus quatre tableaux à la fois.
  Un projet hors budget ou illisible donne un résultat partiel annoncé :
  `column_resolved` par carte, `columns_complete`, `columns_unresolved_tasks`,
  `columns_unresolved_projects`, `columns_board_calls`, `columns_budget_seconds`
  et `columns_elapsed_seconds`. Sans le paramètre, la réponse et le nombre d'appels
  ne changent pas.

## 0.18.0 (22/10/2026)

- `kanboard_move_task`, `kanboard_close_task` et `kanboard_open_task` relisent
  désormais la tâche après un succès de l'API, avec le même `as_user`, comme
  `kanboard_create_task`. Un déplacement ignoré ou une fermeture/réouverture
  sans effet sur l'état demandé sont signalés.
- Le contrat est additif : `success`, `task_id`, `moved_to`, `swimlane` et
  `action` gardent leur sens et leurs conditions de présence. `verified`
  confirme la colonne et le swimlane, ou le statut `is_active`, avec
  `verification_method` et l'état relu dans `post_state`. Un écart ajoute
  `mismatch` et `warning` ; une relecture impossible rend `verified=false`
  et un avertissement explicite. `success=true` seul reste la réponse de
  l'API, pas une preuve de l'état final.
- Les helpers de création sont réutilisés sans modification. Aucun rejeu
  d'écriture n'est ajouté ; les refus et erreurs d'écriture gardent leur
  contrat. L'assignation reste hors périmètre. Les 53 outils et leurs
  paramètres sont conservés ; la position dans la colonne n'est pas vérifiée.

## 0.17.3 (21/10/2026)

- La documentation de `modified_before` promettait de repérer les cartes sans
  « aucun signal ». Or Kanboard n'avance pas `date_modification` quand une
  carte est commentée, quand une sous-tâche ou un lien change, ni quand la carte
  est réordonnée dans sa colonne. Constaté sur l'instance le 29/09/2026 (cartes
  7970 et 8012) et confirmé dans la source de Kanboard. Une carte qui ne vit que
  par ses commentaires sortait dormante à tort.
- Les docstrings de `kanboard_list_tasks` et `kanboard_get_board`, le README et
  ce journal disent désormais ce qui fait avancer la date et ce qui ne la fait
  pas, et comment obtenir un critère qui compte les commentaires.
- Aucun changement de comportement : mêmes 53 outils, mêmes paramètres, mêmes
  données rendues.

## 0.17.2 — 17/10/2026

### Complément du lot K2

- `kanboard_who_am_i` conserve `identity_verified=false` lorsque `getMe`
  primary ne permet pas de vérifier le compte, même si l'annuaire résout son ID.
- Un login rendu par `getMe` différent du login configuré provoque un refus
  d'identité avant écriture, y compris pour primary et lors de sa sonde avant
  une écriture agent. Un `getMe` primary indisponible reste toléré ; la garde
  agent exige toujours une identité vérifiée et ne se replie jamais sur primary.
- Contrats des commentaires renforcés : `author_read_error` conserve la cause
  d'une relecture échouée ou indique un auteur absent/illisible ;
  `author_mismatch` accompagne l'auteur relu lorsqu'il diffère de l'identité
  vérifiée. La création réussie n'est pas rejouée et aucun auteur n'est inventé.
- Sans identité primary vérifiée, les créations omettent `creator_id` et
  `user_id` pour laisser Kanboard attribuer l'auteur. Aucun zéro ni ID issu du
  cache de résolution ou fourni à `kb_call` n'est envoyé comme auteur supposé.
  Un auteur relu à zéro ne devient pas une preuve d'identité. Pour une identité
  vérifiée, l'ID prouvé reste imposé sur les créations primary et agent.

### Lot K

- Tableau : filtre `status` facultatif, actif par défaut ; les comptes et la
  troncature suivent le périmètre filtré.
- Dates de création et de modification dans les tableaux et résumés ; filtre
  `modified_before` facultatif dans la liste des tâches.
- Entités HTML décodées une fois dans les textes lus et les noms mis en cache.
- Les 53 outils et tous leurs paramètres antérieurs sont conservés.

Les détails de lecture figurent dans le [README](README.md). La provenance et
les validations sont consignées dans [la reprise](../docs/REPRISE.md).
