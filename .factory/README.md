# Red Factory

Usine logicielle expérimentale multi-agents : des agents IA prennent en charge le cycle de vie du logiciel, avec intervention humaine limitée (QA humaine, secrets, configuration externe, décisions produit ambiguës).

## Architecture (cœur vs domaines)

Red Factory sépare le **cœur** (workflow, contrats, orchestration déterministe, Git/GitHub, portes humaines, agrégation sécurité) des **équipes de domaine** qui portent les spécialisations technologiques.

```text
Red Factory
│
├── Core
│   ├── workflow / machine d’états
│   ├── contrats (schemas)
│   ├── primitives d’orchestration (à venir)
│   ├── Git / GitHub
│   ├── portes humaines
│   └── politique ressources / sécurité
│
├── Rôles partagés (cross-domaine)
│   ├── Product, Designer, Reviewer, …
│   └── définis dans roles.yaml + agents/
│
└── Équipes de domaine (M0)
    └── Mobile → technologie Flutter
```

**Concepts distincts** (ne pas les confondre) : *domaine* (surface produit), *équipe* (profil de capacités, pas un agent en cours d’exécution), *technologie* (stack d’implémentation), *rôle stable* (configuration persistante), *instance worker* (exécution temporaire d’un rôle).

| M0 | Valeur |
|----|--------|
| Domaine pris en charge | `mobile` |
| Technologie prise en charge | `flutter` |
| Profil de capacité | `capabilities.profiles` dans `config.yaml` (`mobile` + `flutter` → équipe `mobile`) |
| Rôles stables | `roles.yaml` (rôles partagés + `flutter_developer` spécialisé mobile/flutter) |

> Web, backend, jeu, desktop et autres domaines sont des **extensions futures**, pas des capacités disponibles aujourd’hui.

**Profils de technologie** : le routage `domain` + `technology` est **data-driven** (`factory_core.capabilities.resolve_product_capability`) — ajouter un futur couple Web/Next.js signifie enregistrer un profil et des rôles/adaptateurs dédiés, sans réécrire la machine d’états.

**Cibles produit** : un produit pourra déclarer **plusieurs** cibles (`factory_core.product_targets`); M0 ne résout que `mobile` + `flutter`.

**Rôle stable → instance worker → exécution worker → bail d’espace → backend d’exécution** :

```text
StableRole (roles.yaml + agents/)
    ↓
WorkerInstance (instance_id, role_id — autorité via le rôle)
    ↓
WorkerExecution (contrats worker-execution-request / worker-execution-result)
    ↓
WorkspaceLease (propriété exclusive d’un worktree Git dédié)
    ↓
ExecutionBackend (exécution provider-indépendante dans le workspace alloué)
```

> Les workers en écriture n’opèrent **jamais** dans le checkout principal du dépôt Red Factory.

> Red Factory **détient** l’allocation `WorkspaceLease` / worktree. Un backend Cursor doit cibler `WorkspaceLease.workspace_path` (`--workspace`) et **ne doit pas** invoquer la création de worktree gérée par Cursor (`--worktree`).

**ExecutionBackend (M0 — infrastructure)** : contrat Core dans `factory_core/execution_backend.py`.

| Backend | Rôle M0 |
|---------|---------|
| **`cursor_cli_local`** | Diagnostic CLI local (version, auth, découverte modèles, sonde read-only `backend-probe cursor_cli_local`) |
| **`cursor_sdk_local`** | Candidat **production** pour workers locaux en écriture (`factory_core/cursor_sdk_local.py`) |

Sonde SDK sans invocation modèle : `backend-probe cursor_sdk_local`.

**WorkerExecutionDispatcher (M0 — orchestration)** : `factory_core/worker_execution_dispatcher.py` enchaîne les composants autoritaires existants sans devenir une source d’autorité.

```text
WorkerExecution
→ résolution WorkerInstance + StableRole
→ autorisation
→ politique backend (data-driven)
→ sonde readiness backend
→ EffectiveExecutionPermissions
→ WorkspaceLease
→ rendu prompt (execution_prompt.py)
→ ExecutionBackend (une invocation, pas de retry/fallback)
→ vérification déterministe (ExecutionVerifier)
→ libération WorkspaceLease
→ WorkerExecutionResult
```

**WorkerExecutionFanoutCoordinator (M0 Step 11F)** : `factory_core/worker_execution_fanout.py` exécute un lot d’exécutions **indépendantes** avec concurrence bornée (process-local) et jointure déterministe.

```text
WorkerExecution batch
→ FanoutCoordinator (préflight lot, limite de concurrence)
→ WorkerExecutionDispatcher × N (une invocation par requête)
→ jointure
→ WorkerExecutionBatchOutcome (ordre = ordre d’entrée)
```

> Le fan-out **n’accorde pas** l’autorité : chaque `WorkerExecution` est autorisée et dispatchée via le dispatcher mono-exécution existant.

> M0 fan-out : exécutions **indépendantes** uniquement — pas de DAG, dépendances, annulation ni retry de lot.

Limite M0 : `worker_execution.max_parallel_workers` dans `config.yaml` (**2** par défaut M0). S’applique au coordinateur fan-out **dans le processus** d’orchestration Red Factory ; la propriété d’espace reste protégée par `WorkspaceLease` (pas de quota global multi-processus à ce stade).

**WorkerExecutionPlan (M0 Step 11H)** : `factory_core/worker_execution_plan.py` + `worker_execution_plan_scheduler.py` exécutent un graphe **statique** de `WorkerExecutionRequest` avec arêtes de dépendance explicites (`depends_on` = `execution_id`).

```text
WorkerExecutionPlan (préflight DAG complet)
→ vagues déterministes de nœuds prêts (ordre = ordre du plan)
→ dispatch_worker_execution_batch (concurrence bornée existante)
→ jointure de vague → propagation échec / dependency_blocked
→ WorkerExecutionPlanOutcome (entrées ordonnées)
```

> Step 11H ne planifie qu’un graphe **pré-existant et statique**. Aucun LLM ne crée ni ne modifie le graphe.

**PlanAdmission (M0 Step 11I)** : `factory_core/worker_execution_plan_proposal.py` + `worker_execution_plan_admission.py` — frontière d’autorité entre proposition planner **non fiable** et `WorkerExecutionPlan` **autoritaire**.

```text
PlanningRequest (orchestration)
→ WorkerExecutionPlanProposal (données non fiables)
→ parsing strict + préflight DAG
→ PlanAdmission déterministe
→ WorkerExecutionPlan (Step 11H, sans exécution dans 11I)
```

> La sortie planner **n’est jamais** une autorité d’exécution.

> Les identifiants d’exécution, les `WorkerInstance`, le choix de backend, l’autorité workspace et les permissions runtime sont **contrôlés par Red Factory**, pas par la sortie planner.

> L’admission est **atomique** : un nœud invalide rejette la proposition complète (aucun plan partiel).

