"""
Builds colab/replay_gpu.ipynb (and, with --with-token FILE, a private copy with the token filled in).

    python colab/build_gpu_notebook.py                       # token-free notebook for the repo
    python colab/build_gpu_notebook.py --with-token tok.txt --out /path/private.ipynb

The notebook is SELF-CONTAINED: it embeds the text of app/replay/gpukernel.py, gpupack.py and gpuspace.py (the same files the
tests ran) and the combination table (spec JSON, from gpuspace_build.build_spec). It downloads no code. It only talks to the
server's /api/replay-worker/gpu/* endpoints for tapes, progress and results.
Needs the app importable (run it in the app image or with PYTHONPATH=<repo>) because the spec is built from the app's own
combination table.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

CELL_INTRO = """# GPU replay: every settings combination on the GPU

What this does, in order:
1. asks for the date(s) and how many combinations to try,
2. pulls that day's market ticks from your **historical-data API** (the server on port 8000; today's ticks only after 15:40 IST, earlier days any time)
   and records the day's **market tape** with the strategy's real replay code, which is packed inside this notebook (cell 5b),
3. tries the combinations on the GPU, one chunk at a time, and sends **progress** and **results** to your server after every chunk,
4. if Colab stops, run all cells again with the **same date and number**: it asks the server which chunks are finished and continues.

No code is downloaded from your server. The only things fetched are market data (the day's ticks, the earlier index bars used as
warm-up) and, if a day is too old for the API, a ready-made tape. The notebook installs a few standard Python libraries (pip).
Use **Runtime > Change runtime type > GPU** before running.

