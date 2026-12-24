# U1 guardrails

Three layers of protection for multi-color prints on the **Snapmaker U1** (4-head toolchanger, Klipper + Moonraker),
built after real failures on our own printer:

1. **Before printing: G-code audit** (`gcode_audit/calidad.py`, `gcode_audit/queue_watch.py`).
   Catches slicer bugs that crash or scratch U1 prints *before* they start, by reading the G-code that actually
   reaches the printer:
   - prime tower with *No sparse layers*: the nozzle drops to the tower height while the part is already taller
     → head crashes into the part (`enable_prime_tower/no_sparse_layers`, ERROR);
   - last toolchange travel to the tower at the height of the last layer → scratches the top surface
     (`toolchange_final`, Snapmaker Orca 2.4.1; fixed in 2.4.2);
   - ooze-prevention cooldown below Klipper's `min_extrude_temp` (170 °C) → print cancelled mid-way (`cooldown`);
   - part-cooling fan changes in the middle of a layer (the U1 firmware runs the fan ~4 s early).
   `queue_watch.py` polls Moonraker every 2 min, audits every new or changed G-code in the job queue or in the
   gcodes folder, and sends one [ntfy](https://ntfy.sh) alert per file version when it finds an ERROR.
   It only reads: it never moves, pauses or deletes anything.
2. **Risk plan** (`gcode_audit/risk_plan.py`): which layers to watch and when: first layers, the layer where the
   fan turns on, bridges longer than 30 mm, and the first use of each toolhead, with the expected time of each layer.
3. **While printing: the watcher** (`vigia/`). Every 10 s it takes a camera frame and Klipper telemetry:
   - the [Obico](https://github.com/TheSpaghettiDetective/obico-server) failure-detection model (`ml_api`, CPU-only,
     unmodified, pinned to a commit) scores the frame; Obico's prediction algorithm (EWM, short/long moving
     averages, warm-up frames) is re-implemented with its hyper-parameters;
   - signals the model cannot see: no extrusion for > 3 min with the layer stuck, active-head temperature off by
     ±10 °C, a layer stuck far beyond its expected time, and bed-area change between frames in the first layers;
   - on a critical alert: `SET_IDLE_TIMEOUT` + `PAUSE` (with `MODO=pausar`) and an urgent ntfy alert with the photo.
     If someone resumes after its pause, it logs a false alarm and stays quiet for 15 min.
   It is the only automatic actor on the printer, and the only commands it sends are `PAUSE` and `SET_IDLE_TIMEOUT`.

## Results so far (one U1, Oct–Dec 2026)

Validated on a physical U1, with the misses included:

| | |
|---|---|
| Staged pause test (failure photo injected from layer 2) | paused in ~45 s |
| Real failure caught and paused automatically | 1 |
| Real failures **missed** | 3: two first-layer detachments, one spaghetti failure (the model scored 0.00 on 370 frames) |
| False pauses | 3: two on prints with cut-out (lattice) parts, one from telemetry during the start sequence |
| G-code audit on real slices | 85 G-codes from Snapmaker Orca 2.4.1: no false positives for the tower crash rule after handling the relative Z lift (`G91`) of the toolchange |

The G-code rules are covered by tests with synthetic G-codes (`tests/`); the watcher has its own tests
(`vigia/test_vigia.py`). The queue watcher has been running on our server since 2026-11-27 and has not
flagged a real file yet.

**Known limits:** the Obico model barely sees layers 1–4 on the U1 camera angle; the first-layer change detector
catches large events (a dragged part) but not small blobs; the live watcher does not use the risk plan yet.

## Setup

Requirements: Python 3.11+ (standard library only for the G-code tools; Pillow for the watcher), Docker for the
watcher, and a U1 reachable on the LAN (Moonraker on port 7125).

```sh
# G-code audit and risk plan, no printer needed
python gcode_audit/calidad.py auditar my_print.gcode
python gcode_audit/risk_plan.py my_print.gcode

# queue watcher
MOONRAKER_URL=http://u1.local:7125 NTFY_URL=https://ntfy.sh/<your-topic> python gcode_audit/queue_watch.py

# watcher (builds Obico's ml_api from source the first time: ~10 min)
cd vigia && cp .env.example .env   # set MOONRAKER_URL, NTFY_URL, ML_API_TOKEN; MODO=observar to only alert
docker compose up -d --build

# tests
python -m unittest discover -s tests
cd vigia && python -m unittest test_vigia
```

Start the watcher with `MODO=observar` (alert only) and switch to `MODO=pausar` once it behaves on your prints.
`SENSIBILIDAD` multiplies the model's sensitivity (2 was calibrated with U1 photos). Expose the photo server
(port 8080) only on your LAN or behind authentication.

`calidad.py` can also audit Snapmaker Orca `.3mf` projects, but that path needs other modules of our toolkit
that are not part of this repo; the G-code path is self-contained. Code comments and messages are in Spanish.

## Credits and license

- Failure-detection model and prediction algorithm: [Obico](https://github.com/TheSpaghettiDetective/obico-server)
  (AGPL-3.0). Because the watcher re-implements Obico's prediction algorithm, this repository is released under the
  **GNU AGPL-3.0** (see `LICENSE`).
- Ideas and bug reports from the Snapmaker U1 community forum.
- [PrintGuard](https://github.com/oliverbravery/PrintGuard) runs next to it as a second opinion (not included).