**PlannerBackend (M0 Step 11J)** : `factory_core/planner_prompt.py`, `planner_backend.py`, `cursor_sdk_planner.py`, `worker_execution_planner.py` — intégration provider **sans exécution**.

```text
PlanningRequest
→ rendu déterministe du prompt planner
→ PlannerBackend (M0 : cursor_sdk_planner)
→ proposition brute non fiable (texte JSON)
→ parsing strict (parse_worker_execution_plan_proposal)
→ PlanAdmission déterministe (Step 11I)
→ WorkerExecutionPlan autoritaire (non exécuté ici)
```

> `PlannerBackend` peut **proposer** du travail mais **ne peut pas** autoriser l’exécution.

> La planification et l’exécution sont des **phases séparées** (`plan_feature` n’appelle ni scheduler, ni dispatcher, ni `WorkspaceLease`).

> Un succès provider/modèle **n’implique pas** l’admission de la proposition (parsing + admission restent la frontière d’autorité).

> Step 11J : **zéro** appel modèle planner réel en tests (fakes/mocks uniquement) ; sonde planner réelle = étape suivante.

**FeatureRun (M0 Step 11L)** : `factory_core/feature_run.py` compose planification et exécution **sans dupliquer** la logique planner ni scheduler.

```text
FeatureRunRequest (référence PlanningRequest)
→ plan_feature (Step 11J)
→ PlanAdmission → WorkerExecutionPlan autoritaire
→ execute_worker_execution_plan (Step 11H)
→ intégration finale déterministe (Step 11O)
→ FeatureResultArtifact (patch cumulatif runtime)
→ FeatureRunOutcome (planning + exécution + intégration)
```

> La planification et l’exécution sont désormais **composables** via l’orchestration FeatureRun ; Step 11L est validé **uniquement avec fakes** et ne réalise pas d’exécution feature bout-en-bout réelle.

> Un échec d’exécution **ne déclenche pas** de re-planification automatique (un run = une tentative planner + une exécution du plan admis).

> Le graphe admis reste **statique** pour le run (pas de mutation dynamique du DAG par les workers).

> Un succès d’exécution **n’est pas** un succès feature final : l’intégration combine **tous** les `WorkspaceDeltaArtifact` autoritaires en ordre topologique plan complet (tie-break = ordre d’entrée du plan), détecte les conflits entre branches indépendantes (échec fermé, `failure_phase = integration`), et publie un `FeatureResultArtifact` **content-addressé** (`sha256(feature-result + repository_identity + planning_id + baseline_revision + patch_sha256)`) sous `.factory/runtime/feature-results/` — `manifest.json` = marqueur de publication complète ; échec d’intégration courant **ne réexpose pas** un résultat historique ; **sans** commit ni application automatique au checkout principal.

**Final feature integration (M0 Step 11O / 11O.1)** : `factory_core/feature_integration.py` — après exécution **entièrement** réussie, applique séquentiellement chaque delta worker vérifié dans un worktree d’intégration **éphémère unique par invocation** (baseline figée), capture un `feature.patch` cumulatif, publie sous verrou filesystem par `feature_result_storage_id` (staging privé → promotion atomique, `manifest.json` en dernier), vérifie, puis retourne le `FeatureResultArtifact` courant uniquement (réutilisation déterministe si résultat identique déjà publié).

> Artefact worker absent pour un nœud réussi = échec d’intégration ; delta vide explicite (patch vide) ≠ absence.

> Step 11O validé avec **dépôts Git temporaires et fakes uniquement** — zéro appel planner/worker réel.

**Revue humaine explicite (M0 Step 11Q)** : `factory_core/feature_review.py` — couche **read-only** après un `FeatureResultArtifact` publié et vérifié (réutilise le chargeur Step 11O : manifest + patch + SHA-256 + identité cible + baseline figée + `source_execution_ids`). Aucune application au checkout principal, aucun commit, aucun déploiement.

```text
succès technique FeatureRun (all_succeeded)
→ FeatureResultArtifact vérifié (content-addressed)
→ FeatureReviewPackage (lecture seule)
→ décision humaine explicite approve/reject
→ FeatureReviewDecision (preuve immuable liée au review_subject_id)
→ application contrôlée (hors périmètre M0)
```

> `review_subject_id = sha256(UTF-8 JSON canonique trié : domaine `feature-review-subject`, `target_repository_identity`, `planning_id`, `baseline_revision`, `patch_sha256`, `source_execution_ids` ordonnés)` — sérialisation non ambiguë (pas de concaténation brute de champs à longueur variable) ; **pas** un simple `planning_id` ni un nom de feature.

> Le résumé fichiers du package de revue dérive uniquement des en-têtes `---` / `+++` du patch vérifié (ajout / suppression / modification) ; les renommages Git sans en-tête `rename` explicite apparaissent comme modification, pas comme opération « rename » distincte.

> L’approbation n’est **jamais** inférée du texte modèle, du succès worker, des tests, ni de l’existence du manifest ; seule une action locale explicite (`record_feature_review_decision` / CLI) compte.

> L’approbation est liée à **un** artefact final exact ; un nouveau run avec le même `planning_id` mais un patch différent = sujet de revue distinct.

> **Approbation seule ne modifie pas le code source** (`git apply` / commit / merge / push interdits dans cette étape).

> Un rejet **ne supprime pas** l’historique d’exécution (artefact final, deltas workers, diagnostics).

> Authentification d’identité humaine : hors périmètre M0 (`reviewer_label` optionnel, non cryptographique).

> Si le dépôt cible a avancé depuis la baseline figée : l’artefact reste **historiquement valide** pour inspection, mais l’**approbation pour application courante** échoue fermé (pas de rebase automatique).

> Step 11Q ne complète pas le workflow produit `HUMAN_QA` / release — seulement la frontière « résultat technique → décision de revue sur l’artefact final ».

Exemple CLI (depuis `.factory/scripts/factory.py`) :

```bash
python factory.py feature-review show <artifact-storage-id> --target-repository-root /path/to/target
python factory.py feature-review diff <artifact-storage-id>
python factory.py feature-review diff <artifact-storage-id> --full
python factory.py feature-review decide <artifact-storage-id> --approve --confirm-sha256 <hash> --target-repository-root /path/to/target
python factory.py feature-review decide <artifact-storage-id> --reject --confirm-sha256 <hash>
```

**Livraison contrôlée (M0 Step 11R)** : `factory_core/feature_delivery.py` — après une décision **`approved`** liée à l’artefact exact (Step 11Q), staging **explicite** du patch vérifié dans un worktree Git **isolé** du dépôt cible (sous `.factory/runtime/feature-deliveries/<delivery_id>/worktree/`). Le checkout **principal** du dépôt cible reste **inchangé** ; pas de commit, merge, cherry-pick ni push ; pas de déploiement automatique.

