# AI Watchtower : veille Nvidia, Anthropic, OpenAI

Agent Python qui surveille l'actualité de Nvidia, Anthropic et OpenAI et envoie une
notification push (ntfy) quand il se passe quelque chose d'important. Il envoie **une seule
alerte par événement**, et seulement si l'événement compte.

Il n'utilise **aucun framework d'agent** : la boucle, l'état, les retries, le scoring et la
déduplication sont implémentés directement, sans bibliothèque d'orchestration.

Développé avec Claude Code, à partir d'un cahier des charges découpé en phases
([docs/PLAN.md](docs/PLAN.md)), avec une relecture et une validation à chaque étape.

> Projet en cours de construction, phase par phase. État actuel : **phase 0** (socle : config,
> base de données, notifications).

## Installation locale

Prérequis : [uv](https://docs.astral.sh/uv/) et Docker.

```bash
uv sync                      # installe Python 3.12 et les dépendances
cp .env.example .env         # puis remplir NTFY_TOPIC, HTTP_USER_AGENT…
docker compose up -d --wait  # Postgres 17 + pgvector sur le port 5433
uv run veille db migrate     # crée le schéma
```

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
| `veille test-notify [--dry-run]` | Envoie une notification de test sur chaque canal activé |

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

## Licence

[MIT](LICENSE).
