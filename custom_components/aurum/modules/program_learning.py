"""
AURUM – Program Learning
========================
Learns how long a startup-detection machine runs, how much energy it takes
and the shape of its load (15-minute means), from its finished programs.

AURUM sees only the power, not the program selected at the machine, so it
learns per machine: from the last runs it takes a cautious mix (a duration
that covers most of them), not one curve per program.

Everything lives in the device dict and in plain JSON types, so the
persistence manager saves it as it is. Moments are epoch seconds: the time
between two of them is right across a clock change too.
"""

import math
from datetime import datetime
from statistics import median

BLOCK_S = 900            # one block of the load shape
MAX_RUNS = 10            # runs kept per machine
MIN_RUNS = 3             # runs needed before the values are used
DEADLINE_MARGIN = 1.15   # on the learned duration, for deadlines
MIN_RUN_S = 600          # shorter: aborted, not a program
MIN_COVERAGE = 0.9       # share of the run that must have been observed
MIN_BLOCK_COVERAGE = 0.5
MIN_MAX_GAP_S = 180      # readings further apart: not observed in between
_MAX_BLOCKS = 200        # sanity limit for restored data (50 h)

# Why the last finished run was not learned.
SKIP_MAX_RUNTIME = "max_runtime"      # ended by Max runtime, real end unknown
SKIP_INTERRUPTED = "interrupted"      # plug off before the finish
SKIP_GAPS = "missing_readings"
SKIP_TOO_SHORT = "too_short"


def applies(dev):
    """Only machines under startup detection with a power sensor: without
    one the 'reading' is the nominal power, on or off."""
    return bool(dev.get("startup_detection") and dev.get("power_entity"))


# ── Recording a run ───────────────────────────────────────────────


def _new_run(start):
    return {
        "start": start,       # sd_running_since: identifies the run
        "last": start,        # last known reading
        "end": None,          # last moment the program was active
        "off_from": None,     # below sd_off_power without a break since
        "plug_off": None,     # last time the plug was seen off (once active)
        "blocks": [],         # [[Wh, observed s], ...] up to "end"
        "quiet": [],          # the same, after "end": may be the finish
    }


