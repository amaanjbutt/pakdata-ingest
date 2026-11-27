# ingest

Scheduled data-ingestion jobs that run on GitHub Actions. Each workflow opens an SSH tunnel to a
database and runs `python -m ingestion.run <job>`.

This repository is generated: changes made here are overwritten on the next sync.

No secrets are stored here; workflows read them from GitHub Actions secrets.