```text
FeatureResultArtifact
→ revue humaine (11Q)
→ décision approved
→ staging explicite (confirm_delivery + confirm_sha256)
→ worktree de livraison vérifié
→ inspection ou discard contrôlé
→ intégration branche principale (futur)
```

> Pending / rejected : **aucun** staging, worktree ni reçu de livraison.

> L’approbation est liée au `review_subject_id` et au contenu exact du patch ; la dérive de baseline (`HEAD` ≠ `baseline_revision`) bloque la livraison.

> Le reçu (`FeatureDeliveryReceipt`) atteste le staging réussi dans le worktree dédié, **pas** une modification de la branche principale.

> `discard` refuse si le worktree a été modifié après staging (pas de `reset --hard` / `clean -fdx` pour masquer des changements).

Exemple CLI :

```bash
python factory.py feature-delivery stage --artifact-id <64-hex-storage-id> --target-repository-root /path/to/target --confirm-sha256 <hash>
python factory.py feature-delivery show <delivery-id>
python factory.py feature-delivery discard <delivery-id> --target-repository-root /path/to/target --confirm-discard
```

**Commit branche feature explicite (M0 Step 11S)** : `factory_core/feature_branch.py` — après un `FeatureDeliveryReceipt` **actif et intact** (Step 11R), création **locale** d’une branche feature dédiée et d’un **commit Git unique** contenant exactement l’arbre `post_delivery_tree` approuvé. Autorisation **séparée** de l’approbation 11Q et du staging 11R (`--confirm-create-commit` + `--confirm-sha256`). Le checkout **principal** et le worktree de livraison d’origine restent **inchangés** ; pas de push, merge, cherry-pick ni intégration `main`.

```text
FeatureResultArtifact
→ approbation explicite (11Q)
→ livraison staging approuvée (11R)
→ commit branche feature explicite (11S)
→ reçu de branche vérifié (FeatureBranchReceipt)
→ politique future PR / merge / release
```

> La branche feature est **locale** ; `main` du dépôt cible n’est pas modifiée.

> L’approbation de revue **ne suffit pas** pour committer ; le staging de livraison **ne commit pas** non plus.

> Un commit sur branche feature **n’implique pas** la complétion `HUMAN_QA` produit ni une release.

> Livraison sans changements (patch vide, arbre inchangé) : `no_changes_to_commit` — pas de branche ni de reçu.

> **Isolation Git (Step 11S.1)** : les opérations contrôlées (`worktree add`, `add`, `write-tree`, `commit`) utilisent un répertoire de hooks vide de confiance sous `.factory/runtime/trusted-empty-git-hooks/` via `core.hooksPath` (sans modifier la config globale ni celle du dépôt cible). Le commit désactive aussi la signature implicite (`commit.gpgsign=false`, `--no-gpg-sign`) en plus de `--no-verify`. `--no-verify` seul ne suffit pas (`prepare-commit-msg`, `post-commit`, `post-checkout`).

> **Exécution Git externe (Step 11S.2)** : avant un commit branche feature, le dépôt cible est refusé s’il définit des filtres Git exécutables (`filter.*.clean/smudge/process`, attributs `filter=` dans `.gitattributes`) ou `core.fsmonitor`. Les snapshots d’arbre alternatifs du chemin 11S réutilisent la même config commande-scopée (`core.hooksPath` vide + `core.fsmonitor` désactivé). Pas de support M0 pour filtres personnalisés arbitraires.

Exemple CLI :

```bash
python factory.py feature-branch preview --delivery-id <delivery-id> --target-repository-root /path/to/target
python factory.py feature-branch create --delivery-id <delivery-id> --target-repository-root /path/to/target --confirm-sha256 <hash> --confirm-create-commit
python factory.py feature-branch show <feature-branch-id> --target-repository-root /path/to/target
```

**Publication branche feature explicite (M0 Step 11T)** : `factory_core/feature_publication.py` — après un `FeatureBranchReceipt` vérifié (Step 11S), publication **optionnelle** d’**exactement** le commit enregistré vers **exactement** une branche distante `factory/feature/…` sur le remote `origin`, avec confirmation humaine **distincte** du commit local (`--confirm-push`, `--confirm-commit-sha`, `--confirm-remote-url`). Jamais automatique ; pas de PR, merge, release ni déploiement.

```text
FeatureResultArtifact
→ approbation explicite (11Q)
→ livraison staging approuvée (11R)
→ commit branche feature explicite (11S)
→ confirmation publication séparée (11T)
→ branche feature distante vérifiée
→ FeaturePublicationReceipt
→ workflow futur PR / merge
```

> Seul le commit SHA exact du reçu de branche peut être publié ; la branche locale doit encore pointer sur ce commit au moment du push.

> L’URL de destination effective (`git remote get-url --push origin`) doit être confirmée explicitement ; M0 n’accepte en production que des URLs HTTPS canoniques `https://github.com/<owner>/<repo>.git` (pas de SSH, `git://`, `ext::`, credentials embarqués, ni règles `url.*.insteadOf` / `pushInsteadOf`).

> Politique **create-only** : si la ref distante existe déjà (y compris sur un ancêtre fast-forwardable), la publication est refusée — pas de `--force`, pas d’écrasement.

> `main`, le checkout principal et le worktree de livraison restent inchangés ; la publication ne complète pas `HUMAN_QA`.

> Reçus sous `.factory/runtime/feature-publications/<publication-id>/receipt.json` (preuve post-vérification `ls-remote`, pas approbation de merge).

> **Transport M0 (Step 11T.1)** : le push et la vérification utilisent l’URL effective **épinglée** (`git push --no-follow-tags <url> …`), pas seulement l’alias `origin`. La destination est résolue, confirmée, puis **revalidée** immédiatement avant mutation. Config refusée ou neutralisée : `url.*.insteadOf` / `pushInsteadOf`, `remote.origin.mirror`, `remote.origin.push`, `push.pushOption`, `push.followTags` (via `--no-follow-tags`), redirections HTTP (`http.followRedirects=false`). En mode d’authentification par défaut (`none`), `credential.helper` hérité est vidé sur les sous-processus de publication et `GIT_ASKPASS` est refusé.

> **Authentification HTTPS de confiance (M0 Step 11V)** : mode optionnel `--auth-mode github-gcm` (défaut : `none`). Red Factory **n’accepte, ne stocke ni n’expose** de jetons GitHub : les identifiants sont demandés uniquement à un **Git Credential Manager** installé localement sous Program Files (Windows M0), sélectionné explicitement par l’opérateur. La config `credential.helper` héritée est effacée puis remplacée **uniquement** sur les commandes Git de publication (préflight `ls-remote`, push create-only, vérification post-push). `GIT_TERMINAL_PROMPT=0` et `GCM_INTERACTIVE=never` : pas d’invite terminal ni de navigateur OAuth pendant l’automatisation — les identifiants doivent être **préconfigurés** hors Red Factory. L’authentification n’a lieu **qu’après** toutes les confirmations Step 11T (`--confirm-push`, SHA, URL distante, reçu de branche valide) ; `preview` / `show` restent sans GCM. Les helpers hérités arbitraires, chemins générés par le modèle et PAT en ligne de commande restent interdits. **La publication réelle vers un dépôt GitHub privé authentifié n’a pas été validée end-to-end dans la CI** (régression synthétique du protocole credential + publication locale `file://` uniquement).