How far to trust it: the GPU part is a faster, simplified copy of the strategy (settings-dependent part only), checked against the
real replay engine on recorded days. The best combinations it finds must be re-checked on the real engine, and with only a few
days of data the best result is mostly luck."""

CELL_SETTINGS = '''# 1. Server and token
import os, sys, json, math, time, getpass, hashlib, urllib.request, urllib.error, urllib.parse, ssl

SERVER = "https://algo.vaangamart.com:8082"      # your strategy server (the one that serves the /replay page): progress + results go here
API_BASE = os.environ.get("HIST_API_BASE", "https://algo.vaangamart.com:8000/api")   # your historical-data API: the day's ticks come from here
EMBEDDED_TOKEN = ""                                # leave empty: the token comes from Colab Secrets or a hidden prompt


def _get_token():
    if EMBEDDED_TOKEN:
        return EMBEDDED_TOKEN
    if os.environ.get("REPLAY_WORKER_TOKEN"):
        return os.environ["REPLAY_WORKER_TOKEN"]
    try:
        from google.colab import userdata                  # Colab: key icon on the left > Secrets > REPLAY_WORKER_TOKEN
        return userdata.get("REPLAY_WORKER_TOKEN")
    except Exception:
        pass
    return getpass.getpass("Worker token (typed text is hidden): ")


TOKEN = (_get_token() or "").strip()
if len(TOKEN) < 24:
    raise SystemExit("No worker token. Put it in Colab Secrets as REPLAY_WORKER_TOKEN (or type it when asked).")


class ApiError(RuntimeError):
    def __init__(self, code, detail):
        super().__init__(f"server answered {code}: {detail}")
        self.code, self.detail = code, detail


def api(method, path, body=None, raw=False, timeout=120, retries=6):
    """One call to the server. Network problems and 5xx are retried with a pause; 4xx answers are final."""
    url = SERVER.rstrip("/") + "/api/replay-worker" + path
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                payload = r.read()
            return payload if raw else json.loads(payload)
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode("utf-8", "replace")
            if e.code < 500:
                raise ApiError(e.code, detail)
            last = f"HTTP {e.code}"
        except (urllib.error.URLError, ConnectionError, TimeoutError, ssl.SSLError, OSError) as e:
            last = type(e).__name__
        time.sleep(min(30, 2 ** attempt))
    raise ApiError(0, f"server not reachable ({last})")


try:
    info = api("GET", "/ping", retries=2)
    print("Server reachable. Replay engine version", info["engineVersion"], "| server time", info["serverTime"])
except ApiError as e:
    raise SystemExit(f"Cannot use the server: {e}. (401 = wrong token, 404 = the server has no token set, 0 = not reachable)")
'''

CELL_GPU = '''# 2. GPU check
ALLOW_CPU = False          # True only for a test run without a GPU (very slow)
try:
    from numba import cuda
    HAVE_GPU = bool(cuda.is_available())
except Exception as e:                                # numba missing or CUDA libraries not found
    print("numba/CUDA problem:", type(e).__name__, str(e)[:200])
    HAVE_GPU = False
def _gpu_name():
    try:
        n = cuda.get_current_device().name
        return n.decode() if isinstance(n, bytes) else str(n)
    except Exception:
        return "GPU"


if HAVE_GPU:
    print("GPU:", _gpu_name())
elif not ALLOW_CPU:
    import shutil
    if os.path.exists("/dev/nvidia0") or shutil.which("nvidia-smi"):
        raise SystemExit("A GPU is attached, but numba cannot use it. In a new cell run  !pip install -q numba-cuda , then "
                         "Runtime > Restart session, and run the notebook again.")
    raise SystemExit("No GPU found. Runtime > Change runtime type > Hardware accelerator: GPU (T4), then run again.")
else:
    print("WARNING: running on the CPU (test mode).")
'''

CELL_INPUT = '''# 3. Which date(s), how many combinations
from datetime import date, datetime, timedelta, timezone

def _ask_days():
    raw = input("Date(s) to calculate, YYYY-MM-DD (several dates: separate with commas): ").strip()
    days = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            d = date.fromisoformat(part)
        except ValueError:
            raise SystemExit(f"'{part}' is not a date like 2026-12-24")
        _ist_today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
        if d.weekday() >= 5 or d > _ist_today:
            raise SystemExit(f"{part}: must be a weekday that is not in the future (a day the market was open; today only after 15:40 IST)")
        days.append(d.isoformat())
    if not days or len(days) > 10:
        raise SystemExit("Enter 1 to 10 dates.")
    return sorted(set(days))


def _ask_count():
    raw = input("How many combinations? [5,000,000]: ").strip().replace(",", "").replace("_", "")
    try:
        n = int(raw) if raw else 5_000_000
    except ValueError:
        raise SystemExit(f"'{raw}' is not a whole number. Type a number like 5000000.")
    if not 1000 <= n <= 200_000_000:
        raise SystemExit("Choose between 1,000 and 200,000,000 (it is a random sample out of 145 billion possible combinations).")
    return n


DAYS = _ask_days()
N_COMBOS = _ask_count()
SEED = int(os.environ.get("GPU_SEED", "20261227"))      # same seed + same dates = same combinations (this is what makes resume work)
CHUNK = min(int(os.environ.get("GPU_CHUNK", "262144")), N_COMBOS)   # combinations per chunk (one upload per chunk)
TOTAL_CHUNKS = -(-N_COMBOS // CHUNK)
if TOTAL_CHUNKS > 2000:
    raise SystemExit("Too many chunks for the server (limit 2,000): ask for fewer combinations.")
print(f"Days: {', '.join(DAYS)} | {TOTAL_CHUNKS} chunk(s) of {CHUNK:,} combinations = {TOTAL_CHUNKS * CHUNK:,} in total (calculated in whole chunks, so a number that is not a multiple of {CHUNK:,} is rounded up)")
'''

CELL_ENGINE_HEAD = "# 4. The calculation code (kernel, tape reader, combination space). Nothing here needs to be edited.\n"

CELL_TAPES = '''# 6. Market tapes: build them here from the historical API (or reuse the ones already on disk)
import base64, zlib, zipfile, io, subprocess, shutil, glob

TAPE_VERSION_EXPECTED = 1                                                # format of the tape files this notebook's code reads
TAPE_DIR = os.environ.get("GPU_TAPE_DIR", "/content/gpu-tapes")        # point this at a Drive folder to keep tapes between sessions
CODE_DIR = "/content/replay-code"
WORK_DIR = "/content/replay-work"
os.makedirs(TAPE_DIR, exist_ok=True)

# 6a. unpack the strategy code that is packed in cell 5 (nothing is downloaded)
_blob = base64.b64decode("".join(CODE_B64.split()))
if hashlib.sha256(_blob).hexdigest() != CODE_SHA256:
    raise SystemExit("The packed code in cell 5 was damaged (checksum differs). Re-upload the notebook.")
shutil.rmtree(CODE_DIR, ignore_errors=True)
zipfile.ZipFile(io.BytesIO(zlib.decompress(_blob))).extractall(CODE_DIR)

# 6b. standard libraries the strategy code imports (the code itself is not installed from anywhere)
_need = [m for m in ("asyncpg", "fastapi", "dotenv", "httpx", "websockets") if __import__("importlib.util").util.find_spec(m) is None]
if _need:
    _pkg = {"dotenv": "python-dotenv"}
    print("installing libraries:", ", ".join(_pkg.get(m, m) for m in _need))
    subprocess.run([sys.executable, "-m", "pip", "install", "-q"] + [_pkg.get(m, m) for m in _need], check=True)

def _tape_file(day, bn, nf):
    return os.path.join(TAPE_DIR, f"tape-{day}-{int(bn)}-{int(nf)}.npz")

def _tape_ok(path, day, bn, nf):
    """A tape file on disk is only reused if it is for this day and ITM pair, has the format this code reads, and is not an empty day."""
    if not os.path.isfile(path):
        return False
    try:
        import numpy as np
        with np.load(path) as z:
            meta = json.loads(bytes(z["meta_json"].tolist()).decode())
            rows = len(z["t"])
        return (meta["day"] == day and int(meta["bn_offset"]) == int(bn) and int(meta["nf_offset"]) == int(nf)
                and meta["version"] == TAPE_VERSION_EXPECTED and not meta["engine_errors"] and rows > 1000)
    except Exception:
        return False

def _have_all(day):
    ok = True
    for bn, nf in space.pairs:
        f = _tape_file(day, bn, nf)
        if not _tape_ok(f, day, bn, nf):
            ok = False
            if os.path.isfile(f):
                print(f"  ignoring an unusable tape file: {f}")
                os.remove(f)
    return ok

def _from_server(day):
    try:
        have = {(t["bn"], t["nf"]) for t in api("GET", f"/gpu/tapes?day={day}")["tapes"]}
    except ApiError as e:
        print(f"  (the server could not list ready-made tapes: {e})")
        return False
    missing = [p for p in space.pairs if (float(p[0]), float(p[1])) not in have]
    if missing:
        return False
    for bn, nf in space.pairs:
        try:
            blob = api("GET", f"/gpu/tape?day={day}&bn={bn:g}&nf={nf:g}", raw=True, timeout=300)
        except ApiError as e:
            print(f"  (the server could not send the tape {bn:g}/{nf:g}: {e})")
            return False
        with open(_tape_file(day, bn, nf), "wb") as f:
            f.write(blob)
    return _have_all(day)

def _market_open_now(day):
    """Your server refuses TODAY's ticks while the market is open (09:00-15:40 IST, Mon-Fri); past days can be pulled any time."""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    return (now.weekday() < 5 and (9, 0) <= (now.hour, now.minute) < (15, 40) and day >= now.date().isoformat()), now

