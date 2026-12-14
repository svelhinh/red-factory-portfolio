# Lanceur QA guidé — opérateur (Step 11CG)

Ce document décrit comment lancer la **console QA guidée** pour le profil `python_stdlib_v1` sans écrire de commandes Python dans un REPL.

## Prérequis

1. Un **workspace matérialisé** contenant le code généré (ex. `tasks.py` à la racine).
2. Un **descripteur d'actions** `guided_qa_action_descriptor.v1` lié à l'artefact (`artifact_storage_id` + `patch_sha256`).
3. Pour enregistrer les verdicts dans Red Factory : une session **`feature-qa prepare`** sur le **même** artefact et plan QA (utiliser une session de démonstration pour les essais — ne pas altérer une session historique finalisée).

## Démonstration Task Manager (artefact 11CF)

Workspace de référence (livraison locale) :

` .factory/runtime/feature-deliveries/3092f37f4fc2ff2e133094566c126134798bba51c0f60b8754560f6e751d189a/worktree`

Descripteur de démonstration :

`.factory/tests/fixtures/guided_qa_taskmanager_descriptor.json`

### Windows (recommandé)

```bat
.factory\scripts\run_guided_qa_taskmanager_demo.cmd
```

Le script utilise `--no-native-qa` pour ne **pas** écrire dans `human-qa-sessions` de l'artefact Task Manager historique.

### Ligne de commande Factory

Depuis la racine du dépôt `red-factory` :

```bash
python .factory/scripts/factory.py feature-qa launch-guided \
  --workspace ".factory/runtime/feature-deliveries/3092f37f4fc2ff2e133094566c126134798bba51c0f60b8754560f6e751d189a/worktree" \
  --descriptor ".factory/tests/fixtures/guided_qa_taskmanager_descriptor.json" \
  --no-native-qa \
  714287c1a55ecd42633f66902c12544c38225ca93ca4259efa6ebbc66ce877fb
```

Avec enregistrement natif (session préparée au préalable) :

```bash
python .factory/scripts/factory.py feature-qa launch-guided \
  --workspace "<chemin-workspace-matérialisé>" \
  --descriptor "<chemin-descripteur.json>" \
  --operator-label "VotreNom" \
  714287c1a55ecd42633f66902c12544c38225ca93ca4259efa6ebbc66ce877fb
```

## Interface recommandée (Step 11CJ)

Double-clic Windows :

`.factory\scripts\run_guided_qa_web_taskmanager_demo.cmd`

Ouvre le **cockpit web** sur `127.0.0.1` (sans commande Python pour l'opérateur).

**Thème sombre par défaut** (Step 11CK) pour le confort visuel ; bouton « Thème clair / sombre » en en-tête, préférence mémorisée localement dans le navigateur.

Console texte (diagnostic) : `.factory\scripts\run_guided_qa_taskmanager_demo.cmd`

Évolution Flutter / Unity (non implémentée) : voir `.factory/docs/GUIDED_QA_COCKPIT_PLATFORMS_FR.md`.

## Déroulement opérateur (Step 11CH / 11CI)

1. Ouvrir un scénario : le lanceur affiche un **parcours guidé pas à pas** (étape courante N/M).
2. Chaque étape indique : quoi faire, **quelle action choisir**, **exemples de saisie**, **résultat attendu**, **comment vérifier**, **étape suivante**.
3. **Aucune exécution automatique** à l'ouverture du scénario — tapez `e` puis confirmez pour lancer l'étape.
4. Les **résultats observés** (réels) sont affichés séparément du **résultat attendu** (référence).
5. **PASS** refusé tant que les étapes obligatoires du parcours n'ont pas été exécutées ; **FAIL/BLOCKED** possibles après au moins une action.
6. Menu **libre** (`m`) et navigation entre scénarios sans verdict conservés.

## Comparaison avec le kit 11BQ

| Aspect | 11BQ (`qa_console.py`) | 11CG (lanceur guidé) |
|--------|------------------------|----------------------|
| Actions | Menu TaskStore codé en dur | Descripteur JSON réutilisable |
| Verdicts | Fichier `qa_results.json` local | `feature-qa record` / session native |
| Scénarios | Plan Markdown séparé | Liés par `scenario_id` au plan QA |
| Génération IA | Kit manuel de référence | Descripteur **encore manuel** pour chaque feature |

## Limitations V1

- Interactions **in-process** : profil **`python_stdlib_v1` uniquement** aujourd'hui ; Flutter / Unity nécessiteront des adaptateurs futurs (voir `GUIDED_QA_COCKPIT_PLATFORMS_FR.md`).
- Pas de sous-processus : **QA-TASKS-13** (unittest) reste **non guidé**.
- Préparation du descripteur d'actions **non générée** par le QA Planner.
- Pas de bac à sable OS : l'opérateur lance explicitement le processus sur sa machine.