Exemple CLI :

```bash
python factory.py feature-publication preview --feature-branch-id <id> --target-repository-root /path/to/target --remote origin
python factory.py feature-publication push --feature-branch-id <id> --target-repository-root /path/to/target --remote origin --confirm-remote-url <url-effective> --confirm-commit-sha <sha> --confirm-push
python factory.py feature-publication push --feature-branch-id <id> --target-repository-root /path/to/target --remote origin --auth-mode github-gcm --confirm-remote-url <url-effective> --confirm-commit-sha <sha> --confirm-push
python factory.py feature-publication show <publication-id> --target-repository-root /path/to/target
```

Diagnostic identifiants indisponibles : vérifier que GCM est installé avec Git pour Windows, qu’une connexion GitHub a été effectuée **manuellement** (`git credential-manager` / `gh auth login` hors publication), puis relancer avec `--auth-mode github-gcm` ; les messages d’échec Red Factory ne contiennent pas de secrets.

**Provisionnement autonome de dépôt GitHub (M0 Step 11W)** : `factory_core/repository_provisioning.py` — pour une **identité de projet de confiance** (clé opérateur / workflow, distincte des IDs FeatureRun, WorkerExecution ou planner), Red Factory peut **créer automatiquement un dépôt GitHub privé** lorsque la politique locale `github_repository_provisioning` est explicitement activée avec un **owner autorisé**. L’autorisation est **permanente via la config** (pas une approbation par dépôt, pas du texte Planner/Worker).

```text
NewProjectRequest (futur, de confiance)
→ github_repository_provisioning (config factory)
→ identité projet stable (trusted_project_key → trusted_project_id)
→ nom de dépôt déterministe (prefix + empreinte, règles GitHub)
→ vérification gh API (owner exact, private, métadonnées)
→ RepositoryProvisioningReceipt
→ bootstrap local Git + ExecutionTarget (Step 11X)
→ (futur) NewProjectRequest orchestration + FeatureRun
```

> **Désactivé par défaut** (`enabled: false`, `owner: null`). M0 : **visibilité private uniquement**, **un dépôt par identité projet**, pas de suppression, pas de bascule org/public implicite, pas d’écrasement d’un dépôt existant sans reçu factory valide.

> **Owner** : seul le login GitHub configuré est autorisé ; pas de repli automatique vers une organisation ou un compte déduit.

> **Authentification** : création de dépôt = **API GitHub via `gh`** (`gh auth login` préconfiguré, non interactif côté factory). **Distinct de GCM** : Git Credential Manager authentifie le **transport Git** (clone/push HTTPS) pour la publication Step 11T ; il ne suffit pas pour prouver que `gh` peut appeler `repo create`. Red Factory ne gère aucun jeton, fichier PAT ni argument secret.

> **Exécutable `gh` de confiance (Step 11W.1)** : le provider production résout un **`gh.exe` canonique sous Program Files** (GitHub CLI ou Git for Windows), rejette les binaires dans répertoires temporaires/worker, les jonctions/symlinks non sûrs, et n’invoque jamais `gh` via un shell. Ce n’est pas une vérification éditeur cryptographique. Sous-processus bornés (`GH_HOST=github.com`, invites désactivées, timeout).

> **Absence vs échec API** : seul un **404 non ambigu** via `gh api repos/{owner}/{repo}` autorise une création ; auth, réseau, permissions ou autres codes d’erreur bloquent le provisionnement (`provisioning_repository_lookup_failed`).

> **Collision** : dépôt distant du même nom **sans** reçu factory valide → échec fermé (pas d’adoption). Reçu existant pour le même projet → idempotence après re-vérification distante.

> **Échec partiel** : si le dépôt distant est créé mais la publication du reçu local échoue, la factory **ne revendique pas** un provisionnement réussi, **ne recrée pas** un second dépôt, et signale qu’un dépôt distant peut exister sans preuve locale (récupération contrôlée : milestone futur).

> **Reçus** : `.factory/runtime/repository-provisions/<trusted_project_id>/receipt.json` (publication exclusive, sans secrets).

> **Dépôt vide vs ExecutionTarget** : un dépôt GitHub vide n’a pas de `baseline_revision` ; le provisionnement s’arrête au reçu. Le bootstrap local (Step 11X) crée le dépôt Git local, le commit racine et le handoff `ExecutionTarget` sans contact réseau.

**Bootstrap local de projet (M0 Step 11X)** : `factory_core/repository_bootstrap.py` — à partir d’un `RepositoryProvisioningReceipt` vérifié (Step 11W, preuve immuable, sans nouvel appel GitHub), initialise un dépôt Git local sous une racine `local_project_bootstrap.projects_root` configurée une fois dans la factory (hors checkout Red Factory).

```text
trusted_project_key → trusted_project_id
→ RepositoryProvisioningReceipt (runtime, déjà vérifié)
→ local_project_bootstrap (config factory, projects_root persistant)
→ répertoire projet déterministe (rfp-<empreinte>)
→ workspace de staging privé sous `projects_root/.rf-bootstrap-staging/` (même volume, chemins courts Windows)
→ promotion atomique no-clobber vers le slot final (`RENAME_NOREPLACE` / `MoveFileW` sans remplacement ; échec fermé si volume différent — pas de copie)
→ scaffold minimal (README.md, .gitignore)
→ git init (template vide, hooks vides, pas de push)
→ commit racine « chore: initialize Red Factory project »
→ origin = URL HTTPS du reçu 11W (sans push)
→ RepositoryBootstrapReceipt
→ resolve_bootstrapped_execution_target → FeatureRun / WorkspaceLease
```

> **Désactivé par défaut** (`local_project_bootstrap.enabled: false`, `projects_root: null`). Pas de sélection de répertoire par le planner/worker.

> **Reçus** : `.factory/runtime/repository-bootstraps/<trusted_project_id>/receipt.json` (publication exclusive).

**Publication initiale de baseline (M0 Step 11Y)** : `factory_core/repository_baseline_publication.py` — à partir d’un `RepositoryBootstrapReceipt` vérifié (Step 11X) et d’un `RepositoryProvisioningReceipt` compatible (Step 11W), publie **une seule fois** le commit racine bootstrap sur `refs/heads/main` du dépôt GitHub privé provisionné (create-only, sans écraser `main` existant).

```
trusted project identity
→ provisioning + bootstrap receipts
→ repository_baseline_publication (policy factory, désactivée par défaut)
→ préflight remote vide (refs heads/tags)
→ push SHA bootstrap → refs/heads/main (force-with-lease nonexistence)
→ vérification remote SHA/tree
→ receipt immuable
```

