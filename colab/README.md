# Colab replay worker

1. On the server: put `REPLAY_WORKER_TOKEN=<random 32+ chars>` in `.env` (create one with
   `python3 -c "import secrets;print(secrets.token_urlsafe(32))"`), then `bash docker.sh deploy` (rebuilds app + sweep; not in market hours).
2. In Colab: upload `replay_worker.ipynb`, add the same token as a Colab Secret named `REPLAY_WORKER_TOKEN` (notebook access on).
3. Run the cells top to bottom, enter the date. Stop/restart is safe: the server remembers what is finished.
The GPU is not used (the replay is CPU Python); pick a normal or High-RAM runtime. See `PROGRESS.md` (2026-12-27).
