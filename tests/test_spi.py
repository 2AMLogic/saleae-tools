import array
import random
from dataclasses import replace
from pathlib import Path

import pytest

from saleae_tools import spi
from saleae_tools.binexport import DigitalChunk, DigitalExport, write_digital
from saleae_tools.cli import main
from saleae_tools.spi import Transaction, _words, decode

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


def _full_scan_transaction(ck, cm, mi, start, stop, sample_level, bits, msb_first):
    """``spi._transaction`` as of c61e622: walks every clock edge of the chunk."""
    mosi_bits, miso_bits = [], []
    for k, t in enumerate(ck.transitions):
        if start < t < stop and (ck.initial_state ^ ((k + 1) & 1)) == sample_level:
            mosi_bits.append(cm.level_at(t))
            if mi is not None:
                miso_bits.append(mi.level_at(t))
    words, leftover = _words(mosi_bits, bits, msb_first)
    txn = Transaction(start, stop, words, None, leftover)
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
