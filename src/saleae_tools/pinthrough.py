"""Offline pin-through check for bring-up stage 1 (``docs/bringup.md``).

The first design programmed into the FPGA is a registered pin-through stub:
``uo_out_0`` follows ``ui_in_0`` through a register clocked by ``clk`` and
cleared by ``rst_n``. No stock Logic 2 analyzer checks that, so this module
reads the exports and answers two questions, each as a count plus the first
mismatch:

* **Reset enforcement.** The output produced by an active clock edge taken
  while reset is asserted is ``reset_level``.
* **Registered tracking.** The output read just before an active edge equals
  the input sampled ``latency`` active edges earlier, once the ``latency``
  edges in between were all taken out of reset and with enable asserted.

Clock-to-out is accounted for by reading each edge's output *strictly before
the next active edge*, so it has had a whole clock period to settle. A
capture that shows the output moving a few nanoseconds after its edge and a
synthetic export that moves it on the edge's own timestamp therefore read
the same. Input, reset and enable are read strictly before each edge too,
which is what a register on that edge captures: a change landing on the
edge itself counts from the next edge. The last edge of a chunk has no later
edge to settle before, so its output is never read.

Enable: an edge taken while enable is deasserted is not a pipeline step, and
tracking is only checked across steps, so a DUT that holds its registers while
disabled and one that keeps shifting both pass. A disabled edge's output is
never compared. An asynchronous reset assertion between the input sample and
the output read clears the tracking history, even when reset releases between
clock edges.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass

from saleae_tools.binexport import DigitalChunk, DigitalExport

EDGES = ("rising", "falling")


@dataclass
class Mismatch:
    """The first output that differed from what was expected.

    ``edge`` is the active edge, within chunk ``chunk``, just before which the
    output was read at ``time_s``. ``source_edge`` is the edge whose input was
    expected (``kind="tracking"``) or the edge that was taken in reset
    (``kind="reset"``), at ``source_time_s``.
    """

    kind: str
    chunk: int
    edge: int
    time_s: float
    expected: int
    actual: int
    source_edge: int
    source_time_s: float


@dataclass
class Result:
    """Counts over every chunk pair; ``passed`` needs a check and no mismatch."""

    active_edges: int = 0  # every active clock edge in the shared spans
    reset_checks: int = 0
    tracking_checks: int = 0
    mismatches: int = 0
    first_mismatch: Mismatch | None = None

    @property
    def checked_edges(self) -> int:
        return self.reset_checks + self.tracking_checks

    @property
    def passed(self) -> bool:
        return self.first_mismatch is None and self.checked_edges > 0


def _before(chunk: DigitalChunk, t: float) -> int:
    """Level of ``chunk`` strictly before ``t``; ``level_at`` applies a transition at ``t``."""
    return chunk.initial_state ^ (bisect_left(chunk.transitions, t) & 1)


def check(
    clk: DigitalExport,
    input: DigitalExport,
    output: DigitalExport,
    reset: DigitalExport,
    enable: DigitalExport | None = None,
    *,
    edge: str = "rising",
    latency: int = 1,
    reset_active_high: bool = False,
    reset_level: int = 0,
    enable_active_high: bool = True,
) -> Result:
    """Check reset enforcement and registered tracking. Chunks are paired by
    index and each pair is checked alone over its shared span.

    ``edge`` is the active clock edge and ``latency`` the number of register
    stages from input to output. ``reset`` is active low and ``enable``
    active high unless inverted; ``enable`` may be None, when every edge out
    of reset is a step.

    A capture with no checked edge does not pass: an idle or unclocked
    capture, or one that never leaves reset or disable for long enough, has
    shown nothing. Raises ``ValueError`` on a bad option or on exports whose
    chunk counts differ.
    """
    if edge not in EDGES:
        raise ValueError("edge must be rising or falling")
    if latency < 1:
        raise ValueError("latency must be >= 1")
    if reset_level not in (0, 1):
        raise ValueError("reset_level must be 0 or 1")
    exports = [clk, input, output, reset] + ([enable] if enable is not None else [])
    if len({len(e.chunks) for e in exports}) != 1:
        raise ValueError("channel exports have different chunk counts")
    active = 1 if edge == "rising" else 0
    asserted = 1 if reset_active_high else 0
    deasserted = 0 if enable_active_high else 1
    result = Result()
    for i, ck in enumerate(clk.chunks):
        ci, co, cr = input.chunks[i], output.chunks[i], reset.chunks[i]
        ce = None if enable is None else enable.chunks[i]
        chunks = [ck, ci, co, cr] + ([ce] if ce is not None else [])
        begin = max(c.begin_time for c in chunks)
        end = min(c.end_time for c in chunks)
        times = [
            t
            for k, t in enumerate(ck.transitions)
            if begin < t <= end and (ck.initial_state ^ ((k + 1) & 1)) == active
        ]
        result.active_edges += len(times)
        sampled = [_before(ci, t) for t in times]
        reset_transitions = [bisect_left(cr.transitions, t) for t in times]
        in_reset = [(cr.initial_state ^ (count & 1)) == asserted for count in reset_transitions]
        # Steps in a row ending at edge j - 1; at least ``latency`` of them
        # means every edge in the window is a step, so j - latency is in range.
        consecutive_steps = 0
        # The output read just before edge j was produced by edge j - 1.
        for j in range(1, len(times)):
            enabled = ce is None or _before(ce, times[j - 1]) != deasserted
            consecutive_steps = consecutive_steps + 1 if enabled and not in_reset[j - 1] else 0
            tracking_source = j - latency
            if in_reset[j - 1]:
                kind, expected, source = "reset", reset_level, j - 1
            elif (
                consecutive_steps >= latency
                # Any reset transition after a valid sample invalidates it,
                # including a full pulse before the read.
                and reset_transitions[tracking_source] == reset_transitions[j]
            ):
                kind, expected, source = "tracking", sampled[tracking_source], tracking_source
            else:
                continue
            if kind == "reset":
                result.reset_checks += 1
            else:
                result.tracking_checks += 1
            seen = _before(co, times[j])
            if seen != expected:
                result.mismatches += 1
                if result.first_mismatch is None:
                    result.first_mismatch = Mismatch(
                        kind=kind,
                        chunk=i,
                        edge=j,
                        time_s=times[j],
                        expected=expected,
                        actual=seen,
                        source_edge=source,
                        source_time_s=times[source],
                    )
    return result
