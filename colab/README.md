# Colab notebooks

## `replay_gpu.ipynb` - every settings combination on the GPU (2026-12-27)

Colab does everything itself; no code is downloaded. It asks for the date(s) and how many combinations, then:

1. pulls that day's ticks from the **historical-data API** (`https://algo.vaangamart.com:8000/api`, only outside 09:00-15:40 IST),
2. records the day's market tape (3 of them, one per ITM-offset pair) with the strategy's **real replay code, packed inside the
   notebook** (cell 5b: a compressed copy of the 37 `app/` files it needs, with a checksum; built by `build_gpu_notebook.py`),
3. calculates on the GPU chunk by chunk and sends **progress and results** to the strategy server (`:8082`) after every chunk.
   If Colab stops, run all cells again with the same date and number: it continues.

Things it still takes from your server, all data: the earlier index bars used as warm-up (`GET /api/replay-worker/index-history`; the
API's own index bars differ from the ones the app recorded, so they are not used), and the progress/results/resume endpoints.
It pip-installs standard libraries (asyncpg, fastapi, python-dotenv, httpx, websockets if Colab lacks them): the libraries, not your code.
If the API cannot give the day (market hours, or older than the ~4 days it keeps), it falls back to a ready-made tape from the server
(`GET /api/replay-worker/gpu/tape`, built by the `sweep` container or `tapebuild`; set `GPU_TAPES_FROM=server` to always use those).

Time per day (measured on this server's CPU, 2 worker processes): about 6 min to pull the ticks (1.2 GB, ~860 requests) + about 2.5 min per
tape. Tapes are kept in `/content/gpu-tapes` (set `GPU_TAPE_DIR` to a Drive folder to keep them between sessions), so a second run does not pull again.

Server side (still needed for progress/results): `REPLAY_WORKER_TOKEN` in `.env` and a rebuilt `app` (`bash docker.sh deploy`).
Optional: the `sweep` container records tapes for its own days (`SWEEP_TAPES=1`); by hand
`docker compose run --rm sweep python -m app.replay.tapebuild --day 2026-12-24`; tapes recorded elsewhere:
`docker compose run --rm -v $PWD/data/gpu-work/tapes:/tapes:ro sweep python -m app.replay.tapebuild --import-dir /tapes`.

In Colab: upload `replay_gpu.ipynb`, Runtime > Change runtime type > GPU, add the token as a Secret `REPLAY_WORKER_TOKEN`
(notebook access on), run the cells, answer the two questions.

Regenerate after changing any `app/` file the notebook packs (the list is in cell 5b), `gpukernel.py`, `gpupack.py`, `gpuspace.py` or the dials in `combos.py`:
`PYTHONPATH=. python colab/build_gpu_notebook.py` (a private copy with the token: `--with-token FILE --out PATH`; never commit it).
The build stops if the value of a secret-looking `.env` key appears inside a packed file.

## `replay_worker.ipynb` - the CPU replay worker (2026-12-27, earlier)

Runs the real replay engine for (combination, day) pairs of the server's sweep; downloads the server's code bundle.
The GPU is not used there (the replay is CPU Python). See `PROGRESS.md`.