def _add(blocks, start, t0, t1, watts):
    """Book a reading for t0..t1, split at the block borders."""
    while t0 < t1:
        idx = int((t0 - start) // BLOCK_S)
        stop = min(t1, start + (idx + 1) * BLOCK_S)
        while len(blocks) <= idx:
            blocks.append([0.0, 0.0])
        blocks[idx][0] += watts * (stop - t0) / 3600
        blocks[idx][1] += stop - t0
        t0 = stop


def observe(dev, now, switch_on, watts, max_gap_s):
    """One reading of a RUNNING program (call it every cycle).

    switch_on: True, False, or None while the plug is unreachable.
    watts: None while the power sensor has no value.

    A quiet phase counts to the program only once it is active again, so
    the finish time at standby is not part of what is learned.
    """
    since = dev.get("sd_running_since")
    if since is None:
        return
    start = since.timestamp()
    run = dev.get("sd_learn_run")
    if not run or run["start"] != start:
        run = dev["sd_learn_run"] = _new_run(start)
    t = now.timestamp()
    if switch_on is None or (switch_on and watts is None) or t <= run["last"]:
        return
    if not switch_on:
        watts = 0
        if run["end"] is not None:
            # Before that, the plug may just be slow to report its start.
            run["plug_off"] = t
    gap = t - run["last"] > max_gap_s
    if not gap:
        _add(run["quiet"], start, run["last"], t, max(0, watts))
    if gap or watts >= dev["sd_finish_power"]:
        # Active until now. After a gap nobody knows when it became quiet:
        # assume the later end, the coverage check decides if it is usable.
        for idx, (wh, secs) in enumerate(run["quiet"]):
            while len(run["blocks"]) <= idx:
                run["blocks"].append([0.0, 0.0])
            run["blocks"][idx][0] += wh
            run["blocks"][idx][1] += secs
        run["quiet"] = []
        run["end"] = t
    if watts < dev["sd_off_power"] and not gap:
        if run["off_from"] is None:
            run["off_from"] = t
    else:
        run["off_from"] = None
    run["last"] = t


def finish(dev, reason):
    """The program has finished: learn it, or note why not.

    Returns the learned run or None (dev["sd_learn_skip"] has the reason).
    """
    run, dev["sd_learn_run"] = dev.get("sd_learn_run"), None
    dev["sd_learn_open"] = None
    learned, skip = _evaluate(dev, run, reason)
    dev["sd_learn_skip"] = skip
    if learned is None:
        return None
    dev["sd_learned_runs"] = (dev["sd_learned_runs"] + [learned])[-MAX_RUNS:]
    if dev["sd_off_power"] > 0:
        # The machine may dry on: its real end follows (real_off).
        dev["sd_learn_open"] = "wait" if run["off_from"] is None else "off"
    return learned


def _evaluate(dev, run, reason):
    if run and run["plug_off"] is not None:
        # Done, or cut off in the middle? The finish time at standby would
        # have told, but the plug went off before it was over.
        return None, SKIP_INTERRUPTED
    if reason == "max_runtime":
        return None, SKIP_MAX_RUNTIME
    if not run or run["end"] is None:
        return None, SKIP_TOO_SHORT
    length = run["end"] - run["start"]
    if length < MIN_RUN_S:
        return None, SKIP_TOO_SHORT
    blocks = run["blocks"]
    if sum(b[1] for b in blocks) < MIN_COVERAGE * length:
        return None, SKIP_GAPS
    n_full = int(length // BLOCK_S)
    if len(blocks) < n_full or any(
            b[1] < MIN_BLOCK_COVERAGE * BLOCK_S for b in blocks[:n_full]):
        return None, SKIP_GAPS
    # The last, partial block counts from half a block on.
    tail = blocks[n_full:n_full + 1]
    shape = blocks[:n_full]
    if tail and tail[0][1] > 0 and (
            not shape or tail[0][1] >= MIN_BLOCK_COVERAGE * BLOCK_S):
        shape = shape + tail
    end = max(run["end"], run["off_from"] or 0)
    return {
        "end": datetime.fromtimestamp(end).isoformat(timespec="seconds"),
        "min": round((end - run["start"]) / 60, 1),
        "wh": round(sum(b[0] for b in blocks)),
        "w": [round(b[0] * 3600 / b[1]) for b in shape],
    }, None


def real_off(dev, off_at, since_finish_s, max_gap_s):
    """The machine went off at off_at, since_finish_s after the program
    finish: the run just learned lasted until then."""
    state, dev["sd_learn_open"] = dev.get("sd_learn_open"), None
    if not state or not dev["sd_learned_runs"]:
        return
    if state == "off" and since_finish_s <= max_gap_s:
        return  # was off before the finish already, end known
    last = dict(dev["sd_learned_runs"][-1])
    more = (off_at.timestamp()
            - datetime.fromisoformat(last["end"]).timestamp())
    if more <= 0:
        return
    last["min"] = round(last["min"] + more / 60, 1)
    last["end"] = off_at.isoformat(timespec="seconds")
    dev["sd_learned_runs"] = dev["sd_learned_runs"][:-1] + [last]


# ── Using what was learned ────────────────────────────────────────


def _upper_quartile(values):
    """The value three quarters of the runs do not exceed (an existing
    run, never an interpolated one)."""
    ordered = sorted(values)
    return ordered[math.ceil(0.75 * len(ordered)) - 1]


def summary(dev):
    """The learned values, or None below MIN_RUNS runs."""
    runs = dev.get("sd_learned_runs") or []
    if len(runs) < MIN_RUNS:
        return None
    n_blocks = _upper_quartile([len(r["w"]) for r in runs])
    # At least one run is this long, so no median is empty.
    long_runs = [r["w"] for r in runs if len(r["w"]) >= n_blocks]
    duration = _upper_quartile([r["min"] for r in runs])
    return {
        "duration_min": round(duration),
        "planned_min": math.ceil(duration * DEADLINE_MARGIN),
        "energy_wh": round(median(r["wh"] for r in runs)),
        "profile_w": [
            round(median(w[i] for w in long_runs)) for i in range(n_blocks)],
    }


def published(dev):
    """What the sensor and the diagnostics show, None if nothing is
    learned for this device."""
    if not applies(dev):
        return None
    out = {
        "runs": len(dev.get("sd_learned_runs") or []),
        "runs_needed": MIN_RUNS,
        "duration_min": None,
        "planned_min": None,
        "energy_wh": None,
        "profile_w": None,
        "last_run_skipped": dev.get("sd_learn_skip"),
    }
    out.update(summary(dev) or {})
    return out


def planned_runtime_min(dev):
    """Minutes a deadline has to allow for the pending program: the longer
    of the configured duration and the learned one with its margin. So
    learning can only make a program start earlier, never too late."""
    configured = dev.get("estimated_runtime", 0) or 0
    learned = summary(dev) if applies(dev) else None
    return max(configured, learned["planned_min"] if learned else 0)


# ── Restore ───────────────────────────────────────────────────────


def _number(value, low=0.0, high=1e9):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and low <= value <= high)


def _valid_run(run):
    if not isinstance(run, dict):
        return False
    try:
        datetime.fromisoformat(run.get("end"))
    except (TypeError, ValueError):
        return False
    shape = run.get("w")
    return (_number(run.get("min"), 1, _MAX_BLOCKS * BLOCK_S / 60)
            and _number(run.get("wh"))
            and isinstance(shape, list) and 0 < len(shape) <= _MAX_BLOCKS
            and all(_number(w) for w in shape))


def _valid_blocks(blocks):
    return (isinstance(blocks, list) and len(blocks) <= _MAX_BLOCKS
            and all(isinstance(b, list) and len(b) == 2
                    and all(_number(v) for v in b) for b in blocks))


def _valid_open_run(run):
    return (isinstance(run, dict) and set(run) == set(_new_run(0))
            and all(_number(run[k], high=1e11) for k in ("start", "last"))
            and all(run[k] is None or _number(run[k], high=1e11)
                    for k in ("end", "off_from", "plug_off"))
            and _valid_blocks(run["blocks"]) and _valid_blocks(run["quiet"]))


def sanitize(dev):
    """Drop restored learning data that is not usable (edited or damaged
    state file) instead of failing on it every cycle."""
    runs = dev.get("sd_learned_runs")
    dev["sd_learned_runs"] = [
        r for r in (runs if isinstance(runs, list) else [])
        if _valid_run(r)][-MAX_RUNS:]
    if not _valid_open_run(dev.get("sd_learn_run")):
        dev["sd_learn_run"] = None
    if dev.get("sd_learn_open") not in ("wait", "off"):
        dev["sd_learn_open"] = None
    if not isinstance(dev.get("sd_learn_skip"), str):
        dev["sd_learn_skip"] = None
