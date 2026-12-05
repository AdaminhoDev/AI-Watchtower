# AI Watchtower

Lis [docs/PLAN.md](docs/PLAN.md) en entier avant de travailler : c'est le cahier des charges du projet.

- Chaque phase se développe sur sa propre branche (ex. `feat/phase-1`), jamais directement sur `main`.
- Vérifications avant chaque commit : `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy`, `uv run pytest`.
- Les tests base de données demandent Postgres en local : `docker compose up -d --wait`.