def _tape_workers():
    """Each tape worker loads the whole day (about 2-3 GB for a busy day): two at once only when the machine has plenty of memory."""
    if os.environ.get("GPU_TAPE_WORKERS"):
        return os.environ["GPU_TAPE_WORKERS"]
    try:
        with open("/proc/meminfo") as f:
            gb = int(f.readline().split()[1]) / 1048576.0
    except Exception:
        gb = 0
    return "2" if gb >= 20 else "1"

SPEC = json.loads(SPEC_JSON)
space = Space(SPEC)
TAPE_SOURCE = {}
for _day in DAYS:
    if _have_all(_day):
        TAPE_SOURCE[_day] = "already on disk"
        continue
    _mk, _now = _market_open_now(_day)
    if _mk and os.environ.get("GPU_TAPES_FROM", "") != "server":
        print(f"{_day}: it is {_now:%H:%M} IST on a weekday, so the market is open. Your server does not allow pulling TODAY's ticks between "
              "09:00 and 15:40 IST (it would slow the live trading). Run this cell again after 15:40 IST, or pick an earlier day. Looking for a ready-made tape on the server instead ...")
    elif os.environ.get("GPU_TAPES_FROM", "") != "server":
        print(f"{_day}: recording the market tape here (pull ticks from the API, then 3 replays) - this takes a while ...")
        t0 = time.time()
        os.makedirs(WORK_DIR, exist_ok=True)
        try:
            idx = api("GET", f"/index-history?day={_day}&days=14")
        except ApiError as e:
            raise SystemExit(f"{_day}: cannot get the earlier index bars from your server ({e}). They are needed as warm-up; the strategy app on "
                             "port 8082 must be running with the replay routes (deploy needed).")
        _idx_path = os.path.join(WORK_DIR, f"index-{_day}.json")
        with open(_idx_path, "w") as f:
            json.dump(idx, f)
        env = dict(os.environ, PYTHONPATH=CODE_DIR, TZ="Asia/Kolkata", SWEEP_API_BASE=API_BASE, PYTHONUNBUFFERED="1")
        proc = subprocess.Popen([sys.executable, "-u", "-m", "app.replay.colabtape", "--day", _day, "--cache-dir", os.path.join(WORK_DIR, "daycache"),
                                 "--out", TAPE_DIR, "--index-json", _idx_path, "--workers", _tape_workers()],
                                cwd=WORK_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        for _line in proc.stdout:                                  # show what the tape builder says (a plain subprocess prints nothing in Colab)
            print("   | " + _line.rstrip())
        proc.wait()
        if proc.returncode == 0 and _have_all(_day):
            TAPE_SOURCE[_day] = f"recorded here in {(time.time() - t0) / 60:.0f} min"
            if not TAPE_DIR.startswith("/content/drive"):
                print(f"  note: the tapes are saved in {TAPE_DIR}, which Colab erases when it disconnects. To resume later without pulling the day again, "
                      "mount Google Drive and set GPU_TAPE_DIR=/content/drive/MyDrive/gpu-tapes before running this cell.")
            continue
        print(f"{_day}: could not record the tape here (see the lines above). Trying the server's copy instead ...")
    if _from_server(_day):
        TAPE_SOURCE[_day] = "downloaded from your server (ready-made)"
        continue
    raise SystemExit(f"{_day}: no tape. " + ("The market is open right now, so the ticks cannot be pulled before 15:40 IST; run this cell again after that. "
                     if _mk else "The API could not give that day (see the lines above; it keeps ticks only about 4 days). ")
                     + "The server has no ready-made tape for it either.")
for _day in DAYS:
    print(f"  {_day}: {TAPE_SOURCE[_day]}")
'''

CELL_RUN_SETUP = '''# 7. Compile for the GPU, check it, register the run
import types
import numpy as np

COSTS = np.array(SPEC["costs"], dtype=np.float64)
LOTS = np.array(SPEC["lots"], dtype=np.float64)

if HAVE_GPU:
    run_all = compile_cuda()
    to_dev = cuda.to_device
else:
    run_all = compile_cpu()
    to_dev = lambda a: a                                           # noqa: E731

TPB = 128                      # threads per block
_G0 = 1 if len(space.pairs) > 1 else 0          # the tape used for the self-test below (ITM 300/150)
HOST0 = None
TAPES, TAPE_IDS = {}, []
for _day in DAYS:
    for g, (bn, nf) in enumerate(space.pairs):
        tp = Tape(_tape_file(_day, bn, nf))
        if tp.meta["day"] != _day or float(tp.meta["bn_offset"]) != float(bn) or float(tp.meta["nf_offset"]) != float(nf):
            raise SystemExit(f"{_day} {bn:g}/{nf:g}: the tape file is for a different day or ITM offset: {_tape_file(_day, bn, nf)}")
        if tp.meta["version"] != TAPE_VERSION_EXPECTED:
            raise SystemExit(f"{_day} {bn:g}/{nf:g}: the tape file has format {tp.meta['version']}, this notebook needs {TAPE_VERSION_EXPECTED}. "
                             "Delete the file in " + TAPE_DIR + " and run again.")
        _h = hashlib.sha1()
        for _k in sorted(tp.a):                                  # content hash: identical tapes give the same run id, whoever built them
            _h.update(_k.encode()); _h.update(np.ascontiguousarray(tp.a[_k]).tobytes())
        packed = pack_tape(tp, bn, nf)
        if (_day, g) == (DAYS[0], _G0):
            HOST0 = packed
        TAPES[(_day, g)] = tuple(to_dev(a) for a in packed)
        TAPE_IDS.append(f"{_day}:{bn:g}:{nf:g}:{_h.hexdigest()[:10]}")
        print(f"  tape {_day} ITM {bn:g}/{nf:g}: {tp.R:,} rows")
COSTS_D, LOTS_D = to_dev(COSTS), to_dev(LOTS)
LOG_D = to_dev(np.zeros((1, 1, 8)))

# Self-test: this code has been verified against the real replay on the CPU; the GPU build must give the same numbers.
RATE = None
if HAVE_GPU:
    try:
        cpu_run = compile_cpu()
        _pk = space.picks(0, 200000, SEED)
        _pp = space.rows(_pk)
        _sel = np.nonzero(space.valid(_pp) & (space.pair_index(_pk) == _G0))[0]
        _small = np.ascontiguousarray(_pp[_sel[:int(os.environ.get("GPU_SELFTEST_SMALL", "256"))]])
        _big = np.ascontiguousarray(_pp[_sel[:int(os.environ.get("GPU_SELFTEST_BIG", "32768"))]])
        _oc = np.zeros((len(_small), 4))
        cpu_run(_small, *HOST0, COSTS, LOTS, _oc, np.zeros((1, 1, 8)), 0, False)

        def _gpu(ppm):
            o = cuda.device_array((len(ppm), 4), dtype=np.float64)
            d = cuda.to_device(ppm)
            run_all[(len(ppm) + TPB - 1) // TPB, TPB](d, *TAPES[(DAYS[0], _G0)], COSTS_D, LOTS_D, o, LOG_D, 0, False)
            cuda.synchronize()
            return o.copy_to_host()

        _gpu(_small[:8])                                         # first launch compiles the kernel
        _t = time.time()
        _og = _gpu(_big)
        _dt = time.time() - _t
    except Exception as e:
        raise SystemExit("The GPU kernel could not be compiled or run: " + type(e).__name__ + ": " + str(e)[:400] +
                         "\\nIf this mentions nvvm / libdevice / CUDA toolkit, run  !pip install -q numba-cuda  in a new cell, "
                         "then Runtime > Restart session, and start again.")
    _og = _og[:len(_small)]
    _tol = 0.01 * np.maximum(1.0, _oc[:, 2])
    if not (np.array_equal(_oc[:, 2], _og[:, 2]) and np.all(np.abs(_oc[:, 0] - _og[:, 0]) <= _tol)
            and np.all(np.abs(_oc[:, 1] - _og[:, 1]) <= 0.05 * np.maximum(1.0, _oc[:, 2]))):
        raise SystemExit("SELF-TEST FAILED: the GPU gives different numbers than the CPU for the same combinations. Do not trust a run; "
                         "report this (GPU: " + _gpu_name() + ").")
    RATE = len(_big) / _dt
    _est = TOTAL_CHUNKS * CHUNK * len(DAYS) / RATE
    print(f"GPU self-test passed ({len(_small)} combinations equal to the CPU build). Measured {RATE:,.0f} combinations per second "
          f"(one day) -> about {_est / 60:.0f} minutes for your run (rough: includes no upload time).")

RUN_ID = run_id(DAYS, SEED, CHUNK, SPEC["hash"], TAPE_IDS)
state = api("POST", "/gpu/run", {"run_id": RUN_ID, "days": DAYS, "seed": SEED, "chunk": CHUNK, "total_chunks": TOTAL_CHUNKS,
                                  "spec_hash": SPEC["hash"], "dials": [{"name": d["name"], "tags": d["tags"], "base": d["base"]} for d in SPEC["dials"]]})
DONE = set(state["done"])
print(f"Run {RUN_ID}: {len(DONE)} of {TOTAL_CHUNKS} chunk(s) already finished on the server" + (" - continuing." if DONE else "."))
'''

CELL_RUN = '''# 8. Run (stop it any time; run all cells again with the same date and number to continue)
WORKER_ID = "colab-gpu-" + RUN_ID[:8]
OUTBOX = os.path.join(os.environ.get("GPU_OUTBOX", "/content/gpu-outbox"), RUN_ID)
os.makedirs(OUTBOX, exist_ok=True)
STARTED = datetime.now().isoformat(timespec="seconds")
SUB = 65536                    # combinations per kernel launch (a progress report after each)


def progress(state_name, detail, done, total, error=None):
    try:
        api("POST", "/progress", {"worker_id": WORKER_ID, "state": state_name, "detail": detail[:290], "day": DAYS[0],
                                   "runs_done": int(done), "runs_total": int(total), "last_error": error,
                                   "started_at": STARTED, "where": "colab-gpu"}, retries=2)
    except ApiError as e:
        print("  (progress report failed:", str(e)[:80], ")")


def upload(chunk, data, path=None):
    """Chunk result to the server; a copy on disk until it is accepted, so a network problem loses nothing."""
    path = path or os.path.join(OUTBOX, f"{chunk}.json")
    if not os.path.exists(path):
        with open(path, "w") as f:
            json.dump(data, f)
    try:
        api("POST", "/gpu/chunk", {"run_id": RUN_ID, "chunk": chunk, "data": data})
    except ApiError as e:
        if e.code in (400, 409, 413):
            raise SystemExit(f"The server refused chunk {chunk}: {e}")
        print(f"  chunk {chunk} not uploaded yet ({e}); kept in {path}, will retry")
        return False
    os.remove(path)
    return True


def compute_chunk(c):
    n = CHUNK                                                  # always whole chunks: that is what lets a later, bigger run reuse finished chunks
    picks = space.picks(c * CHUNK, n, SEED)
    pp_all = space.rows(picks)
    valid = space.valid(pp_all)
    pair = space.pair_index(picks)
    per_day = np.zeros((n, len(DAYS), 3))                     # trades, gross, fees
    for g in range(len(space.pairs)):
        idx = np.nonzero(valid & (pair == g))[0]
        for s0 in range(0, idx.size, SUB):
            part = idx[s0:s0 + SUB]
            pp_d = to_dev(np.ascontiguousarray(pp_all[part]))
            for di, day in enumerate(DAYS):
                out_d = to_dev(np.zeros((part.size, 4))) if not HAVE_GPU else cuda.device_array((part.size, 4), dtype=np.float64)
                tape = TAPES[(day, g)]
                if HAVE_GPU:
                    run_all[(part.size + TPB - 1) // TPB, TPB](pp_d, *tape, COSTS_D, LOTS_D, out_d, LOG_D, 0, False)
                    cuda.synchronize()
                    out = out_d.copy_to_host()
                else:
                    run_all(pp_d, *tape, COSTS_D, LOTS_D, out_d, LOG_D, 0, False)
                    out = out_d
                per_day[part, di, 0] = out[:, 2]
                per_day[part, di, 1] = out[:, 0]
                per_day[part, di, 2] = out[:, 1]
    return summarize_chunk(space, picks, valid, per_day, 200, c * CHUNK)


# chunks left over from an earlier session that could not be uploaded
for _f in sorted(os.listdir(OUTBOX)):
    if _f.endswith(".json"):
        _c = int(_f[:-5])
        with open(os.path.join(OUTBOX, _f)) as fh:
            if upload(_c, json.load(fh), os.path.join(OUTBOX, _f)):
                DONE.add(_c)

todo = [c for c in range(TOTAL_CHUNKS) if c not in DONE]
print(f"{len(todo)} chunk(s) to calculate.")
t_start, n_new = time.time(), 0
try:
    for c in todo:
        t0 = time.time()
        progress("running", f"chunk {c + 1} of {TOTAL_CHUNKS} ({len(DONE)} finished)", len(DONE), TOTAL_CHUNKS)
        res = compute_chunk(c)
        ok = upload(c, res)
        if ok:
            DONE.add(c)
        n_new += 1
        el = time.time() - t_start
        eta = el / n_new * (len(todo) - n_new)
        print(f"chunk {c + 1}/{TOTAL_CHUNKS}: {res['valid']:,} combinations, {res['with_trades']:,} traded, best net {res['best']:,.0f} "
              f"| {time.time() - t0:.0f}s, about {eta / 60:.1f} min left")
    for _try in range(5):                                      # chunks whose upload failed earlier: try again
        _left = [f for f in sorted(os.listdir(OUTBOX)) if f.endswith(".json")]
        if not _left:
            break
        for _f in _left:
            with open(os.path.join(OUTBOX, _f)) as fh:
                if upload(int(_f[:-5]), json.load(fh), os.path.join(OUTBOX, _f)):
                    DONE.add(int(_f[:-5]))
        time.sleep(5)
    _left = [f for f in os.listdir(OUTBOX) if f.endswith(".json")]
    if _left:
        progress("error", f"{len(_left)} chunk(s) not uploaded", len(DONE), TOTAL_CHUNKS, error="upload failed; run the notebook again")
        print(f"WARNING: {len(_left)} chunk(s) calculated but NOT on the server yet (saved in {OUTBOX}). Run all cells again with the same date "
              "and number to upload them. The result is incomplete until then.")
    else:
        progress("finished", f"all {TOTAL_CHUNKS} chunk(s) done", len(DONE), TOTAL_CHUNKS)
        print("Finished. Run the next cell for the result.")
except KeyboardInterrupt:
    progress("stopped", f"stopped by user after {len(DONE)} of {TOTAL_CHUNKS} chunks", len(DONE), TOTAL_CHUNKS)
    print("Stopped. Run all cells again with the same date and number to continue.")
except SystemExit:
    raise
except Exception as e:
    progress("error", "stopped by an error", len(DONE), TOTAL_CHUNKS, error=f"{type(e).__name__}: {e}"[:290])
    raise
'''

CELL_RESULT = '''# 9. Result (read back from the server, so it also works after a restart)
def _pct(hist, q):
    total = sum(hist)
    if not total:
        return 0.0
    acc = 0
    for i, h in enumerate(hist):
        acc += h
        if acc >= q * total:
            return HIST_LO + HIST_STEP * i                  # lower edge of the 100-rupee bin
    return HIST_LO + HIST_STEP * len(hist)


def show(top=20):
    res = api("GET", f"/gpu/results?run_id={RUN_ID}&top={top}")
    m = res["merged"]
    if not m.get("chunks"):
        print("No finished chunk yet.")
        return res
    print(f"Run {RUN_ID}: {res['chunks_done']} of {res['chunks_total']} chunks finished, days {', '.join(DAYS)}")
    print(f"  combinations calculated : {m['valid']:,}  (another {m['invalid']:,} broke the Settings-page rules and were skipped)")
    print(f"  made at least one trade : {m['with_trades']:,}   ended in profit (net): {m['profitable']:,}")
    print(f"  Fully random half ({m['wide_valid']:,} combinations; every setting value equally likely, so these can be compared):")
    print(f"     made a trade {100.0 * m['wide_with_trades'] / max(1, m['wide_valid']):.1f}% | ended in profit {100.0 * m['wide_profitable'] / max(1, m['wide_valid']):.2f}%")
    print(f"     net per combination: median {_pct(m['hist'], 0.5):,.0f} | 90th percentile {_pct(m['hist'], 0.9):,.0f} | "
          f"99th {_pct(m['hist'], 0.99):,.0f}   (rupees, all days together)")
    print(f"  best combination found : {m['best']:,.0f}")
    print()
    print("Best combinations (only the settings that differ from the live ones are shown):")
    for rank, r in enumerate(m["top"][:top], 1):
        desc = space.describe(r["picks"])
        diff = ", ".join(f"{k}={v}" for k, v in desc.items() if v != SPEC_BASE_TAGS[k])
        days = " / ".join(f"{d[0]} trades {d[1] - d[2]:+,.0f}" for d in r["days"])
        print(f"{rank:2d}. net {r['net']:+10,.0f} (gross {r['gross']:+,.0f}, {r['trades']} trades) | {days}")
        print(f"      {diff or '(live settings)'}")
    print()
    print("Average net per value of each setting, over the fully random half only (a value that is better on average over")
    print("many random mixes is more believable than one lucky combination; the live value is NOT favoured here):")
    for d, dial in enumerate(SPEC["dials"]):
        cells = []
        for j, tag in enumerate(dial["tags"]):
            n, s, prof, tr = m["values"][d][j]
            cells.append(f"{tag}: {s / n:+,.0f}" if n else f"{tag}: -")
        print(f"  {dial['name']:<17s} " + " | ".join(cells))
    print()
    print("Reminder: this is the simplified GPU copy. Check a combination you like on the real replay before trusting it,")
    print("and remember that a few days of data cannot separate skill from luck.")
    return res


SPEC_BASE_TAGS = {d["name"]: d["tags"][d["base"]] for d in SPEC["dials"]}
RESULT = show(20)
'''


ENTRY_MODULES = ["app.replay.colabtape", "app.replay.tape", "app.replay.apisource", "app.replay.daydata", "app.replay.engine",
                 "app.replay.combos", "app.replay.dbsource"]
_SECRET_DSN = re.compile(r"postgres(?:ql)?://[^\"'\s]*")


def code_closure() -> list:
    """Repo files (relative paths) the recording needs: every module reachable by an `import app...` anywhere in a file,
    including the ones imported inside functions (found by reading the source, not by running it)."""
    import ast
    seen, files = set(), set()

    def path_of(mod):
        p = os.path.join(ROOT, *mod.split("."))
        if os.path.isdir(p):
            return os.path.join(p, "__init__.py")
        return p + ".py" if os.path.exists(p + ".py") else None

    def visit(mod):
        if mod in seen:
            return
        f = path_of(mod)
        if not f:
            return
        seen.add(mod)
        files.add(os.path.relpath(f, ROOT))
        parts = mod.split(".")
        for i in range(1, len(parts)):
            visit(".".join(parts[:i]))
        for n in ast.walk(ast.parse(open(f, encoding="utf-8").read())):
            if isinstance(n, ast.Import):
                for a in n.names:
                    if a.name.startswith("app"):
                        visit(a.name)
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module and n.module.startswith("app"):
                visit(n.module)
                for a in n.names:
                    visit(n.module + "." + a.name)

    for m in ENTRY_MODULES:
        visit(m)
    return sorted(files)


def _env_values() -> dict:
    """KEY -> value of the secret-looking keys of the project's .env (read only to make sure none of it ends up in the notebook; never printed)."""
    out = {}
    path = os.path.join(ROOT, ".env")
    if os.path.isfile(path):
        for line in open(path, encoding="utf-8", errors="replace"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                v = v.strip().strip("'\"")
                secret_name = any(w in k.upper() for w in ("TOKEN", "SECRET", "PASSWORD", "DSN", "KEY", "EMAIL", "USER"))
                if secret_name and len(v) >= 6 and not v.isdigit() and v.lower() not in ("true", "false"):
                    out[k.strip()] = v
    return out


def pack_code() -> tuple:
    """(base64 text, sha256 of the decoded bytes, file list): zlib-compressed zip of the strategy code."""
    import base64
    import hashlib
    import io
    import zipfile
    import zlib
    files = code_closure()
    secrets = _env_values()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in files:
            text = _SECRET_DSN.sub("postgresql://localhost/unused", open(os.path.join(ROOT, rel), encoding="utf-8").read())
            for k, v in secrets.items():
                if v in text:
                    sys.exit(f"BUILD STOPPED: the value of .env key {k} appears inside {rel}; it would end up in the notebook. Remove it first.")
            info = zipfile.ZipInfo(rel, date_time=(2026, 1, 1, 0, 0, 0))      # fixed time: the same code gives the same bytes
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, text)
    blob = zlib.compress(buf.getvalue(), 9)
    b64 = base64.b64encode(blob).decode()
    return "\n".join(b64[i:i + 100] for i in range(0, len(b64), 100)), hashlib.sha256(blob).hexdigest(), files


def strip_for_embed(text: str) -> str:
    out = []
    for line in text.splitlines():
        if line.rstrip().endswith("# EMBED-SKIP") or line.startswith("from __future__"):
            continue
        out.append(line)
    return "\n".join(out).strip() + "\n"


def nb_cell(kind: str, source: str) -> dict:
    cell = {"cell_type": kind, "metadata": {}, "source": source.splitlines(keepends=True)}
    if kind == "code":
        cell["outputs"] = []
        cell["execution_count"] = None
    return cell


def build(token: str = "") -> dict:
    from app.replay import gpuspace_build
    spec = gpuspace_build.build_spec()
    parts = []
    for name in ("gpukernel", "gpupack", "gpuspace"):
        with open(os.path.join(ROOT, "app", "replay", name + ".py"), encoding="utf-8") as f:
            parts.append(f"# ───────── {name}.py ─────────\n" + strip_for_embed(f.read()))
    engine = CELL_ENGINE_HEAD + "\n\n".join(parts)
    spec_cell = ("# 5. The combination table (settings of every dial and their values), built from the server's replay settings\n"
                 "SPEC_JSON = r'''" + json.dumps(spec, separators=(",", ":")) + "'''\n")
    b64, sha, files = pack_code()
    code_cell = ("# 5b. The strategy's real replay code, packed (no download). It records the market tape of a day from the API ticks.\n"
                 "# Files inside (" + str(len(files)) + "): " + ", ".join(f.replace("app/", "", 1) for f in files) + "\n"
                 "CODE_SHA256 = \"" + sha + "\"\nCODE_B64 = \"\"\"\n" + b64 + "\n\"\"\"\n")
    settings = CELL_SETTINGS.replace('EMBEDDED_TOKEN = ""', f'EMBEDDED_TOKEN = "{token}"' if token else 'EMBEDDED_TOKEN = ""', 1)
    cells = [nb_cell("markdown", CELL_INTRO), nb_cell("code", settings), nb_cell("code", CELL_GPU), nb_cell("code", CELL_INPUT),
             nb_cell("code", engine), nb_cell("code", spec_cell), nb_cell("code", code_cell), nb_cell("code", CELL_TAPES), nb_cell("code", CELL_RUN_SETUP), nb_cell("code", CELL_RUN),
             nb_cell("code", CELL_RESULT)]
    return {"cells": cells, "metadata": {"accelerator": "GPU", "colab": {"provenance": [], "gpuType": "T4"},
                                         "kernelspec": {"display_name": "Python 3", "name": "python3"}, "language_info": {"name": "python"}},
            "nbformat": 4, "nbformat_minor": 5}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(HERE, "replay_gpu.ipynb"))
    ap.add_argument("--with-token", help="file holding the token (private copy; never commit the result)")
    a = ap.parse_args()
    token = ""
    if a.with_token:
        token = open(a.with_token).read().strip()
        if not re.fullmatch(r"[A-Za-z0-9_\-]{24,100}", token):
            sys.exit("token file does not hold a plain token")
    nb = build(token)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(nb, f, indent=1, ensure_ascii=False)
    if token:
        os.chmod(a.out, 0o600)
    print("written", a.out, os.path.getsize(a.out) // 1024, "KB")


if __name__ == "__main__":
    main()
