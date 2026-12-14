# Cockpit QA humain — plateformes cibles (contrat futur)

Document Step **11CK** : distinction entre le comportement **actuel** (Python `python_stdlib_v1` dans le cockpit) et l’**évolution prévue** pour Flutter et Unity. **Aucun adaptateur Flutter ou Unity n’est implémenté à ce stade.**

## Modèle opérateur par plateforme

| Plateforme | Où l’opérateur agit | Rôle du cockpit web local |
|------------|---------------------|---------------------------|
| **Python** (`python_stdlib_v1`) | Formulaires et boutons **dans** le cockpit | Exécute les actions allowlistées via le moteur guidé ; affiche résultats observés vs attendus |
| **Flutter (mobile)** | Application **réelle** sur émulateur ou appareil | Guide le parcours, consignes en français, verdicts ; **ne remplace pas** l’app |
| **Flutter Web** | Application **réelle** dans un navigateur (fenêtre séparée ou intégration future si supportée) | Même rôle de guide + enregistrement ; pas de données produit simulées |
| **Unity** | Fenêtre **jeu / éditeur** réelle | Guide QA + verdicts ; l’opérateur joue ou manipule l’UI du build |

Le cockpit **n’affichera jamais** de fausses données produit comme si elles provenaient d’un binaire Flutter ou Unity en cours d’exécution.

## Frontière adaptateur (à implémenter plus tard)

Un **adaptateur de cible QA** (`qa_target_adapter`, concept futur) se situe **entre** le moteur guidé existant (descripteurs, parcours, verdicts natifs) et l’application livrée. Responsabilités prévues :

1. **Lancement** — Démarrer le processus cible (APK sur émulateur, `flutter run`, build Unity, URL Flutter Web) avec paramètres allowlistés ; signaler échec de démarrage à l’opérateur.
2. **Disponibilité** — Rapport « prêt pour le test » (health / handshake) avant de débloquer certaines étapes du parcours.
3. **Captures** — Joindre des **captures d’écran** aux étapes lorsque la plateforme le permet (fichiers locaux, horodatés, liés au `scenario_id` + index d’étape) — **sans** prétendre à une observation visuelle automatique par défaut.
4. **Journaux et preuves** — Collecter logs applicatifs ou sorties de tests automatisés **allowlistés** (pas de shell arbitraire) comme pièces jointes d’observation.
5. **Observations par étape** — Associer commentaires, captures et extraits de logs à une étape du `operator_walkthrough` ; l’opérateur reste la source de vérité pour le conformité fonctionnelle.
6. **Verdicts humains** — Réutiliser **`record_operator_verdict_via_native_qa`** / mode démo ; PASS / FAIL / BLOCKED **explicites**, mêmes règles de complétion des étapes obligatoires.

## Ce qui n’est **pas** promis dans la V1 adaptateurs

- Flux vidéo ou streaming d’émulateur **intégré** dans le cockpit.
- Comparaison pixel automatique attendu vs observé.
- Exécution de code arbitraire côté cible ou contournement des allowlists du descripteur.
- Remplacement du QA Planner pour générer des parcours Flutter/Unity (hors scope actuel).

## Continuité avec Step 11CJ / 11CK

- Serveur **127.0.0.1**, session cookie, CSRF, validation des identifiurs : inchangés côté cockpit.
- Le thème sombre et l’UI actuelle couvrent le profil **Python in-process** ; les adaptateurs ajouteront des panneaux « cible externe » (statut app, liens ouverture, pièces jointes) sans dupliquer le système de verdicts.

## Références opérateur

- Lancement Windows Task Manager (Python) : `.factory\scripts\run_guided_qa_web_taskmanager_demo.cmd`
- Guide opérateur : `.factory/docs/GUIDED_QA_OPERATOR_FR.md`
