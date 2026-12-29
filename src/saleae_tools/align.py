"""Compare a simulation with a sampled capture, each timed from its own anchor edge.

Inputs are ``vcdread.Signal`` bits in integer femtoseconds. Each trace has its
anchor time subtracted, and the two are compared over ``[start, end)``: the
start is included, the end is not. A *binary edge* is a change from 0 to 1 or
from 1 to 0; a first value, and a change from or to ``x`` / ``z``, is not one.

Without a clock, levels must be equal and edges must pair one to one, in order,
with the same direction, no more than the tolerance apart (inclusive). An edge
inside the window may pair with one just outside it, so jitter across a
boundary passes. A pulse that only one side has fails however narrow it is: the
tolerance bounds how far an edge moves and is not a glitch filter.

With a clock (the simulation's), each active edge at ``t`` in the window reads
both traces at ``p = t - setup``, for every ``p`` after the start. The value
read is the one held just before ``p``, so a change at the same time as ``p``,
such as a register updating on its own clock edge, is not seen.

The first discrepancy is the earliest one. Without a clock, an unknown also
stands in for a failure up to a tolerance before it, on the same signal pair,
that an edge inside the unknown could explain.

A capture ``x``, ``z``, gap or missing span anywhere in the window fails as
``capture_unknown``: the logic there was not observed. A simulation unknown
fails as ``sim_unknown`` wherever its value is needed: the whole window without
a clock, the sample points (and the clock itself) with one.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass

from saleae_tools.vcdread import Signal, Trace

_BINARY = ("0", "1")


@dataclass
class Discrepancy:
    """The first way the traces differ. Times are femtoseconds from the anchors.

    ``sim_fs`` and ``capture_fs`` differ only for an ``edge_shift``, where each
    is that side's own edge. ``index`` is the signal pair, None for the clock.
    """

    reason: str
    index: int | None
    sim_fs: int
    capture_fs: int
    expected: str | None = None
    observed: str | None = None


@dataclass
class Comparison:
    """The verdict. ``reason`` is None for a match.

    ``anchors`` are each trace's own anchor time (simulation, capture), None
    where that side has no such edge. ``compared`` counts paired edges, or
    with a clock, sample points.
    """

    anchors: tuple[int | None, int | None]
    reason: str | None = None
    window: tuple[int, int] | None = None
    compared: int = 0
    first: Discrepancy | None = None


def anchor_time(signal: Signal, rising: bool, occurrence: int) -> int | None:
    """The time of the ``occurrence``-th binary edge of one polarity, or None."""
    times = _edges(signal, rising)
    return times[occurrence - 1] if len(times) >= occurrence else None


def _edges(signal: Signal, rising: bool | None = None) -> list[int]:
    """Times of the binary edges: all of them, or one polarity."""
    return [
        signal.times[i]
        for i in range(1, len(signal.values))
        if signal.values[i - 1] in _BINARY
        and signal.values[i] in _BINARY
        and (rising is None or (signal.values[i] == "1") is rising)
    ]


def _shift(trace: Trace, origin: int) -> Trace:
    return Trace(
        trace.start - origin,
        trace.end - origin,
        [Signal([t - origin for t in s.times], s.values) for s in trace.signals],
    )


def _at(signal: Signal, time: int) -> str:
    """The value from ``time`` on."""
    i = bisect_right(signal.times, time) - 1
    return signal.values[i] if i >= 0 else "x"


def _before(signal: Signal, time: int) -> str:
    """The value held just before ``time``."""
    i = bisect_left(signal.times, time) - 1
    return signal.values[i] if i >= 0 else "x"


def _first_unknown(trace: Trace, signal: Signal, start: int, end: int) -> int | None:
    """The first instant in ``[start, end)`` with no binary value, or None."""
    if start < trace.start or _at(signal, start) not in _BINARY:
        return start
    for i in range(bisect_right(signal.times, start), bisect_left(signal.times, end)):
        if signal.values[i] not in _BINARY:
            return signal.times[i]
    return max(start, trace.end) if trace.end < end else None


@dataclass
class _Edges:
    times: list[int]
    values: list[str]  # the level each edge goes to
    first: int  # [first, last) are the edges inside the window
    last: int

    @classmethod
    def of(cls, signal: Signal, start: int, end: int) -> _Edges:
        times = _edges(signal)
        values = [_at(signal, t) for t in times]
        return cls(times, values, bisect_left(times, start), bisect_left(times, end))


@dataclass
class _Pairing:
    """Simulation edge ``i`` paired with capture edge ``i + offset``."""

    pairs: list[tuple[int, int]]  # (sim time, capture time) of the good pairs
    failed: tuple[int, int] | None  # (sim index, capture index) of the first bad one
    failed_at: int = 0


def _pair(sim: _Edges, cap: _Edges, offset: int, tolerance: int) -> _Pairing:
    """Require every edge inside the window, on either side, to have its partner."""
    pairs: list[tuple[int, int]] = []
    for i in range(min(sim.first, cap.first - offset), max(sim.last, cap.last - offset)):
        j = i + offset
        sim_inside = sim.first <= i < sim.last
        cap_inside = cap.first <= j < cap.last
        if not (sim_inside or cap_inside):
            continue
        has_sim, has_cap = 0 <= i < len(sim.times), 0 <= j < len(cap.times)
        if (
            has_sim
            and has_cap
            and sim.values[i] == cap.values[j]
            and abs(sim.times[i] - cap.times[j]) <= tolerance
        ):
            pairs.append((sim.times[i], cap.times[j]))
            continue
        inside = [sim.times[i]] if sim_inside else []
        inside += [cap.times[j]] if cap_inside else []
        return _Pairing(pairs, (i, j), min(inside))
    return _Pairing(pairs, None)


def _best_pairing(sim: _Edges, cap: _Edges, tolerance: int) -> _Pairing:
    """Pair edges in order: try each partner the first edge inside the window can have.

    When none works, the one that gets furthest names the discrepancy.
    """
    starts = []
    if sim.first < sim.last:
        starts.append((sim.times[sim.first], sim, cap, sim.first, 1))
    if cap.first < cap.last:
        starts.append((cap.times[cap.first], cap, sim, cap.first, -1))
    if not starts:
        return _Pairing([], None)
    time, mine, other, index, sign = min(starts, key=lambda s: s[0])
    low = bisect_left(other.times, time - tolerance)
    high = bisect_right(other.times, time + tolerance)
    partners = sorted(
        (j for j in range(low, high) if other.values[j] == mine.values[index]),
        key=lambda j: abs(other.times[j] - time),
    )
    offsets = [sign * (j - index) for j in partners]
    offsets.append(cap.first - sim.first)  # in order of appearance, to report a shift
    best: _Pairing | None = None
    for offset in offsets:
        pairing = _pair(sim, cap, offset, tolerance)
        if pairing.failed is None:
            return pairing
        if best is None or pairing.failed_at > best.failed_at:
            best = pairing
    assert best is not None
    return best


def _edge_failure(
    index: int, pairing: _Pairing, sim: _Edges, cap: _Edges, sim_sig: Signal, cap_sig: Signal
) -> Discrepancy:
    assert pairing.failed is not None
    i, j = pairing.failed
    has_sim, has_cap = 0 <= i < len(sim.times), 0 <= j < len(cap.times)
    if (
        has_sim
        and has_cap
        and sim.values[i] == cap.values[j]
        and sim.last - sim.first == cap.last - cap.first
    ):
        return Discrepancy(
            "edge_shift", index, sim.times[i], cap.times[j], sim.values[i], cap.values[j]
        )
    sim_inside = sim.first <= i < sim.last
    cap_inside = cap.first <= j < cap.last
    if sim_inside and (not cap_inside or sim.times[i] <= cap.times[j]):
        time = sim.times[i]
        return Discrepancy(
            "missing_transition", index, time, time, sim.values[i], _at(cap_sig, time)
        )
    time = cap.times[j]
    return Discrepancy("extra_transition", index, time, time, _at(sim_sig, time), cap.values[j])


def _level_failure(
    index: int,
    sim: Signal,
    cap: Signal,
    pairs: list[tuple[int, int]],
    start: int,
    end: int,
    hidden: Sequence[set[int]],
) -> Discrepancy | None:
    """The first binary level difference that no pair's own shift explains.

    One starting at a time in ``hidden`` may be explained by an unknown.
    """
    opens = [min(pair) for pair in pairs]
    closes = [max(pair) for pair in pairs]
    times = {start}
    for signal in (sim, cap):
        times.update(
            signal.times[bisect_right(signal.times, start) : bisect_left(signal.times, end)]
        )
    for time in sorted(times):
        if any(time in edges for edges in hidden):
            continue
        expected, observed = _at(sim, time), _at(cap, time)
        if expected == observed or expected not in _BINARY or observed not in _BINARY:
            continue
        i = bisect_right(opens, time) - 1
        if i < 0 or time >= closes[i]:
            return Discrepancy("level_mismatch", index, time, time, expected, observed)
    return None


Found = list[tuple[tuple[int, int, int], Discrepancy]]  # (time, rank, signal), discrepancy


def _unknown(reason: str, index: int, time: int, sim: Trace, cap: Trace) -> Discrepancy:
    """An unknown with what each side holds there; past a trace's span it holds ``x``."""
    expected, observed = (
        _at(trace.signals[index], time) if trace.start <= time < trace.end else "x"
        for trace in (sim, cap)
    )
    return Discrepancy(reason, index, time, time, expected, observed)


