import array
import json
import random
from dataclasses import replace
from pathlib import Path

import pytest

from saleae_tools import spi
from saleae_tools.binexport import DigitalChunk, DigitalExport, write_digital
from saleae_tools.cli import main
from saleae_tools.spi import (
    INTERVALS,
    Minimum,
    Transaction,
    _words,
    check_limits,
    decode,
    validate_limits,
)

SLOT = 4.0  # time units per bit


def _bits(word, bits, msb_first):
    order = range(bits - 1, -1, -1) if msb_first else range(bits)
    return [(word >> k) & 1 for k in order]


def _signals(
    txns, *, mode=0, bits=8, msb_first=True, drop_last_bits=0, cut=False, clock_outside_cs=False
):
    """Build (sclk, mosi, miso, cs_n) exports; txns is a list of (mosi, miso) word lists.

    Per bit slot: CPHA=0 sets data at +0, leading edge +1, trailing edge +3;
    CPHA=1 has leading edge +1, sets data at +2, trailing edge +3.
    ``clock_outside_cs`` also toggles the clock while CS is idle, at 4.0, 8.0
    and in the gap after every transaction, without moving any transaction.
    """
    cpol, cpha = (1 if mode >= 2 else 0), mode & 1
    trans: dict[str, list[float]] = {"sclk": [], "mosi": [], "miso": [], "cs": []}
    level = {"sclk": cpol, "mosi": 0, "miso": 0, "cs": 1}

    def set_(name, lvl, at):
        if level[name] != lvl:
            trans[name].append(at)
            level[name] = lvl

    t = 10.0
    if clock_outside_cs:
        set_("sclk", 1 - cpol, 4.0)
        set_("sclk", cpol, 8.0)
    for mo, mi in txns:
        set_("cs", 0, t)
        mbits = [b for w in mo for b in _bits(w, bits, msb_first)]
        ibits = [b for w in mi for b in _bits(w, bits, msb_first)]
        if drop_last_bits:
            mbits, ibits = mbits[:-drop_last_bits], ibits[:-drop_last_bits]
        t += SLOT
        for mb, ib in zip(mbits, ibits, strict=True):
            at = t + (2 if cpha else 0)
            set_("mosi", mb, at)
            set_("miso", ib, at)
            set_("sclk", 1 - cpol, t + 1)
            set_("sclk", cpol, t + 3)
            t += SLOT
        t += SLOT
        if cut:
            break
        set_("cs", 1, t)
        if clock_outside_cs:
            set_("sclk", 1 - cpol, t + SLOT)
            set_("sclk", cpol, t + 2 * SLOT)
        t += 3 * SLOT
    end = t + SLOT

    def ch(init, name):
        return DigitalExport(1, [DigitalChunk(init, 0.0, end, array.array("d", trans[name]), 1e6)])

    return ch(cpol, "sclk"), ch(0, "mosi"), ch(0, "miso"), ch(1, "cs")


def _write(tmp_path: Path, sig, with_miso=True):
    for i, e in enumerate(sig):
        if i == 2 and not with_miso:
            continue
        write_digital(tmp_path / f"digital_{i}.bin", e)
    return tmp_path


@pytest.mark.parametrize("mode", [0, 1, 2, 3])
def test_modes(mode):
    sig = _signals([([0x9F, 0x00, 0xA5], [0x12, 0x34, 0xFF])], mode=mode)
    r = decode(*sig, mode=mode)
    assert r.truncated == 0 and r.leftover_bits == 0
    assert [t.mosi for t in r.transactions] == [[0x9F, 0x00, 0xA5]]
    assert [t.miso for t in r.transactions] == [[0x12, 0x34, 0xFF]]


def test_wrong_mode_differs():
    sig = _signals([([0x9F], [0x00])], mode=1)
    assert decode(*sig, mode=0).transactions[0].mosi != [0x9F]


def test_multiple_transactions_and_lsb_first():
    sig = _signals([([0x01, 0x80], [0, 0]), ([0xAA], [0x55])], msb_first=False)
    r = decode(*sig, msb_first=False)
    assert [t.mosi for t in r.transactions] == [[0x01, 0x80], [0xAA]]
    assert r.transactions[1].miso == [0x55]


def test_bits_16():
    sig = _signals([([0xBEEF], [0x1234])], bits=16)
    assert decode(*sig, bits=16).transactions[0].mosi == [0xBEEF]