> **Autorisation permanente** : `repository_baseline_publication.enabled: false` par défaut ; pas de confirmation humaine par projet lorsque la policy est activée par l’opérateur (pas de publication feature / FeatureRun).

> **Reçus** : `.factory/runtime/repository-baseline-publications/<trusted_project_id>/receipt.json`.

> **CI** : transport `TEST_LOCAL_BARE` + remote `file://` injecté en tests uniquement ; pas de push GitHub réel.

```bash
python factory.py repository-baseline preview --trusted-project-key <clé-projet-de-confiance>
python factory.py repository-baseline publish --trusted-project-key <clé-projet-de-confiance>
python factory.py repository-baseline show --trusted-project-key <clé-projet-de-confiance>
```

**Orchestration new-project de confiance (M0 Step 11Z)** : `factory_core/new_project.py` — enchaîne **sans réimplémenter** les Steps 11W, 11X et 11Y : une seule requête de confiance (`trusted_project_key` + config factory) peut provisionner le dépôt GitHub privé, initialiser le projet Git local, publier le commit racine sur `main`, puis publier un `NewProjectResult` immuable et résoudre un `ExecutionTarget` prêt pour FeatureRun.

```text
NewProjectRequest (clé de confiance)
→ validation identité + trois policies permanentes activées
→ verrou orchestration par projet
→ provision_repository (11W) → bootstrap_repository (11X) → publish_repository_baseline (11Y)
→ vérification locale + remote + ExecutionTarget
→ NewProjectResult (.factory/runtime/new-project-results/<trusted_project_id>/result.json)
```

> **Autorisation** : les trois policies (`github_repository_provisioning`, `local_project_bootstrap`, `repository_baseline_publication`) restent **désactivées par défaut** ; l’orchestrateur ne les active jamais silencieusement. Une fois configurées par l’opérateur, une requête de confiance peut enchaîner les étapes sans trois approbations séparées.

> **Requête de confiance** : pas de surcharge owner GitHub, URL, chemin local, refspec, SHA initial ou flags d’autorisation arbitraires — uniquement la clé de projet (et métadonnée d’affichage bornée optionnelle). `TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG` marque l’intention côté appelant (CLI opérateur / automation de confiance) ; la frontière réelle repose sur `config.yaml`, les entry points factory et les validations déterministes des étapes — pas sur l’enum seul.

> **Transport / provider** : le CLI `new-project create` appelle `create_new_project` sans hooks internes (transport HTTPS production, `gh` CLI). Les fakes et `TEST_LOCAL_BARE` exigent `allow_internal_test_hooks=True` (réservé aux tests unitaires).

> **Validé offline (CI)** : provisionnement privé simulé, bootstrap Git local, publication baseline vers remote bare local, orchestration single-request, `ExecutionTarget` vérifié.

> **Pas encore validé en live** : `gh repo create` sur le compte opérateur, push baseline HTTPS via GCM, chaîne distante bout-en-bout avec identifiants réels.

> **Non implémenté** : interprétation langage naturel, génération Flutter applicative, FeatureRun automatique après new-project, réparation d’une publication baseline ambiguë sans reçu (`new_project_incomplete_state` = échec fermé ; intervention manuelle avant déploiement live).

> **CI** : chaîne complète validée avec `FakeGitHubRepositoryProvider`, bootstrap 11X réel, remote bare `file://` via `TEST_LOCAL_BARE` injecté **uniquement en tests** (pas exposé au CLI production).

```bash
python factory.py new-project preview --trusted-project-key <clé-projet-de-confiance>
python factory.py new-project create --trusted-project-key <clé-projet-de-confiance>
python factory.py new-project show --trusted-project-key <clé-projet-de-confiance>
```

> **Idempotence / concurrence** : verrou filesystem par projet ; second bootstrap vérifie le reçu et l’état Git sans réécrire un projet développé.

> **CI** : fakes et dépôts Git temporaires uniquement — pas de `gh`, pas de push, pas d’appels Cursor.

Exemple CLI :

```bash
python factory.py repository-bootstrap preview --trusted-project-key <clé-projet-de-confiance>
python factory.py repository-bootstrap create --trusted-project-key <clé-projet-de-confiance>
python factory.py repository-bootstrap show --trusted-project-key <clé-projet-de-confiance>
```

> **Aucun provisionnement live validé** dans la CI (fakes / filesystem uniquement). Ne pas exécuter `repository-provision create` contre un compte réel sans validation humaine explicite.

Exemple CLI :

```bash
python factory.py repository-provision preview --trusted-project-key <clé-projet-de-confiance>
python factory.py repository-provision create --trusted-project-key <clé-projet-de-confiance>
python factory.py repository-provision show --trusted-project-key <clé-projet-de-confiance>
```

**ExecutionTarget (M0 Step 11N)** : `factory_core/execution_target.py` sépare explicitement le **dépôt de contrôle** (Red Factory / `factory_root`) du **dépôt cible** (projet Git que les workers modifient via worktrees).

```text
FeatureRunRequest
  PlanningRequest (objectif — sans chemin de dépôt)
  + ExecutionTargetRequest (trusted: target_id, repository_root)
→ résolution/validation déterministe → ResolvedExecutionTarget (racine canonique + baseline_revision figée)
→ plan_feature → plan admis
→ execute_worker_execution_plan (même ResolvedExecutionTarget pour tout le run)
→ WorkspaceLease sur le dépôt cible (worktree à baseline_revision)
```

> Le **planner ne choisit jamais** le dépôt cible (`repository_root`, `target_id`, `workspace_path`, branche, etc. restent interdits dans la proposition).

> Les workers **n’écrivent pas** dans le checkout principal du dépôt cible : uniquement des worktrees `WorkspaceLease` sous `factory_root/runtime/execution-worktrees/`.

> La **baseline** (`HEAD` au moment de la résolution) est figée ; dérive du dépôt cible → échec fermé (pas de bascule silencieuse vers un `HEAD` plus récent).

> Les `WorkspaceDeltaArtifact` portent un `target_repository_identity` (empreinte déterministe) : **pas de réutilisation** d’artefacts entre dépôts cibles distincts.

> Step 11N validé avec **dépôts Git temporaires et fakes uniquement** — pas de FeatureRun bout-en-bout réel ni d’appels Cursor planner/worker réels.

**Isolation runtime cible (M0 Step 11N.1)** : les ressources d’exécution worker (leases, verrous, `dependency-artifacts`, magasins JSONL Cursor) sont indexées par `target_execution_runtime_id = sha256("target-execution\\0" + repository_identity + "\\0" + execution_id)` — les `execution_id` autoritaires du plan restent inchangés.

> FeatureRun **exige** un `ExecutionTargetRequest` valide avant l’exécution du plan admis (pas de repli implicite sur le CWD ou le dépôt Red Factory).