def _obscured(failure: Discrepancy, unknown: Discrepancy, tolerance: int) -> bool:
    """Whether an edge hidden in ``unknown`` could be the partner ``failure`` lacks."""
    if unknown.reason == "capture_unknown":
        lacking, edge = "missing_transition", failure.sim_fs
    else:
        lacking, edge = "extra_transition", failure.capture_fs
    return failure.reason in (lacking, "edge_shift") and edge >= unknown.sim_fs - tolerance


def _by_tolerance(
    sim: Trace, cap: Trace, count: int, start: int, end: int, tolerance: int
) -> tuple[int, Found]:
    compared = 0
    found: Found = []
    for index in range(count):
        sim_sig, cap_sig = sim.signals[index], cap.signals[index]
        unknowns: list[Discrepancy] = []
        # Edges of the known side that a partner inside the unknown could explain.
        hidden: list[set[int]] = []
        for reason, trace, signal, known, rank in (
            ("capture_unknown", cap, cap_sig, sim_sig, 0),
            ("sim_unknown", sim, sim_sig, cap_sig, 1),
        ):
            if (time := _first_unknown(trace, signal, start, end)) is not None:
                unknown = _unknown(reason, index, time, sim, cap)
                unknowns.append(unknown)
                found.append(((time, rank, index), unknown))
                hidden.append({t for t in _edges(known) if time - tolerance <= t <= time})
        sim_edges = _Edges.of(sim_sig, start, end)
        cap_edges = _Edges.of(cap_sig, start, end)
        pairing = _best_pairing(sim_edges, cap_edges, tolerance)
        compared += len(pairing.pairs)
        if pairing.failed is not None:
            failure = _edge_failure(index, pairing, sim_edges, cap_edges, sim_sig, cap_sig)
            if not any(_obscured(failure, unknown, tolerance) for unknown in unknowns):
                found.append(((pairing.failed_at, 2, index), failure))
        if level := _level_failure(index, sim_sig, cap_sig, pairing.pairs, start, end, hidden):
            found.append(((level.sim_fs, 3, index), level))
    return compared, found