def test_leftover_bits():
    sig = _signals([([0x9F, 0xFF], [0, 0])], drop_last_bits=3)
    r = decode(*sig)
    assert r.transactions[0].mosi == [0x9F]
    assert r.leftover_bits == 5


def test_truncated_by_chunk_end():
    r = decode(*_signals([([0x9F], [0x00])], cut=True))
    assert r.truncated == 1 and r.transactions == []


def test_missing_miso():
    sig = _signals([([0x9F], [0x00])])
    r = decode(sig[0], sig[1], None, sig[3])
    assert r.transactions[0].miso is None


def test_cs_glitch_without_clock_is_empty():
    r = decode(*_signals([([], [])]))
    assert r.transactions[0].mosi == [] and r.leftover_bits == 0


@pytest.mark.parametrize("mode", [0, 1, 2, 3])
def test_clock_toggling_while_cs_is_idle_is_ignored(mode):
    txns = [([0x9F, 0x00], [0x12, 0x34]), ([], []), ([0xA5], [0x5A])]
    busy = decode(*_signals(txns, mode=mode, clock_outside_cs=True), mode=mode)
    assert busy == decode(*_signals(txns, mode=mode), mode=mode)
    assert [t.mosi for t in busy.transactions] == [[0x9F, 0x00], [], [0xA5]]


class _Counted(list):
    """A transitions array that counts every entry read, by index or by iteration."""

    def __init__(self, items):
        super().__init__(items)
        self.reads = 0

    def __getitem__(self, index):
        self.reads += 1
        return super().__getitem__(index)

    def __iter__(self):
        for index in range(len(self)):
            yield self[index]


def _clock_reads(n_txn):
    """Clock-edge entries read while decoding ``n_txn`` one-word transactions in one chunk."""
    sclk, mosi, miso, cs_n = _signals([([0xA5], [0x3C])] * n_txn)
    chunk = sclk.chunks[0]
    counted = _Counted(chunk.transitions)
    decode(DigitalExport(1, [replace(chunk, transitions=counted)]), mosi, miso, cs_n)
    return counted.reads


def test_clock_entries_read_grow_in_proportion_to_transaction_count():
    """The work is counted, not timed: doubling N must not quadruple the reads.

    Each transaction reads only its own sampled edges plus two binary searches
    of about log2(edges) entries each, so twice the transactions read a little
    over twice as much. A decoder that rescans the chunk per transaction reads
    every edge every time, which quadruples.
    """
    small, big = _clock_reads(200), _clock_reads(400)
    assert big < 3 * small


def _full_scan_transaction(ck, cm, mi, start, stop, sample_level, bits, msb_first, cs_edge):
    """``spi._transaction`` with the full scan of c61e622: walks every clock edge."""
    mosi_bits, miso_bits = [], []
    timing = spi._minima()
    edges = [
        (t, ck.initial_state ^ ((k + 1) & 1))
        for k, t in enumerate(ck.transitions)
        if start < t < stop
    ]
    for (t0, level), (t1, _) in zip(edges, edges[1:], strict=False):
        timing["sclk_high" if level else "sclk_low"].add(t1 - t0, t0)
    if edges:
        if cs_edge:
            timing["cs_lead"].add(edges[0][0] - start, edges[0][0])
        timing["cs_lag"].add(stop - edges[-1][0], edges[-1][0])
    for t, level in edges:
        if level == sample_level:
            mosi_bits.append(cm.level_at(t))
            spi._setup_hold(timing, "mosi", cm, t, start, stop)
            if mi is not None:
                miso_bits.append(mi.level_at(t))
                spi._setup_hold(timing, "miso", mi, t, start, stop)
    words, leftover = _words(mosi_bits, bits, msb_first)
    txn = Transaction(start, stop, words, None, leftover, timing)
    if mi is not None:
        txn.miso = _words(miso_bits, bits, msb_first)[0]
    return txn