**Dependency workspace handoff (M0 Step 11M)** : `factory_core/workspace_delta.py`, `dependency_ancestry.py`, `dependency_workspace_materializer.py` — après une `WorkerExecution` **vérifiée** et réussie, Red Factory capture un patch **incrémental** (`git diff --binary` contre le snapshot pré-exécution) dans `.factory/runtime/dependency-artifacts/<id-haché>/`. Avant le worker downstream, le **dispatcher** matérialise **tous les ancêtres transitifs** (dérivés du DAG admis, pas du planner) dans le `WorkspaceLease`, en ordre topologique déterministe (tie-break = ordre d’entrée du plan). Pour chaque ancêtre : `git apply --check` puis `git apply` **séquentiellement** sur l’état courant du lease.

```text
WorkerExecution parent (succès vérifié)
→ WorkspaceDeltaArtifact (patch sha256, base_revision, changed_paths)
→ allocation WorkspaceLease enfant
→ matérialisation déterministe des patches parents
→ CursorSdkLocalWorkerRunner
→ capture patch enfant (si succès vérifié)
```

> **Pas de commit Git automatique** pour le handoff : les deltas sont des artefacts runtime, pas des commits/merge/cherry-pick.

> Conflit ou baseline incompatible → **échec fermé** (`dependency_materialization_failed`) ; le worker enfant **ne s’exécute pas** (distinct de `dependency_blocked`).

> Le planner ne fournit **jamais** de chemins de patch ni d’identifiants d’artefacts : seul le contexte d’exécution interne (`WorkerExecutionDispatchContext.dependency_workspace_artifacts`) est peuplé par l’orchestration.

> `input_artifacts` sur la requête worker reste explicite ; le handoff Step 11M concerne le **workspace Git**, pas les artefacts planner.

> M0 utilise un **ordonnancement par vagues** : les nœuds prêts après une vague attendent la **jointure complète** de cette vague avant la suivante (pas de readiness incrémentale intra-vague).

> Le dispatcher **coordonne** les composants porteurs d’autorité ; il **n’accorde** pas lui-même de capacités, de rôles, de transitions workflow ou d’approbations humaines.

> La complétion côté provider **n’est jamais suffisante** pour un succès vérifié : sans `ExecutionVerifier` déterministe, M0 échoue fermé (`contract_violation`) plutôt que de revendiquer `succeeded`.

**Politique backend M0** (`factory_core/execution_backend_policy.py`) : exécution writable `implementation` pour rôle d’équipe `domain=mobile` + `technology=flutter` → `cursor_sdk_local` (pas de routage LLM).

**Chaîne d’exécution worker** :

```text
StableRole → WorkerInstance → autorisation → WorkspaceLease
→ EffectiveExecutionPermissions → rendu de prompt rôle
→ ExecutionBackend → vérification déterministe → WorkerExecutionResult
```

> Les instructions de prompt ne constituent **pas** la frontière de sécurité. L’autorisation Red Factory, la politique d’outils du backend et la vérification déterministe post-exécution le font.

**Cursor SDK local (M0)** : dépendance épinglée `cursor-sdk==1.0.37` dans `.factory/requirements.txt`. Transport **async** (`AsyncClient.launch_bridge`) sur Windows natif. Workers locaux : `cwd = WorkspaceLease.workspace_path` (pas de `dirs`), `local.setting_sources=[]`, persistance **JSONL** explicite via `LocalAgentStoreConfig` dans un répertoire court sous le temp système (`<temp>/red-factory-sdk/<sha256(execution_id)>/`, hors worktree Git). `max_retries=0` côté client SDK pour les opérations agent/run (une tentative Red Factory = une tentative SDK). Secret runtime : `CURSOR_API_KEY` (jamais dans `config.yaml`, jamais commité). Les exécutions SDK consomment les quotas Cursor habituels ; pas de gestion de budget usine à ce stade.

**Cursor CLI** : diagnostics et sondes read-only uniquement ; pas de chemin writable de production.

**Prompt vs `system_prompt` SDK (évaluation)** : pour M0+, conserver le rendu Red Factory (`execution_prompt.py`) comme message d’exécution unique (rôle StableRole + objectif WorkerExecution + contraintes). À terme, une séparation `system_prompt` = instructions stables du rôle et message utilisateur = objectif/contexte d’exécution peut clarifier l’autorité ; non migré tant qu’une sonde SDK réelle ne valide pas le contrat.

Les **baux d’espace** (`WorkspaceLease`) fournissent une propriété exclusive : plusieurs `WorkerInstance` du même rôle stable (ex. `flutter_developer`) peuvent s’exécuter en parallèle parce que chaque exécution reçoit un worktree et une branche distincts. **Libérer un bail ne supprime pas** les modifications non commitées du worker — le worktree reste inspectable jusqu’à un nettoyage explicite.

Métadonnées runtime (ignorées par Git) : `.factory/runtime/workspace-leases/` ; worktrees d’exécution : `.factory/runtime/execution-worktrees/<lease_id>/` ; branche : `factory/<lease_id>`. Schéma : `schemas/workspace-lease.schema.json`. Logique : `factory_core/workspace_lease.py` (verrou de propriété multi-processus, allocation via `factory_core/git.py`).

Un rôle stable (`roles.yaml`) survit aux tâches. Une **instance worker** est une exécution temporaire d’un rôle (`instance_id`, `role_id`) sans copier les métadonnées d’autorité. Une **exécution worker** (`execution_id`) est une tentative d’unité de travail provider-indépendante (objectif, étape workflow, capacités demandées, références d’artefacts) liée à une instance et à une tâche (`task_id`). Plusieurs instances et plusieurs exécutions peuvent partager le même rôle stable (ex. trois sous-agents Cursor « Flutter Developer » → trois instances, trois `execution_id`).

> Les **agents / sous-agents Cursor** sont un **backend d’exécution** futur pour `WorkerExecution`. Ils ne sont pas la source d’identité ou d’autorité des rôles Red Factory.

**Autorisation déterministe** : `authorize_worker_execution` exige que `required_capabilities ⊆ StableRole.capabilities` et que l’instance corresponde au rôle ; toute escalade de capacité est rejetée avant tout backend. Un résultat worker (`succeeded` / `failed` / `blocked`) ne peut pas accorder de permissions (`granted_capabilities`, `role_override`, etc.). `blocked` + `human_decision` signale qu’une décision humaine workflow est requise — ce n’est pas une approbation humaine. `succeeded` signifie que l’objectif de l’exécution est atteint (ex. brouillon design), pas qu’une porte workflow ultérieure est validée.

Schémas : `schemas/worker-execution-request.schema.json`, `schemas/worker-execution-result.schema.json`. Logique : `factory_core/worker_execution.py`.

**Exemple futur** : rôle `flutter_developer`, instance `flutter-dev-A`, exécution `implement-auth-screen`, capacités demandées `implementation` (lecture/écriture dépôt via politique future) → autorisation si le rôle les permet → adaptateur Cursor démarre plus tard. Une seconde instance `flutter-dev-B` sur le même rôle reste valide.