def _by_clock(
    sim: Trace,
    cap: Trace,
    count: int,
    start: int,
    end: int,
    clock: Signal,
    rising: bool,
    setup: int,
) -> tuple[int, Found]:
    found: Found = []
    if (time := _first_unknown(sim, clock, start, end)) is not None:
        held = _at(clock, time) if time < sim.end else "x"
        found.append(((time, 1, -1), Discrepancy("sim_unknown", None, time, time, held)))
    samples = [
        edge - setup for edge in _edges(clock, rising) if start < edge - setup and edge < end
    ]
    for index in range(count):
        sim_sig, cap_sig = sim.signals[index], cap.signals[index]
        if (time := _first_unknown(cap, cap_sig, start, end)) is not None:
            found.append(((time, 0, index), _unknown("capture_unknown", index, time, sim, cap)))
        for time in samples:
            expected, observed = _before(sim_sig, time), _before(cap_sig, time)
            if expected not in _BINARY:
                reason = "sim_unknown"
            elif observed not in _BINARY:
                reason = "capture_unknown"
            elif expected != observed:
                reason = "level_mismatch"
            else:
                continue
            values = (expected, observed)
            found.append(((time, 2, index), Discrepancy(reason, index, time, time, *values)))
            break
    return len(samples), found


def compare(
    sim: Trace,
    cap: Trace,
    anchors: Sequence[Signal],
    *,
    rising: bool,
    occurrence: int,
    after: int,
    window: int | None,
    tolerance: int = 0,
    clock: Signal | None = None,
    clock_rising: bool = True,
    setup: int = 0,
) -> Comparison:
    """Compare ``sim.signals[i]`` with ``cap.signals[i]`` for every ``i``.

    ``anchors`` is the (simulation, capture) anchor signal. The window starts
    ``after`` femtoseconds from the anchor and lasts ``window``; with no
    ``window`` it ends where the first of the two traces does. ``clock`` is a
    simulation signal in its own trace's time; without it ``tolerance`` applies.
    """
    at = (
        anchor_time(anchors[0], rising, occurrence),
        anchor_time(anchors[1], rising, occurrence),
    )
    if at[0] is None or at[1] is None:
        return Comparison(at, "missing_anchor")
    sim, cap = _shift(sim, at[0]), _shift(cap, at[1])
    end = min(sim.end, cap.end) if window is None else after + window
    if end <= after:
        return Comparison(at, "no_overlap")
    count = len(sim.signals)
    if clock is None:
        compared, found = _by_tolerance(sim, cap, count, after, end, tolerance)
    else:
        shifted = Signal([t - at[0] for t in clock.times], clock.values)
        compared, found = _by_clock(sim, cap, count, after, end, shifted, clock_rising, setup)
    result = Comparison(at, window=(after, end), compared=compared)
    if found:
        result.first = min(found, key=lambda item: item[0])[1]
        result.reason = result.first.reason
    elif clock is not None and not compared:
        result.reason = "no_samples"
    return result
