# Colab notebooks

## `replay_gpu.ipynb` - every settings combination on the GPU (new 2026-12-27)

Self-contained: all calculation code is inside the notebook (no code download). It asks for the date(s) and how many
combinations, downloads that day's market tape from the server, calculates on the GPU chunk by chunk and sends progress and
results to the server after every chunk. If Colab stops, run all cells again with the same date and number: it continues.

Server side: the `sweep` container records the tapes of every day it replays by itself (`SWEEP_TAPES=1`). By hand (after 15:40 IST,
while the API still keeps that day's ticks, about 4 days), or for a day the sweep has not done:

    docker compose run --rm sweep python -m app.replay.tapebuild --day 2026-12-24

(3 tapes, one per ITM-offset pair, ~3 min each; stored in the `sweep_tape` table). Tapes recorded elsewhere:
`docker compose run --rm -v $PWD/data/gpu-work/tapes:/tapes:ro sweep python -m app.replay.tapebuild --import-dir /tapes` loads tapes recorded elsewhere (the Dec 22-24 ones). Needs `REPLAY_WORKER_TOKEN` in `.env` and a rebuilt `app` (`bash docker.sh deploy`).

In Colab: upload `replay_gpu.ipynb`, Runtime > Change runtime type > GPU, add the token as a Secret `REPLAY_WORKER_TOKEN`
(notebook access on), run the cells, answer the two questions.

Regenerate after changing `app/replay/gpukernel.py`, `gpupack.py`, `gpuspace.py` or the dials in `combos.py`:
`PYTHONPATH=. python colab/build_gpu_notebook.py` (a private copy with the token: `--with-token FILE --out PATH`; never commit it).

## `replay_worker.ipynb` - the CPU replay worker (2026-12-27, earlier)

Runs the real replay engine for (combination, day) pairs of the server's sweep; downloads the server's code bundle.
The GPU is not used there (the replay is CPU Python). See `PROGRESS.md`.