## Workflow M0 visé

```text
NEW
→ PRODUCT
→ DESIGN
→ IMPLEMENTATION
→ REVIEW
→ SECURITY
→ QA
→ VISUAL_QA
→ HUMAN_QA
→ RELEASE
→ DONE
```

Les états, transitions autorisées et motifs de blocage sont décrits dans `config.yaml`. Seules les transitions listées sont valides ; l’orchestrateur (à venir) appliquera ces règles de façon déterministe.

## Contrats structurés

Les agents ne conversent pas librement entre eux. Chaque étape produit un artefact JSON validé par un schéma dans `schemas/` (enveloppe `task`, sorties product, design, review, security, qa, visual-review, human-qa). L’orchestrateur consommera ces artefacts sans interprétation LLM du flux. Seul le contexte minimal requis pour l’étape suivante est transmis — fiabilité du pipeline et économie de tokens.

## Principes

- **Orchestration** : déterministe (scripts, règles, état du dépôt), pas pilotée par un LLM orchestrateur.
- **Workers** : Cursor et Codex exécutent les tâches assignées à un rôle ; ils ne remplacent pas l’orchestrateur.
- **Design** : pour les tâches UI, l’implémentation exige **trois preuves indépendantes** liées au **même** `design_iteration_id` (identifiant opaque détenu par l’orchestration, recopié par le Designer) : (1) artefact design valide (`schemas/design.schema.json`, sortie Designer `draft` / `changes_requested`), (2) vérification distante normalisée (`schemas/design-source-verification.schema.json`, produite par la couche connecteur de confiance après lecture réelle — pas par le Designer), (3) approbation humaine explicite (`schemas/design-approval.schema.json`). Aucune ne remplace les autres. La vérification et l’approbation humaine sont **liées à la révision** : toute modification de design démarre une nouvelle itération et invalide les preuves précédentes pour la porte vers l’implémentation (même `file_key` / `node_id` Figma). Le fournisseur configuré est **Figma** (`design.provider`, `design.remote_verification_required`). L’usine stocke des références normalisées (`file_key`, `node_id`), pas le design ni des captures complètes. La capacité Figma MCP (lecture/écriture) a été validée humainement hors dépôt ; le cœur déterministe n’embarque ni credentials ni identifiants de fichiers de probe. L’orchestration future ne doit pas exposer au worker Designer les capacités d’émission de `design-approval` ni de `design-source-verification`. Tâches sans UI : `PRODUCT → IMPLEMENTATION` (inchangé).
- **Exécution design (M0 — étape 10E)** : routage déterministe entre `direct_figma` (défaut, opérations Figma MCP directes, révisions ciblées préférées) et `figma_make` (capacité **rare** / coûteuse, justification explicite obligatoire, **au plus une invocation par tâche** en M0 — limite de politique usine, pas de quota de crédits Figma codé en dur). Le module `design_execution.resolve_design_execution_strategy` applique `design.execution` dans `config.yaml`. Figma Make n’est pas une porte humaine et ne remplace ni la vérification connecteur ni l’approbation humaine ; après un premier passage Make, les retouches précises devraient normalement repasser par `direct_figma`.
- **Sécurité** : les outils déterministes s’exécutent **avant** toute revue security IA (`implementation → review → scans déterministes → artefact scan normalisé → revue IA si la politique l’exige → QA`). L’agent security interprète les résultats, ne remplace pas les scanners.
- **QA humaine** : passage obligatoire avant release.
- **Coût d’exploitation additionnel visé pour M0** : 0 € (pas de services payants ni dépendances superflues pour l’usine elle-même).

## Contenu de ce répertoire

| Élément | Rôle |
|--------|------|
| `agents/` | Définitions courtes par rôle |
| `roles.yaml` | Rôles stables (scope partagé ou équipe) |
| `config.yaml` | États, blocages M0, profils `capabilities` |
| `schemas/` | Contrats JSON Schema (M0) |
| `scripts/` | Moteur de workflow déterministe et CLI |
| `tests/` | Tests unitaires (`unittest`) |

Règles globales pour tous les agents : voir `AGENTS.md` à la racine du dépôt.

## Moteur de workflow déterministe (M0)

Le package Python sous `scripts/factory_core/` charge `config.yaml`, valide les tâches et artefacts JSON Schema (`schemas/`), applique les transitions autorisées, les branches `requires_ui`, les verdicts d’étape et les blocages (`blocking_reason`). **Toute décision exprimable par règles doit être prise ici avant toute invocation d’un LLM.**

Dépendances : `PyYAML`, `jsonschema` (voir `requirements.txt`).

### CLI

Depuis la racine du dépôt (après `pip install -r .factory/requirements.txt`) :

```bash
python .factory/scripts/factory.py validate-task path/to/task.json
python .factory/scripts/factory.py validate-artifact review path/to/review.json
python .factory/scripts/factory.py next-state path/to/task.json --artifact path/to/review.json
python .factory/scripts/factory.py transition path/to/task.json security --artifact path/to/review.json
python .factory/scripts/factory.py block path/to/task.json credentials
python .factory/scripts/factory.py unblock path/to/task.json
```

Codes de sortie : `0` succès, `1` erreur métier/validation, `2` erreur de configuration ou d’usage.

### Tests

```bash
python -m unittest discover -s .factory/tests -v
```

## Isolation Git des workers (M0)

Les agents Developer ne modifient pas l’arbre de travail principal : chaque tâche obtient une branche locale et un **worktree** Git dédié sous `.factory/runtime/worktrees/<task-id-sanitisé>/` (répertoire ignoré par Git). Convention de branche : `factory/<task-id-en-minuscules>` (ex. tâche `M0-001` → `factory/m0-001`).

### CLI workspaces

```bash
python .factory/scripts/factory.py workspace-create path/to/task.json
python .factory/scripts/factory.py workspace-status path/to/task.json
python .factory/scripts/factory.py workspace-diff path/to/task.json
python .factory/scripts/factory.py workspace-remove path/to/task.json
python .factory/scripts/factory.py workspace-lease-status lease-001
```

La couche Git (`scripts/factory_core/git.py`) refuse toute opération qui supprimerait ou écraserait du travail non fusionné ou des modifications non commitées dans un worktree worker. L’usine ne commit pas, ne merge pas et ne pousse pas automatiquement les changements des workers à ce stade M0.

Les workspaces liés aux **tâches** (`workspace-create`, etc.) restent distincts des **baux d’exécution worker** (`WorkspaceLease`), qui isolent les `WorkerExecution` pour les backends futurs.

## GitHub comme plan de contrôle (M0)