def _random_signals(rng, *, n_chunks, with_miso):
    """Random (sclk, mosi, miso, cs_n) exports of ``n_chunks`` chunks each.

    Each chunk is a grid of one-unit slots from a random begin time. CS toggles
    at up to six slots and the clock at up to half of them; half of the CS
    edges also get a clock edge, exactly in time. The data lines change at up
    to a third of the slots. ``miso`` is None unless ``with_miso``.
    """
    chunks = []
    begin = 0.0
    for _ in range(n_chunks):
        begin += rng.uniform(1.0, 50.0)
        n_slots = rng.randint(20, 120)
        cs = rng.sample(range(n_slots), rng.randint(0, 6))
        sclk = set(rng.sample(range(n_slots), rng.randint(0, n_slots // 2)))
        sclk.update(t for t in cs if rng.random() < 0.5)
        times = {
            "sclk": sorted(sclk),
            "mosi": sorted(rng.sample(range(n_slots), rng.randint(0, n_slots // 3))),
            "miso": sorted(rng.sample(range(n_slots), rng.randint(0, n_slots // 3)))
            if with_miso
            else [],
            "cs": sorted(cs),
        }
        inits = {name: rng.randint(0, 1) for name in times}
        chunks.append((begin, begin + n_slots, times, inits))
        begin += n_slots

    def export(name):
        return DigitalExport(
            1,
            [
                DigitalChunk(inits[name], b, e, array.array("d", [b + t for t in times[name]]), 1e6)
                for b, e, times, inits in chunks
            ],
        )

    return export("sclk"), export("mosi"), export("miso") if with_miso else None, export("cs")


@pytest.mark.parametrize("mode", [0, 1, 2, 3])
@pytest.mark.parametrize("with_miso", [True, False])
def test_decode_matches_full_scan_reference(mode, with_miso, monkeypatch):
    rng = random.Random(mode * 2 + with_miso)
    cases = []
    for _ in range(30):
        sig = _random_signals(rng, n_chunks=rng.randint(1, 4), with_miso=with_miso)
        options = {
            "mode": mode,
            "bits": rng.choice([1, 4, 8, 16]),
            "msb_first": rng.random() < 0.5,
            "cs_active_low": rng.random() < 0.5,
        }
        cases.append((sig, options))
    with monkeypatch.context() as patch:
        patch.setattr(spi, "_transaction", _full_scan_transaction)
        reference = [decode(*sig, **options) for sig, options in cases]
    decoded = [decode(*sig, **options) for sig, options in cases]
    assert decoded == reference
    assert sum(len(t.mosi) for r in decoded for t in r.transactions) > 0
    assert sum(r.truncated for r in decoded) > 0 and sum(r.leftover_bits for r in decoded) > 0
    on_cs_edges = sum(
        t in sclk.chunks[i].transitions
        for (sclk, _, _, cs), _ in cases
        for i, chunk in enumerate(cs.chunks)
        for t in chunk.transitions
    )
    assert on_cs_edges > 0


def test_bad_mode_and_chunk_mismatch():
    sig = _signals([([1], [1])])
    with pytest.raises(ValueError):
        decode(*sig, mode=4)
    sig[1].chunks.append(sig[1].chunks[0])
    with pytest.raises(ValueError):
        decode(*sig)


def test_cli_expect_pass_and_fail(tmp_path):
    d = _write(tmp_path, _signals([([0x9F, 0x00, 0x00], [0, 0x11, 0x22])]))
    base = ["spi", str(d), "--channels", "0,1,2,3"]
    assert main([*base, "--expect", "9f,00,00"]) == 0
    assert main([*base, "--expect", "9f,00,01"]) == 1
    assert main([*base, "--expect-miso", "00,11,22"]) == 0
    assert main([*base, "--expect", "zz"]) == 2


def test_cli_four_files_json(tmp_path, capsys):
    d = _write(tmp_path, _signals([([0x9F], [0x00])]))
    files = [str(d / f"digital_{i}.bin") for i in range(4)]
    assert main(["spi", *files, "--json", "--expect", "9f"]) == 0
    assert '"transaction_count": 1' in capsys.readouterr().out


def test_cli_fails_on_truncated_and_leftover(tmp_path):
    d = tmp_path / "t"
    d.mkdir()
    _write(d, _signals([([0x9F], [0x00])], cut=True))
    assert main(["spi", str(d), "--channels", "0,1,2,3"]) == 1
    d2 = tmp_path / "l"
    d2.mkdir()
    _write(d2, _signals([([0x9F, 0xFF], [0, 0])], drop_last_bits=3))
    assert main(["spi", str(d2), "--channels", "0,1,2,3", "--expect", "9f"]) == 1


def test_cli_missing_miso(tmp_path):
    d = _write(tmp_path, _signals([([0x9F], [0x00])]), with_miso=False)
    assert main(["spi", str(d), "--channels", "0,1,2,3"]) == 0
    assert main(["spi", str(d), "--channels", "0,1,2,3", "--expect-miso", "00"]) == 2


@pytest.mark.parametrize(
    ("channels", "error"),
    [
        ("0,1,1,3", "must not repeat"),
        ("0,1,16,3", "0..15"),
        ("0,1,x,3", "comma-separated numbers"),
    ],
)
def test_cli_rejects_invalid_channels(tmp_path, capsys, channels, error):
    d = _write(tmp_path, _signals([([0x9F], [0x00])]), with_miso=False)
    assert main(["spi", str(d), "--channels", channels]) == 2
    assert error in capsys.readouterr().err


# --- per-transaction timing ---

#: The SCLK edges of each bit slot of the ``_edged`` timeline, relative to CS
#: assertion: the leading edge, the trailing edge, and the data change for
#: CPHA=0 (before the leading edge) and for CPHA=1 (between the edges).
_EDGED_LEAD = (6.0, 15.0, 27.0, 35.0, 47.0, 55.0, 66.0, 76.0)
_EDGED_TRAIL = (10.0, 20.0, 30.0, 41.0, 51.0, 61.0, 70.0, 80.0)
_EDGED_DATA = {
    0: (3.0, 13.0, 23.0, 33.0, 43.0, 53.0, 63.0, 73.0),
    1: (7.0, 16.0, 28.0, 36.0, 48.0, 56.0, 67.0, 77.0),
}
_EDGED_CS = 90.0  # CS deassertion, one transaction length
_EDGED_BEGIN = -1.0  # the shared span starts before the first CS edge


class _Lines:
    """Transitions per line, appended as levels change; ``set`` records an edge."""

    def __init__(self, initial):
        self.initial = dict(initial)
        self.level = dict(initial)
        self.transitions = {name: [] for name in initial}

    def set(self, name, lvl, at):
        if self.level[name] != lvl:
            self.transitions[name].append(at)
            self.level[name] = lvl

    def exports(self):
        end = max(self.transitions["cs"], default=_EDGED_BEGIN) + 10.0
        return tuple(
            DigitalExport(
                1,
                [
                    DigitalChunk(
                        self.initial[name],
                        _EDGED_BEGIN,
                        end,
                        array.array("d", self.transitions[name]),
                        1e6,
                    )
                ],
            )
            for name in ("sclk", "mosi", "miso", "cs")
        )


def _edged(mode, starts=(0.0,), mosi=0xCB, miso=0x04, data=None):
    """(sclk, mosi, miso, cs_n) exports with one transaction per start time.

    Each transaction asserts CS at its start, clocks eight bits with the
    distinct edge times of ``_EDGED_LEAD``/``_EDGED_TRAIL`` and deasserts CS
    at ``_EDGED_CS``. ``mosi``/``miso`` are one word for every transaction or
    one per transaction, MSB first, on lines that idle low. ``data`` replaces
    the data-change times.
    """
    cpol, cpha = int(mode >= 2), mode & 1
    words = [(w,) * len(starts) if isinstance(w, int) else w for w in (mosi, miso)]
    lines = _Lines({"sclk": cpol, "mosi": 0, "miso": 0, "cs": 1})
    for start, mo, mi in zip(starts, *words, strict=True):
        lines.set("cs", 0, start)
        for k in range(8):
            lead, trail = start + _EDGED_LEAD[k], start + _EDGED_TRAIL[k]
            change = start + (data if data is not None else _EDGED_DATA[cpha])[k]
            if not cpha:
                lines.set("mosi", mo >> (7 - k) & 1, change)
                lines.set("miso", mi >> (7 - k) & 1, change)
            lines.set("sclk", 1 - cpol, lead)
            if cpha:
                lines.set("mosi", mo >> (7 - k) & 1, change)
                lines.set("miso", mi >> (7 - k) & 1, change)
            lines.set("sclk", cpol, trail)
        lines.set("cs", 1, start + _EDGED_CS)
    return lines.exports()


def _assert_timing(timing, **expected):
    """Each named interval is ``(min_s, at_s)``, or ``(min_s, at_s, True)`` for a
    lower bound; an interval left out was never observed."""
    for name in INTERVALS:
        want, got = expected.get(name), timing[name]
        if want is None:
            assert (got.min_s, got.at_s, got.lower_bound) == (None, None, False), name
        else:
            assert (got.min_s, got.at_s, got.lower_bound) == (*want, False)[:3], name


@pytest.mark.parametrize("mode", [0, 1, 2, 3])
def test_timing_of_the_uniform_fixture(mode):
    """SLOT=4: data +0/+2, leading edge +1, trailing +3, CS one slot before and after.

    MOSI 0x9F changes in the slots of bits 0, 1 and 3, so its shortest setup
    is one slot and its shortest hold the three to the next slot's change.
    MISO 0x00 never changes: every setup and hold is a lower bound reaching
    to the CS edge at 10 or at 50.
    """
    r = decode(*_signals([([0x9F], [0x00])], mode=mode), mode=mode)
    sample = 15.0 if mode in (0, 2) else 17.0  # leading edge samples when CPHA=0
    rising = 15.0 if mode < 2 else 17.0  # the rising edge leads when CPOL=0
    last = sample + 28.0  # the sampling edge of the eighth bit
    _assert_timing(
        r.transactions[0].timing,
        sclk_high=(2.0, rising),
        sclk_low=(2.0, 32.0 - rising),
        cs_lead=(5.0, 15.0),
        cs_lag=(5.0, 45.0),
        mosi_setup=(1.0, sample),
        mosi_hold=(3.0, sample),
        miso_setup=(sample - 10.0, sample, True),
        miso_hold=(50.0 - last, last, True),
    )


#: SCLK pulses by CPOL: the leading edge rises when CPOL=0, so the high
#: pulses run lead -> trail (shortest 27 -> 30) and the low ones trail -> lead
#: (shortest 51 -> 55); CPOL=1 swaps them.
_EDGED_SCLK = {
    0: {"sclk_high": (3.0, 27.0), "sclk_low": (4.0, 51.0)},
    1: {"sclk_high": (4.0, 51.0), "sclk_low": (3.0, 27.0)},
}
#: Data setup and hold by CPHA: around the leading edges (CPHA=0) or the
#: trailing ones (CPHA=1). MOSI 0xCB changes in the slots of bits 0, 2, 4, 5
#: and 6, MISO 0x04 in those of bits 5 and 6.
_EDGED_DATA_TIMING = {
    0: {
        "mosi_setup": (2.0, 55.0),
        "mosi_hold": (6.0, 47.0),
        "miso_setup": (2.0, 55.0),
        "miso_hold": (6.0, 47.0),
    },
    1: {
        "mosi_setup": (2.0, 30.0),
        "mosi_hold": (5.0, 51.0),
        "miso_setup": (3.0, 70.0),
        "miso_hold": (5.0, 51.0),
    },
}


@pytest.mark.parametrize("mode", [0, 1, 2, 3])
def test_timing_matches_every_constructed_edge_time(mode):
    """Each shortest interval is found where it is, not at the first or last edge.

    The first SCLK edge is at 6 and the last at 80, with CS at 0 and 90: lead
    6, lag 10. The CPHA=0 MOSI setups around the leading edges are 3, 12, 4,
    12, 4, 2, 3 and 13 and the holds 17, 8, 16, 8, 6, 8 and lower bounds; the
    CPHA=1 ones sit around the trailing edges.
    """
    cpol, cpha = int(mode >= 2), mode & 1
    r = decode(*_edged(mode), mode=mode)
    assert r.transactions[0].mosi == [0xCB] and r.transactions[0].miso == [0x04]
    _assert_timing(
        r.transactions[0].timing,
        cs_lead=(6.0, 6.0),
        cs_lag=(10.0, 80.0),
        **_EDGED_SCLK[cpol],
        **_EDGED_DATA_TIMING[cpha],
    )


@pytest.mark.parametrize("mode", [0, 1, 2, 3])
def test_long_idle_gap_between_transactions_changes_no_interval(mode):
    near = decode(*_edged(mode, starts=(0.0, 110.0)), mode=mode)
    far = decode(*_edged(mode, starts=(0.0, 5090.0)), mode=mode)
    shift = 5090.0 - 110.0
    for i, (a, b) in enumerate(zip(near.transactions, far.transactions, strict=True)):
        for name in INTERVALS:
            x, y = a.timing[name], b.timing[name]
            assert (y.min_s, y.lower_bound) == (x.min_s, x.lower_bound), name
            assert y.at_s == (None if x.at_s is None else x.at_s + (shift if i else 0.0)), name


def test_setup_and_hold_without_a_change_inside_are_lower_bounds_to_this_cs_edge():
    """0xFF after 0xCB: MOSI stays high, so nothing changes inside the second transaction."""
    r = decode(*_edged(0, starts=(0.0, 5000.0), mosi=(0xCB, 0xFF)))
    timing = r.transactions[1].timing
    assert (timing["mosi_setup"].min_s, timing["mosi_setup"].at_s) == (6.0, 5006.0)
    assert (timing["mosi_hold"].min_s, timing["mosi_hold"].at_s) == (14.0, 5076.0)
    assert timing["mosi_setup"].lower_bound and timing["mosi_hold"].lower_bound
    assert r.transactions[1].mosi == [0xFF]


def test_transaction_asserted_at_span_start_reports_no_cs_lead():
    """CS is already low where the capture starts: that start is not a CS edge."""
    sclk, mosi, miso, cs = _edged(0, starts=(0.0, 200.0))
    chunk = cs.chunks[0]
    cs = DigitalExport(
        1, [DigitalChunk(0, chunk.begin_time, chunk.end_time, chunk.transitions[1:], 1e6)]
    )
    r = decode(sclk, mosi, miso, cs)
    assert r.transactions[0].start_s == chunk.begin_time and r.truncated == 0
    assert r.transactions[0].timing["cs_lead"].min_s is None
    assert r.transactions[0].timing["cs_lag"].min_s == 10.0
    assert r.transactions[0].mosi == [0xCB]
    assert r.transactions[1].timing["cs_lead"].min_s == 6.0
    violations = check_limits(r.transactions, {"min_cs_lead": 1.0})
    assert [(v.transaction, v.interval, v.observed_s) for v in violations] == [(0, "cs_lead", None)]


def test_data_change_at_the_sampling_edge_has_zero_setup_and_the_new_value_holds():
    """``level_at`` reads a change at the edge as the new value; timing says the same."""
    r = decode(*_edged(0, data=(6.0, 13.0, 23.0, 33.0, 43.0, 53.0, 63.0, 73.0)))
    timing = r.transactions[0].timing
    assert r.transactions[0].mosi == [0xCB]
    assert (timing["mosi_setup"].min_s, timing["mosi_setup"].at_s) == (0.0, 6.0)
    assert not timing["mosi_setup"].lower_bound
    # The new value holds from the edge to the next change, at 23.
    assert timing["mosi_hold"].min_s == 6.0 and timing["mosi_hold"].at_s == 47.0


def test_transaction_with_one_clock_edge_has_no_pulse_and_only_lower_bound_data_times():
    """The single rising edge is a sampling edge with no data change around it."""
    lines = _Lines({"sclk": 0, "mosi": 0, "miso": 0, "cs": 1})
    lines.set("cs", 0, 10.0)
    lines.set("sclk", 1, 15.0)
    lines.set("cs", 1, 20.0)
    (txn,) = decode(*lines.exports()).transactions
    _assert_timing(
        txn.timing,
        cs_lead=(5.0, 15.0),
        cs_lag=(5.0, 15.0),
        mosi_setup=(5.0, 15.0, True),
        mosi_hold=(5.0, 15.0, True),
        miso_setup=(5.0, 15.0, True),
        miso_hold=(5.0, 15.0, True),
    )
    assert txn.mosi == [] and txn.leftover_bits == 1  # one bit fills no word


def test_minimum_keeps_the_shortest_and_prefers_a_measured_value_to_an_equal_lower_bound():
    m = Minimum()
    m.add(5.0, 1.0)
    m.add(3.0, 2.0, lower_bound=True)
    assert (m.min_s, m.at_s, m.lower_bound) == (3.0, 2.0, True)
    m.add(3.0, 3.0)
    assert (m.min_s, m.at_s, m.lower_bound) == (3.0, 3.0, False)
    m.add(3.0, 4.0)
    assert m.at_s == 3.0  # the earliest of equal values
    assert Minimum().min_s is None and Minimum().at_s is None


def _uniform(mode=0):
    return decode(*_signals([([0x9F], [0x00])], mode=mode), mode=mode).transactions


def test_check_limits_without_limits_and_when_met():
    txns = _uniform()
    assert check_limits(txns, {}) == []
    assert (
        check_limits(txns, {"min_sclk_high": 2.0, "min_cs_lead": 5.0, "min_mosi_setup": 1.0}) == []
    )
    assert check_limits(txns, {"min_mosi_setup": 0.0}) == []  # a zero limit is met


def test_check_limits_violations_carry_transaction_time_limit_and_value():
    txns = _uniform()
    violations = check_limits(txns, {"min_sclk_high": 2.5, "min_mosi_hold": 3.5})
    assert [(v.transaction, v.interval) for v in violations] == [(0, "sclk_high"), (0, "mosi_hold")]
    assert [(v.limit_s, v.observed_s, v.at_s, v.lower_bound) for v in violations] == [
        (2.5, 2.0, 15.0, False),
        (3.5, 3.0, 15.0, False),
    ]


def test_check_limits_orders_by_transaction_then_interval():
    txns = decode(*_signals([([0x9F], [0]), ([0x9F], [0])])).transactions
    limits = {"min_mosi_hold": 3.5, "min_cs_lead": 5.5, "min_sclk_low": 2.5}
    assert [(v.transaction, v.interval) for v in check_limits(txns, limits)] == [
        (0, "sclk_low"),
        (0, "cs_lead"),
        (0, "mosi_hold"),
        (1, "sclk_low"),
        (1, "cs_lead"),
        (1, "mosi_hold"),
    ]


def test_check_limits_on_an_interval_never_observed_fails_instead_of_passing():
    r = decode(*_signals([([], [])]))  # a CS glitch without a clock
    violations = check_limits(r.transactions, {"min_sclk_high": 1e-6, "min_mosi_setup": 1e-6})
    assert [(v.transaction, v.interval, v.observed_s, v.at_s) for v in violations] == [
        (0, "sclk_high", None, None),
        (0, "mosi_setup", None, None),
    ]
    # MISO 0x00 never changes in the fixture: a lower bound proves a limit it reaches.
    txns = _uniform()
    assert check_limits(txns, {"min_miso_setup": 5.0}) == []
    (v,) = check_limits(txns, {"min_miso_setup": 6.0})
    assert (v.transaction, v.observed_s, v.at_s, v.lower_bound) == (0, 5.0, 15.0, True)


def test_check_limits_with_no_transaction_misses_every_limit():
    for txns in ([], decode(*_edged(0, starts=())).transactions):
        violations = check_limits(txns, {"min_sclk_high": 1.0, "min_cs_lag": 2.0})
        assert [(v.transaction, v.interval, v.limit_s, v.observed_s) for v in violations] == [
            (None, "sclk_high", 1.0, None),
            (None, "cs_lag", 2.0, None),
        ]
    assert check_limits([], {}) == []


@pytest.mark.parametrize("limit", [-1e-6, float("nan"), float("inf")])
def test_validate_limits_rejects_what_no_capture_could_satisfive(limit):
    with pytest.raises(ValueError, match="--min-sclk-high"):
        validate_limits({"min_sclk_high": limit})
    validate_limits({})
    validate_limits({"min_sclk_high": 0.0, "min_miso_hold": 1e-9})


def _run(tmp_path: Path, sig, *flags, with_miso=True):
    _write(tmp_path, sig, with_miso=with_miso)
    return main(["spi", str(tmp_path), "--channels", "0,1,2,3", *flags])


def test_cli_without_limits_keeps_its_text_output_and_exit_status(tmp_path, capsys):
    assert _run(tmp_path, _signals([([0x9F], [0x00])]), "--expect", "9f") == 0
    assert capsys.readouterr().out == (
        "1 transactions, 0 leftover bits, 0 truncated\nexpect: matched from word 0, 1 repeats\n"
    )


def test_cli_json_reports_each_interval_with_its_time(tmp_path, capsys):
    assert _run(tmp_path, _edged(0), "--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert "violations" not in report
    assert report["transactions"][0]["timing"] == {
        "sclk_high": {"min_s": 3.0, "at_s": 27.0, "lower_bound": False},
        "sclk_low": {"min_s": 4.0, "at_s": 51.0, "lower_bound": False},
        "cs_lead": {"min_s": 6.0, "at_s": 6.0, "lower_bound": False},
        "cs_lag": {"min_s": 10.0, "at_s": 80.0, "lower_bound": False},
        "mosi_setup": {"min_s": 2.0, "at_s": 55.0, "lower_bound": False},
        "mosi_hold": {"min_s": 6.0, "at_s": 47.0, "lower_bound": False},
        "miso_setup": {"min_s": 2.0, "at_s": 55.0, "lower_bound": False},
        "miso_hold": {"min_s": 6.0, "at_s": 47.0, "lower_bound": False},
    }


def test_cli_limits_met_prints_one_line_and_exits_0(tmp_path, capsys):
    assert (
        _run(
            tmp_path,
            _edged(0),
            "--min-sclk-high",
            "3",
            "--min-cs-lead",
            "6",
            "--min-miso-hold",
            "6",
        )
        == 0
    )
    out = capsys.readouterr().out
    assert out == "1 transactions, 0 leftover bits, 0 truncated\ntiming: 3 limits met\n"
    assert _run(tmp_path, _edged(0), "--min-mosi-setup", "0.5") == 0
    assert "timing: 1 limit met" in capsys.readouterr().out


def test_cli_negative_control_a_late_mosi_change_fails_setup_but_still_decodes(tmp_path, capsys):
    """Bit 5's change moves from 53 to 54.5, half a unit before its sampling edge at 55."""
    late = _edged(0, data=(3.0, 13.0, 23.0, 33.0, 43.0, 54.5, 63.0, 73.0))
    assert _run(tmp_path, late, "--expect", "cb") == 0
    assert "timing" not in capsys.readouterr().out
    assert _run(tmp_path, late, "--expect", "cb", "--min-mosi-setup", "1", "--json") == 1
    report = json.loads(capsys.readouterr().out)
    assert report["expect"]["matched"] is True
    assert report["transactions"][0]["mosi"] == [0xCB]
    assert report["violations"] == [
        {
            "transaction": 0,
            "interval": "mosi_setup",
            "limit_s": 1.0,
            "observed_s": 0.5,
            "at_s": 55.0,
            "lower_bound": False,
        }
    ]
    assert _run(tmp_path, late, "--expect", "cb", "--min-mosi-setup", "1") == 1
    assert capsys.readouterr().out.splitlines()[-2:] == [
        "timing violation: transaction 0 at 55 s: mosi setup 0.5 s is below --min-mosi-setup 1 s",
        "expect: matched from word 0, 1 repeats",
    ]


def test_cli_text_names_each_kind_of_violation(tmp_path, capsys):
    sclk, mosi, miso, cs = _edged(0, starts=(0.0, 5000.0), mosi=(0xCB, 0xFF))
    chunk = cs.chunks[0]
    cs = DigitalExport(
        1, [DigitalChunk(0, chunk.begin_time, chunk.end_time, chunk.transitions[1:], 1e6)]
    )
    flags = ("--min-cs-lead", "10", "--min-mosi-hold", "20", "--min-sclk-low", "5")
    assert _run(tmp_path, (sclk, mosi, miso, cs), *flags) == 1
    assert capsys.readouterr().out.splitlines()[1:] == [
        "timing violation: transaction 0 at 51 s: sclk low 4 s is below --min-sclk-low 5 s",
        "timing violation: transaction 0 never has a cs lead for --min-cs-lead 10 s",
        "timing violation: transaction 0 at 47 s: mosi hold 6 s is below --min-mosi-hold 20 s",
        "timing violation: transaction 1 at 5051 s: sclk low 4 s is below --min-sclk-low 5 s",
        "timing violation: transaction 1 at 5006 s: cs lead 6 s is below --min-cs-lead 10 s",
        "timing violation: transaction 1 at 5076 s: mosi hold is at least 14 s, "
        "which does not prove --min-mosi-hold 20 s",
    ]


def test_cli_limit_without_a_decoded_transaction_exits_1(tmp_path, capsys):
    idle = _Lines({"sclk": 0, "mosi": 0, "miso": 0, "cs": 1}).exports()
    assert _run(tmp_path, idle) == 0
    capsys.readouterr()
    assert _run(tmp_path, idle, "--min-sclk-high", "1e-6") == 1
    assert capsys.readouterr().out.splitlines() == [
        "0 transactions, 0 leftover bits, 0 truncated",
        "timing violation: no transaction decoded for --min-sclk-high 1e-06 s",
    ]


def test_cli_miso_limit_without_a_miso_capture_exits_2(tmp_path, capsys):
    sig = _signals([([0x9F], [0x00])])
    assert _run(tmp_path, sig, "--min-miso-setup", "1", with_miso=False) == 2
    assert "--min-miso-setup needs a MISO capture" in capsys.readouterr().err
    assert (
        _run(tmp_path, sig, "--min-miso-setup", "1", "--min-miso-hold", "1", with_miso=False) == 2
    )
    assert "--min-miso-setup, --min-miso-hold need a MISO capture" in capsys.readouterr().err
    assert _run(tmp_path, sig, "--min-miso-setup", "5") == 0


@pytest.mark.parametrize("limit", ["-1", "nan", "inf"])
def test_cli_rejects_an_impossible_limit_before_reading_a_file(tmp_path, capsys, limit):
    assert (
        main(["spi", str(tmp_path / "missing"), "--channels", "0,1,2,3", "--min-cs-lag", limit])
        == 2
    )
    assert "--min-cs-lag must " in capsys.readouterr().err
