"""Offline SPI decoding of digital exports, independent of Logic 2."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise

from saleae_tools.binexport import DigitalChunk, DigitalExport
from saleae_tools.timing import validate_limit

#: The per-transaction intervals a ``--min-<name>`` limit can bound, in report order.
INTERVALS = (
    "sclk_high",
    "sclk_low",
    "cs_lead",
    "cs_lag",
    "mosi_setup",
    "mosi_hold",
    "miso_setup",
    "miso_hold",
)


@dataclass
class Minimum:
    """The shortest occurrence of one interval in a transaction, and where it is.

    ``at_s`` is the time of the SCLK edge the interval is measured from or
    to. Both are None when the transaction holds no such interval.
    ``lower_bound`` marks a setup or hold with no data change inside the
    transaction on that side of the edge: the value reaches only to the CS
    edge, and the true interval is ``min_s`` or longer.
    """

    min_s: float | None = None
    at_s: float | None = None
    lower_bound: bool = False

    def add(self, value: float, at: float, *, lower_bound: bool = False) -> None:
        """Keep the shortest value; of two equal values the measured one beats a lower bound."""
        if self.min_s is None or (value, lower_bound) < (self.min_s, self.lower_bound):
            self.min_s, self.at_s, self.lower_bound = value, at, lower_bound


@dataclass
class Violation:
    """A transaction that does not meet one ``--min-<interval>`` limit.

    ``observed_s`` and ``at_s`` are None when the transaction never observed
    the interval, and ``transaction`` is None when nothing was decoded at all.
    """

    transaction: int | None
    interval: str
    limit_s: float
    observed_s: float | None
    at_s: float | None
    lower_bound: bool = False


@dataclass
class Transaction:
    start_s: float  # CS assertion (or start of the shared span if already asserted)
    end_s: float  # CS deassertion
    mosi: list[int] = field(default_factory=list)
    miso: list[int] | None = None
    leftover_bits: int = 0  # trailing sampled bits that did not fill a word
    #: Per :data:`INTERVALS` entry, the shortest inside this transaction.
    timing: dict[str, Minimum] = field(default_factory=lambda: _minima())


@dataclass
class Decoded:
    transactions: list[Transaction] = field(default_factory=list)
    truncated: int = 0  # transactions cut off by a chunk end; never decoded

    @property
    def leftover_bits(self) -> int:
        return sum(t.leftover_bits for t in self.transactions)


def _minima() -> dict[str, Minimum]:
    return {name: Minimum() for name in INTERVALS}


def _words(bits: list[int], width: int, msb_first: bool) -> tuple[list[int], int]:
    n = len(bits) // width
    out = []
    for w in range(n):
        word = bits[w * width : (w + 1) * width]
        if msb_first:
            word = word[::-1]
        out.append(sum(b << k for k, b in enumerate(word)))
    return out, len(bits) - n * width


def decode(
    sclk: DigitalExport,
    mosi: DigitalExport,
    miso: DigitalExport | None,
    cs_n: DigitalExport,
    *,
    mode: int = 0,
    bits: int = 8,
    msb_first: bool = True,
    cs_active_low: bool = True,
) -> Decoded:
    """Decode SPI transactions. Chunks are paired by index; each is decoded alone.

    A transaction runs from CS assertion to deassertion; the shared span of the
    paired chunks bounds it. Data is sampled on the SCLK edge below::

        mode  CPOL  CPHA  sampling edge
        0     0     0     rising  (leading)
        1     0     1     falling (trailing)
        2     1     0     falling (leading)
        3     1     1     rising  (trailing)

    A transaction still asserted at the end of the shared span is counted in
    ``truncated`` instead of being decoded from missing data.

    Each transaction also carries ``timing``, the shortest of every interval
    in :data:`INTERVALS` inside it. SCLK edges and data changes count only
    when they fall strictly inside the transaction, the window the sampling
    edges come from, so the idle time around a transaction changes nothing::

        sclk_high, sclk_low   a pulse whose two edges are both inside
        cs_lead               CS assertion to the first SCLK edge
        cs_lag                the last SCLK edge to CS deassertion
        mosi_setup, miso_setup   last data change at or before a sampling
                                 edge, to that edge
        mosi_hold, miso_hold     a sampling edge to the next data change

    A data change at the same time as the sampling edge is read as the new
    value, as the decoder does, so it has zero setup and holds until the
    next change. A sampling edge with no data change inside the transaction
    before it, or after it, reports that side as a lower bound reaching to
    the CS edge, or to the start of the span for a transaction already
    asserted there. Such a transaction has no CS edge to measure a lead
    from, and no transaction without an SCLK edge has a lead or a lag.
    """
    if mode not in (0, 1, 2, 3):
        raise ValueError("mode must be 0..3")
    if bits < 1:
        raise ValueError("bits must be >= 1")
    sample_level = 1 if mode in (0, 3) else 0  # level of SCLK after the sampling edge
    active = 0 if cs_active_low else 1
    exports = [sclk, mosi, cs_n] + ([miso] if miso is not None else [])
    if len({len(e.chunks) for e in exports}) != 1:
        raise ValueError("channel exports have different chunk counts")
    out = Decoded()
    for i, cs in enumerate(cs_n.chunks):
        chunks = [e.chunks[i] for e in exports]
        begin = max(c.begin_time for c in chunks)
        end = min(c.end_time for c in chunks)
        ck, cm, mi = sclk.chunks[i], mosi.chunks[i], miso.chunks[i] if miso is not None else None
        # Walk CS into (assert, deassert) intervals; None = no deassertion in span.
        events = [(begin, cs.level_at(begin))]
        events += [(t, cs.level_at(t)) for t in cs.transitions if begin < t <= end]
        start: float | None = None
        for t, lvl in events:
            if lvl == active and start is None:
                start = t
            elif lvl != active and start is not None:
                out.transactions.append(
                    _transaction(
                        ck, cm, mi, start, t, sample_level, bits, msb_first, cs_edge=start > begin
                    )
                )
                start = None
        if start is not None:
            out.truncated += 1
    return out


def _transaction(
    ck: DigitalChunk,
    cm: DigitalChunk,
    mi: DigitalChunk | None,
    start: float,
    stop: float,
    sample_level: int,
    bits: int,
    msb_first: bool,
    cs_edge: bool,
) -> Transaction:
    """Sample and time the clock edges strictly between ``start`` and ``stop``.

    The clock's edges are ascending, so the ones inside the transaction are a
    contiguous run of indices, found by binary search. An edge level with a CS
    edge is neither sampled nor timed. The polarity of an edge stays tied to its
    index in the chunk, so edges outside every transaction still count towards
    parity.
    """
    ts = ck.transitions
    edges = [  # (time, level after the edge), ascending
        (ts[k], ck.initial_state ^ ((k + 1) & 1))
        for k in range(bisect_right(ts, start), bisect_left(ts, stop))
    ]
    timing = _minima()
    for (t0, level), (t1, _) in pairwise(edges):
        timing["sclk_high" if level else "sclk_low"].add(t1 - t0, t0)
    if edges:
        if cs_edge:
            timing["cs_lead"].add(edges[0][0] - start, edges[0][0])
        timing["cs_lag"].add(stop - edges[-1][0], edges[-1][0])
    mosi_bits: list[int] = []
    miso_bits: list[int] = []
    for t, level in edges:
        if level != sample_level:
            continue
            continue
        mosi_bits.append(cm.level_at(t))
        _setup_hold(timing, "mosi", cm, t, start, stop)
        if mi is not None:
            miso_bits.append(mi.level_at(t))
            _setup_hold(timing, "miso", mi, t, start, stop)
    words, leftover = _words(mosi_bits, bits, msb_first)
    txn = Transaction(start, stop, words, None, leftover, timing)
    if mi is not None:
        txn.miso = _words(miso_bits, bits, msb_first)[0]
    return txn


def _setup_hold(
    timing: dict[str, Minimum],
    name: str,
    data: DigitalChunk,
    edge: float,
    start: float,
    stop: float,
) -> None:
    """Record the setup and hold of ``data`` around the sampling edge at ``edge``.

    A change at the edge itself has arrived, like the decoder reads it: setup
    is zero and the new value holds until the next change. With no change
    inside the transaction on one side, that side is a lower bound reaching
    to the CS edge at ``start`` or ``stop``.
    """
    changes = data.transitions
    i = bisect_right(changes, edge)  # changes[:i] are at or before the edge
    if i and changes[i - 1] > start:
        timing[f"{name}_setup"].add(edge - changes[i - 1], edge)
    else:
        timing[f"{name}_setup"].add(edge - start, edge, lower_bound=True)
    if i < len(changes) and changes[i] < stop:
        timing[f"{name}_hold"].add(changes[i] - edge, edge)
    else:
        timing[f"{name}_hold"].add(stop - edge, edge, lower_bound=True)


def validate_limits(limits: Mapping[str, float]) -> None:
    """Reject limits no capture could satisfy, before any file is read.

    Keys are ``min_<interval>`` over :data:`INTERVALS`. The rule is
    ``slt timing``'s: a limit that is not finite or is negative raises
    ``ValueError``, which the CLI turns into exit 2. A ``0`` limit is legal.
    """
    for name, limit in limits.items():
        validate_limit(name, limit)


def check_limits(
    transactions: Sequence[Transaction], limits: Mapping[str, float]
) -> list[Violation]:
    """Compare each transaction's shortest intervals against its ``min_<interval>`` limits.

    Returns one record per limit missed, in transaction order and then
    :data:`INTERVALS` order; an empty list means every limit given was met.
    A limit is missed when the shortest value is below it, and a lower bound
    below it is missed too, since the transaction does not show the limit
    met. A transaction that never observed the interval misses the limit as
    well, with ``observed_s`` None, as an empty distribution violates a bound
    on ``slt timing``. With no decoded transaction every limit is missed with
    ``transaction`` None: a limit nothing was checked against is not a pass.
    """
    checked = [(name, limits[f"min_{name}"]) for name in INTERVALS if f"min_{name}" in limits]
    violations: list[Violation] = []
    for i, txn in enumerate(transactions):
        for name, limit in checked:
            shortest = txn.timing[name]
            if shortest.min_s is None or shortest.min_s < limit:
                violations.append(
                    Violation(
                        i,
                        name,
                        limit,
                        shortest.min_s,
                        shortest.at_s,
                        shortest.lower_bound,
                    )
                )
    if not transactions:
        violations += [Violation(None, name, limit, None, None) for name, limit in checked]
    return violations
