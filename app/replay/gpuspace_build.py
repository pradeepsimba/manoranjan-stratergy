"""
Repo-side builder of the GPU combination space (added 2026-12-27). Needs the app (`combos`, `gpusim`, `app.config`); the notebook
does not: it carries the resulting JSON spec and `gpuspace.py`.

`build_spec()` takes the dial table of `combos.DIALS` and turns every dial value into the kernel columns it changes
(by running the normal engine-settings -> kernel-settings conversion on a one-dial combination and diffing against the
baseline), so the GPU space can never mean something different from the CPU replay's dials.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List

import numpy as np

from app.replay import combos, gpusim

FIXED_DIALS = {"real_prices"}          # stays on the live value (the kernel always uses the real recorded option prices)


def build_spec() -> Dict[str, Any]:
    base_combo = combos._c("baseline")
    base = np.array(gpusim.params_row(combos.full_params(base_combo)), dtype=np.float64)
    dials: List[dict] = []
    for name, values in combos.DIALS:
        if name in FIXED_DIALS:
            continue
        b = combos._base_index(values)
        entry: Dict[str, Any] = {"name": name, "tags": [t for t, _ in values], "base": b, "cols": [], "vals": [],
                                 "changes": [ch for _, ch in values], "offsets": None}
        offsets = []
        for v, (tag, ch) in enumerate(values):
            full = combos.full_params(combos._dial_combo(f"{name}={tag}", {name: v}))
            row = np.array(gpusim.params_row(full), dtype=np.float64)
            cols = [int(c) for c in np.nonzero(row != base)[0]]
            entry["cols"].append(cols)
            entry["vals"].append([float(row[c]) for c in cols])
            offsets.append([float(full["BN_ITM_OFFSET_POINTS"]), float(full["NF_ITM_OFFSET_POINTS"])])
        if name == "itm_offset":
            entry["offsets"] = offsets
        dials.append(entry)
    costs = gpusim.default_costs()
    spec = {"np": int(base.size), "base": [float(x) for x in base], "dials": dials,
            "costs": [costs["flat"], costs["stt"], costs["txn"], costs["gst"], costs["sebi"]],
            "lots": [gpusim.LOT[0], gpusim.LOT[1]]}
    spec["hash"] = hashlib.sha1(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:10]
    return spec


def picks_to_combo(spec: Dict[str, Any], picks) -> dict:
    """A combination of `combos` (for a CPU re-check of a GPU result) from the dial values of one GPU row."""
    idx = {d["name"]: int(picks[i]) for i, d in enumerate(spec["dials"])}
    return combos._dial_combo("gpu", idx)