GitHub porte l’état externe de l’usine (issues, labels d’état, blocages, PR/CI à venir). L’interface déterministe est le CLI officiel **`gh`** (`scripts/factory_core/github.py`) — pas de SDK ni d’appels HTTP directs. Les labels `state:*` et `blocked:*` reflètent l’état factory ; **`config.yaml` reste la source de vérité** pour les transitions : GitHub ne décide jamais seul d’une transition. L’authentification `gh` est un **garde-fou humain** (`gh auth login`) ; un remote `origin` GitHub doit être configuré manuellement (pas de `gh repo create` automatique).

### CLI GitHub

```bash
python .factory/scripts/factory.py github-status
python .factory/scripts/factory.py github-bootstrap
python .factory/scripts/factory.py issue-create "Create initial home screen" --body "Create the initial home screen."
python .factory/scripts/factory.py issue-state 42
python .factory/scripts/factory.py issue-set-state 42 product --task path/to/task.json
```

`issue-set-state` exige une tâche JSON déjà validée localement dont le champ `state` correspond à l’état cible : synchronisation GitHub uniquement, pas de transition workflow arbitraire.

## CI usine (M0)

Le workflow `.github/workflows/factory-ci.yml` s’exécute **uniquement** sur le runner Windows auto-hébergé (`red-factory-windows`). Les runners hébergés par GitHub (`ubuntu-latest`, `windows-latest`, etc.) ne sont **pas** utilisés : cela évite de consommer les minutes Actions hébergées. Si le runner local est indisponible, le job reste en file d’attente plutôt que de basculer sur un runner payant.

La CI actuelle effectue une compilation Python (`compileall` sur `.factory/scripts`) et la suite de tests `unittest` sous `.factory/tests`. Permissions minimales (`contents: read` uniquement), pas de secrets ni d’écriture sur le dépôt.

**Sécurité self-hosted** : le code des PR provenant d’un fork externe ne doit pas s’exécuter sur la machine locale ; le workflow ignore ces PR (même dépôt uniquement).

## Infrastructure self-hosted (M0)

L’usine dispose de deux runners auto-hébergés :

| Runner | Rôle M0 |
|--------|---------|
| `red-factory-windows` | CI usine (`.github/workflows/factory-ci.yml`) — compilation et tests Python factory |
| `red-factory-macos` | Runner Apple Silicon (ARM64) — capacité Apple/iOS, Xcode, Swift et simulateurs **pré-provisionnés** |

Les vérifications macOS/iOS ne sont pas déclenchées à chaque changement : le workflow `.github/workflows/macos-capability.yml` est **manuel** (`workflow_dispatch` uniquement) pour limiter l’usage du Mac. L’orchestration future routera explicitement le travail Apple vers ce runner.

**Aucun repli sur les runners hébergés par GitHub** (`macos-latest`, etc.) : si le runner Mac est indisponible, le job reste en file d’attente.

Les capacités déclarées dans `config.yaml` (`runners.*.capabilities`) couvrent l’infra M0 (générique, Windows, macOS, iOS). Le profil applicatif M0 (`capabilities.profiles`: mobile + flutter) est distinct de ces labels runner.

## Sécurité déterministe (M0 — étapes 9A–9C)

Politique et niveaux de risque (`security_risk` : `low`, `medium`, `high`) dans `config.yaml` (`security.*`). Les **catégories** (`secrets`, `dependencies`, `sast`) sont indépendantes du fournisseur : seuls les adaptateurs connaissent le format brut des outils ; le moteur et les workflows consomment uniquement l’artefact normalisé `schemas/security-scan.schema.json`. La revue IA reste `schemas/security.schema.json`.

Sur le runner Windows `red-factory-windows`, les scanners sont **pré-provisionnés** (infra humaine, étape 9B) — versions épinglées dans `security.scanners` :

| Catégorie | Fournisseur | Version |
|-----------|-------------|---------|
| `secrets` | Gitleaks | 8.30.0 |
| `dependencies` | pip-audit | 2.10.1 |
| `sast` | Semgrep CE | 1.180.0 |

L’usine **n’installe ni ne met à jour** ces binaires automatiquement. Les chemins Windows dans `config.yaml` décrivent l’infra runner, pas une disponibilité macOS. Les sorties brutes sont converties en métadonnées sûres : **aucune valeur de secret** ne doit apparaître dans l’artefact normalisé ni dans les logs factory. Le jeu de règles Semgrep de production n’est **pas** choisi tant que la stack applicative est inconnue (pas de `--config auto` ni packs distants à ce stade).

Pour **Gitleaks**, une simple commande `--version` ne suffit pas : un contrôle fonctionnel hors ligne (canary synthétique dans un répertoire temporaire, règles intégrées par défaut, sans scan du dépôt) valide que la détection opère réellement. Les données de ce contrôle ne sont ni journalisées ni persistées.

**Exécution réelle (étape 9D)** : la commande `security-scan` enchaîne Gitleaks, pip-audit et Semgrep via les adaptateurs existants, puis écrit un artefact normalisé (validé contre `security-scan.schema.json`). Les sorties brutes des outils restent dans un répertoire temporaire et sont supprimées après normalisation ; seul l’artefact sous `.factory/runtime/` (ignoré par Git) est conservé. Les scans **ne corrigent pas** automatiquement les constats.

- Manifeste Python de l’usine (pip-audit) : `.factory/requirements.txt` — pas un modèle universel pour les futurs produits.
- Règle SAST bootstrap locale : `.factory/security/semgrep/red-factory-python.yml` (interdit `shell=True` sur les API `subprocess` courantes) — **pas** un jeu de règles de production ni `--config auto`.

```bash
python .factory/scripts/factory.py security-tools-status
python .factory/scripts/factory.py security-scan
python .factory/scripts/factory.py normalize-security secrets path/to/gitleaks.json
```

**Security CI (GitHub)** : le workflow `.github/workflows/security-ci.yml` n’utilise **pas** de filtre `paths` — un secret peut être commité dans n’importe quel fichier versionné (README, tests, docs, etc.). Une exécution sélective par catégorie pourra venir plus tard sans affaiblir la couverture Gitleaks sur tout le dépôt.

### Faux positifs Gitleaks (historique Git)

1. Préférer retirer les littéraux ressemblant à des secrets des fixtures de test synthétiques (construction dynamique à l’exécution).
2. Ne jamais affaiblir globalement la détection de secrets pour des données de test.
3. Un faux positif historique immuable (commit déjà poussé) peut être ignoré via **l’empreinte exacte** du finding dans `.gitleaksignore` à la racine du dépôt.
4. Pas d’allowlist large par chemin, règle ou fichier pour obtenir un vert artificiel.
5. Toute entrée `.gitleaksignore` exige une revue humaine documentée.

### Dépendances GitHub (awareness)

Les alertes **Dependabot** du dépôt peuvent servir à la sensibilisation aux dépendances. Les offres payantes **GitHub Code Security** / **Secret Protection** et CodeQL ne sont **pas** requises pour le M0 privé à coût 0 € : la **porte de release** repose sur les scans déterministes locaux (futurs) et la logique du moteur de workflow, pas sur les fonctionnalités Advanced Security hébergées.
