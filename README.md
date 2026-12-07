# AI Watchtower : veille Nvidia, Anthropic, OpenAI

Agent Python qui surveille l'actualité de Nvidia, Anthropic et OpenAI et envoie une
notification push (ntfy) quand il se passe quelque chose d'important. Il envoie **une seule
alerte par événement**, et seulement si l'événement compte.

Il n'utilise **aucun framework d'agent** : la boucle, l'état, les retries, le scoring et la
déduplication sont implémentés directement, sans bibliothèque d'orchestration.

Développé avec Claude Code, à partir d'un cahier des charges découpé en phases
([docs/PLAN.md](docs/PLAN.md)), avec une relecture et une validation à chaque étape.

> Projet en cours de construction, phase par phase. État actuel : **phase 1** (collecte des
> sources officielles, règles déterministes, alertes ntfy ; pas encore de LLM).

## Installation locale

Prérequis : [uv](https://docs.astral.sh/uv/) et Docker.

```bash
uv sync                      # installe Python 3.12 et les dépendances
cp .env.example .env         # puis remplir NTFY_TOPIC, HTTP_USER_AGENT…
docker compose up -d --wait  # Postgres 17 + pgvector sur le port 5433
uv run veille db migrate     # crée le schéma
uv run veille run --dry-run  # une exécution complète, alertes affichées dans la console
```

### Clés d'API

| Variable | Obligatoire | Rôle |
|---|---|---|
| `HTTP_USER_AGENT` | pour EDGAR | Doit contenir un e-mail de contact : la SEC bloque les clients anonymes. Sans e-mail, le collecteur EDGAR ne démarre pas. |
| `FINNHUB_API_KEY` | pour les cours | Clé gratuite sur [finnhub.io](https://finnhub.io/register). Sans clé, les cours sont ignorés (le reste tourne). |
| `GITHUB_TOKEN` | non | Relève la limite de l'API GitHub (60 requêtes/h sans jeton, largement suffisant en local). |

## Configurer ntfy

1. Générer un nom de topic long et aléatoire (les topics publics de ntfy.sh sont lisibles par
   quiconque connaît leur nom) :
   `python -c "import secrets; print('veille-' + secrets.token_urlsafe(24))"`
2. Le mettre dans `.env` : `NTFY_TOPIC=veille-…`
3. Dans l'appli ntfy (Android, iOS ou https://ntfy.sh/app), s'abonner à ce topic.
4. Vérifier : `uv run veille test-notify` (ou `--dry-run` pour un affichage console).

Pour un serveur auto-hébergé : `NTFY_SERVER=https://ntfy.mondomaine.fr` et éventuellement
`NTFY_TOKEN=tk_…`.

## Commandes

| Commande | Rôle |
|---|---|
| `veille db migrate` | Applique les migrations SQL manquantes (`migrations/NNN_nom.sql`) |
| `veille db prune` | Vide le texte des articles de plus de 90 jours (titre, URL et embedding conservés) |
| `veille run [--dry-run]` | Une exécution : collecte, règles, alertes. `--dry-run` n'envoie rien et n'enregistre aucun envoi : les alertes sont affichées dans la console (la collecte, elle, est enregistrée) |
| `veille test-notify [--dry-run]` | Envoie une notification de test sur chaque canal activé |

## Sources surveillées

| Source | Collecteur | Remarque |
|---|---|---|
| Blog et newsroom Nvidia, news OpenAI | `rss` | Flux officiels |
| News Anthropic | `html_diff` | Pas de flux RSS : liens extraits de la page, les nouveaux sont repérés par la base |
| Pages de statut OpenAI et Anthropic | `rss` | Historique des incidents |
| SDK officiels (Python, TypeScript) | `github` | API REST GitHub Releases |
| SEC EDGAR (`NVDA`, `ANT`, S-1 d'OpenAI) | `edgar` | CIK retrouvés via le fichier officiel ticker → CIK ; OpenAI, non coté, guetté par nom |
| Cours `NVDA`, `ANT` | `prices` | Finnhub |

Toutes les URL sont dans [config.toml](config.toml), vérifiées à la main, `robots.txt` compris.

## Règles d'alerte (sans LLM)

| Règle | Importance |
|---|---|
| Variation de cours au-delà du seuil du ticker (NVDA 5 %, ANT 8 %), pendant la séance | 4 (5 au-delà de 10 %) |
| Rattrapage : variation de clôture au-delà du seuil, si rien n'est parti pendant la séance (clôture de moins de 96 h) | idem |
| Dépôt SEC 8-K | 4 |
| Dépôt S-1 | 5 |
| « Major / full outage » sur une page de statut | 5 |
| Version majeure d'un SDK (X.0.0) | 4 |

Une alerte immédiate part pour tout événement de règle d'importance ≥ 4. Les alertes de cours
sont des informations de marché, jamais des conseils d'investissement.

## Configuration

- **Secrets et URL** : variables d'environnement (ou `.env` en local, GitHub Secrets en CI).
  Voir [.env.example](.env.example).
- **Tout le reste** (canaux, seuils, heures calmes…) : [config.toml](config.toml). Une clé
  inconnue fait échouer le démarrage, ce qui évite les fautes de frappe silencieuses.

## Développement

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                  # mode strict sur src/
uv run pytest                # tests unitaires (aucun appel réseau)
TEST_DATABASE_URL=postgresql://veille:veille@127.0.0.1:5433/veille_test uv run pytest
```

La base `veille_test` est créée automatiquement par Docker Compose. Les tests d'intégration
effacent son schéma : ne jamais pointer `TEST_DATABASE_URL` vers une base utile.

## Choix techniques

- **Programme sans état** : chaque exécution lit l'état dans Postgres, travaille, écrit, puis
  s'arrête. Passer du local au cloud revient à changer `DATABASE_URL`.
- **Migrations en SQL brut**, numérotées et appliquées chacune dans une transaction, avec un
  verrou consultatif (advisory lock) pour éviter deux migrations simultanées.
- **ntfy en publication JSON** plutôt qu'avec les en-têtes `Title`/`Tags` : les en-têtes HTTP
  n'acceptent que l'ASCII, alors que les titres contiennent des accents et des emojis.
- **Interface `Notifier`** : ajouter un canal (e-mail, Telegram…) ne touche pas au pipeline.
- **Idempotence par clés en base**, pas par mémoire : un article par URL canonique, un événement
  de règle par clé (`price:NVDA:down:2026-12-07`, `filing:<hash>`…), un envoi par
  `dedup_key`. Les règles sont donc réévaluées à chaque exécution sans risque de doublon, ce qui
  permet de voir un incident passer de « dégradé » à « panne totale » sous la même URL.
- **Réservation de l'envoi dans une transaction** : la ligne `notifications` est insérée, la
  notification envoyée, puis la transaction validée. Si aucun canal n'accepte, tout est
  annulé et l'alerte repart à l'exécution suivante ; si deux exécutions se chevauchent, la
  contrainte d'unicité ne laisse passer qu'un envoi.
- **Un collecteur en échec n'arrête rien** : l'erreur est journalisée et comptée dans
  `runs.stats`, les autres sources continuent.

## Licence

[MIT](LICENSE).
