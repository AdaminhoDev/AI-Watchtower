# Déploiement gratuit : GitHub Actions + Neon

Procédure complète de mise en service, puis d'arrêt. Vue d'ensemble du projet : [README](../README.md).

Le workflow [run.yml](../.github/workflows/run.yml) lance `veille run`, puis `veille db prune`.
Une seule exécution à la fois, 15 minutes au plus. Le dépôt étant public, les minutes de
GitHub Actions sont illimitées.

**Déclenchement** : le cron intégré à GitHub (`schedule`) n'est pas fiable. Sur ce dépôt, il
ne s'est déclenché que 3 fois en deux jours au lieu de 48. Le déclenchement principal vient
donc de [cron-job.org](https://cron-job.org) (service gratuit), qui appelle toutes les
30 minutes l'API `workflow_dispatch` de GitHub (étape 5). Le cron de GitHub reste en place,
une fois par heure, en secours. Une exécution en double n'a pas de conséquence : tout est
idempotent, et les exécutions s'enchaînent au lieu de se superposer.

## 1. Base Neon

1. Créer un compte sur [neon.com](https://neon.com) (offre gratuite, sans carte bancaire).
2. Créer un projet :
   - **Postgres 17** (Neon propose 18 par défaut ; la CI et Docker utilisent 17) ;
   - région **AWS US East** : les machines de GitHub Actions sont surtout aux États-Unis,
     et chaque exécution fait plusieurs centaines de requêtes. Une base en Europe ajoute
     ~0,1 s par requête, donc des minutes facturées.
3. *Compute* de la branche `main` : taille **0,25 CU** (minimum et maximum). La mise en veille
   après 5 minutes d'inactivité est imposée par l'offre gratuite (100 CU-heures par projet et
   par mois, 1 Go de stockage). Chaque exécution tient la base éveillée environ 7 minutes
   (1 à 2 minutes de travail, plus 5 minutes avant la veille). Toutes les 30 minutes, cela
   fait 48 × 30 × 7 min × 0,25 CU ≈ **42 CU-heures par mois**.
4. *Connect* : rôle `neondb_owner`, base `neondb`, **« Connection pooling » désactivé**
   (connexion directe : hôte sans `-pooler`). Cliquer sur l'œil pour **afficher le mot de
   passe avant de copier** la chaîne (sinon elle contient des astérisques). Elle se termine par
   `?sslmode=require&channel_binding=require`.
5. Depuis son poste, appliquer les migrations sur Neon (pgvector est activé par la migration
   001) :

   ```bash
   DATABASE_URL='postgresql://…neon.tech/neondb?sslmode=require&channel_binding=require' \
     uv run veille db migrate
   ```

   Garder dans `.env` l'adresse de la base **locale** : ainsi, aucune commande lancée sur le
   poste n'écrit dans Neon par erreur.

Pourquoi la connexion directe : le programme ouvre une seule connexion, travaille quelques
minutes puis s'arrête. Le pooler de Neon (PgBouncer en mode transaction) sert aux applications
qui ouvrent des centaines de connexions courtes : ici, il n'apporterait rien et ajouterait ses
limites (pas d'état de session). Neon recommande d'ailleurs la connexion directe pour les
migrations. Les requêtes que psycopg 3 prépare côté serveur passeraient quand même (PgBouncer
les gère depuis la version 1.22), mais un seul chemin suffit.

## 2. Secrets et variables GitHub

*Settings → Secrets and variables → Actions* du dépôt.

Onglet **Secrets** :

| Nom | Valeur |
|---|---|
| `DATABASE_URL` | Chaîne de connexion directe de Neon (étape 1.4) |
| `NTFY_TOPIC` | Topic ntfy |
| `FINNHUB_API_KEY` | Clé Finnhub |
| `LLM_API_KEY` | Clé du fournisseur LLM (Groq) |
| `HTTP_USER_AGENT` | `ai-watchtower/0.1 (contact: vous@exemple.com)` : contient un e-mail, donc en secret |
| `NTFY_TOKEN` | Facultatif (serveur ntfy protégé) |
| `NTFY_ADMIN_TOPIC` | Facultatif : topic de l'administrateur, distinct de `NTFY_TOPIC` (anomalies seulement) |

Onglet **Variables** (valeurs non secrètes) :

| Nom | Valeur |
|---|---|
| `LLM_BASE_URL` | `https://api.groq.com/openai/v1` |
| `LLM_MODEL_TRIAGE` | `openai/gpt-oss-20b` |
| `LLM_MODEL_SUMMARY` | `openai/gpt-oss-120b` |
| `NTFY_SERVER`, `MAX_LLM_CALLS_PER_RUN` | Facultatives (par défaut : `https://ntfy.sh`, 30) |

`GITHUB_TOKEN` n'est pas à créer : le workflow passe le jeton fourni d'office par Actions.
GitHub masque les valeurs des secrets dans les journaux. Le code, de son côté, n'en écrit
aucune : la clé Finnhub part dans un en-tête, le topic ntfy dans le corps de la requête, et les
erreurs de connexion Postgres ne contiennent pas le mot de passe.

## 3. Premier lancement

1. *Actions → Veille → Run workflow* (sans cocher *dry-run*). Sur une base vide, c'est
   l'**amorçage** : tout est enregistré, rien n'est notifié.
2. Ensuite, le workflow tourne seul (étape 5). L'option *dry-run* permet un essai à la
   main : les alertes s'affichent dans le journal, et aucun résumé ne part.
3. Ne plus lancer `veille run` sans `--dry-run` sur une base qui n'est pas celle du cloud : la
   base locale et Neon sont séparées, et les mêmes alertes partiraient deux fois.

## 4. Suivre les exécutions

Dans l'éditeur SQL de la console Neon :

```sql
-- Les dernières exécutions : durée, alertes, résumés, erreurs.
SELECT id, started_at, finished_at - started_at AS duree,
       stats->'alerts_sent' AS alertes, stats->'digests' AS resumes,
       jsonb_array_length(stats->'errors') AS erreurs
FROM runs ORDER BY id DESC LIMIT 24;

-- Exécutions interrompues (finished_at vide).
SELECT id, started_at FROM runs WHERE finished_at IS NULL ORDER BY id DESC;

-- Doublons : un même titre alerté deux fois (doit rester vide).
SELECT e.title, count(*) FROM notifications n JOIN events e ON e.id = n.event_id
WHERE n.kind = 'instant' GROUP BY e.title HAVING count(*) > 1;
```

La consommation de minutes se lit dans *Settings → Billing and plans → Usage* (compte GitHub).

## 5. Déclenchement toutes les 30 minutes (cron-job.org)

**a. Jeton GitHub à portée minimale.** *Settings* du compte → *Developer settings →
Personal access tokens → Fine-grained tokens → Generate new token* :

| Champ | Valeur |
|---|---|
| Token name | `cron-job.org AI-Watchtower` |
| Expiration | Date précise, par exemple dans 1 an (à noter dans un agenda) |
| Repository access | *Only select repositories* → `AI-Watchtower` |
| Permissions → Repository → **Actions** | **Read and write** (*Metadata : Read* est ajouté d'office) |

Aucune autre permission. Ce jeton peut lancer, relancer ou annuler des exécutions de ce
dépôt, mais il ne peut ni lire les secrets ni modifier le code. Copier le jeton (`github_pat_…`)
au moment de sa création : GitHub ne l'affiche qu'une fois.

**b. Tâche cron-job.org.** Créer un compte gratuit, puis *Create cronjob* :

| Champ | Valeur |
|---|---|
| URL | `https://api.github.com/repos/AdaminhoDev/AI-Watchtower/actions/workflows/run.yml/dispatches` |
| Planification | *Every 30 minutes* (ou personnalisée : minutes `2` et `32`, pour s'écarter du secours à la minute 17) |
| Advanced → Request method | `POST` |
| Advanced → Headers | `Accept: application/vnd.github+json`<br>`Authorization: Bearer github_pat_…`<br>`X-GitHub-Api-Version: 2022-11-28` |
| Advanced → Request body | `{"ref":"main"}` |
| Notifications | Activer l'e-mail en cas d'échec |

**c. Vérifier.** Le bouton *Test run* de cron-job.org doit renvoyer **HTTP 204**. Une nouvelle
exécution, déclenchée par *workflow_dispatch*, apparaît alors dans *Actions → Veille*. Un code
401 signale un jeton invalide ou expiré, et un 403 ou un 404 une permission manquante ou une
faute dans l'URL.

**À l'expiration du jeton**, les appels échouent (401) et cron-job.org envoie un e-mail. Il
suffit alors de régénérer le jeton (*Regenerate token*) et de remplacer l'en-tête
`Authorization`. Entre-temps, le cron de secours de GitHub continue de tourner.

## Arrêter l'agent

Les étapes vont de la plus courante (suspendre) à la plus définitive (supprimer les comptes).
Seule la première est nécessaire pour que l'agent cesse de tourner.

### 1. Suspendre l'exécution planifiée

Dans l'onglet *Actions* du dépôt, sélectionner le workflow **Veille** (`run.yml`), puis
*⋯ → Disable workflow*. Plus aucune exécution n'est lancée, ni par le cron de GitHub ni par
cron-job.org (les appels sont alors refusés). La base, les secrets et la configuration
restent intacts : *Enable workflow* relance l'agent à l'identique. Désactiver aussi la tâche
sur cron-job.org, pour qu'elle n'échoue pas toutes les 30 minutes.

Sur un dépôt public, GitHub désactive d'office les workflows planifiés après 60 jours sans
activité dans le dépôt (les exécutions lancées par cron-job.org ne comptent pas comme de
l'activité). Sur un dépôt privé, ils continuent de tourner jusqu'à leur désactivation
manuelle.

### 2. Révoquer les clés d'API

Une clé révoquée devient inutilisable, même si elle a été exposée par ailleurs.

| Service | Action |
|---|---|
| Groq | [console.groq.com](https://console.groq.com), *API Keys* : supprimer la clé |
| Finnhub | Tableau de bord : régénérer la clé (l'ancienne cesse de fonctionner) |
| GitHub (jeton cron-job.org) | *Developer settings → Fine-grained tokens* : supprimer le jeton `cron-job.org AI-Watchtower` |
| GitHub | *Settings → Secrets and variables → Actions* : supprimer les secrets (`DATABASE_URL`, `LLM_API_KEY`, `FINNHUB_API_KEY`, `NTFY_TOPIC`, `NTFY_ADMIN_TOPIC`, `HTTP_USER_AGENT`) et les variables |

### 3. Supprimer les données

| Emplacement | Action |
|---|---|
| Neon | *Settings → Delete project*. Le projet contient les articles, événements, alertes envoyées et statistiques d'exécution : uniquement des informations publiques, aucune donnée personnelle. |
| Base locale | `docker compose down -v` à la racine du projet : supprime le conteneur et son volume de données. |
| ntfy | Se désabonner du topic dans l'application. ntfy.sh ne conserve les messages que quelques heures : rien à supprimer côté serveur. |

### 4. Fermer les comptes (facultatif)

Les comptes Neon, Groq et Finnhub peuvent être supprimés depuis leurs paramètres respectifs.
Ce n'est pas nécessaire pour éviter des frais : les trois offres utilisées sont gratuites et
sans carte bancaire.
