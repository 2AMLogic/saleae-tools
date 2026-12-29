"""Read the subset of VCD (IEEE 1364) that ``slt align`` compares. Stdlib-only.

Supported:

* ``$timescale`` of 1, 10 or 100 ``s``, ``ms``, ``us``, ``ns``, ``ps`` or ``fs``
  (required), nested ``$scope`` / ``$upscope``, ``$enddefinitions``, and
  ``$date`` / ``$version`` / ``$comment`` text, which is skipped;
* ``$var`` of any type in the header, but only ``wire`` and ``reg`` can be
  selected: a scalar, or one bit ``name[i]`` of a binary vector. Variables that
  share an identifier code are aliases of one signal;
* ``#time``, scalar ``0 1 x z`` and vector ``b...`` changes in either case,
  inside or outside ``$dumpvars`` / ``$dumpall`` / ``$dumpon`` / ``$dumpoff``.
  Real (``r``) and string (``s``) changes are skipped, except on an identifier
  declared ``wire`` or ``reg``, where they are an error.

Anything else is a ``VcdError``. Every time is an integer number of
femtoseconds, the finest timescale VCD has, so no comparison rounds.
"""

from __future__ import annotations

import io
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

_UNIT_FS = {"s": 10**15, "ms": 10**12, "us": 10**9, "ns": 10**6, "ps": 10**3, "fs": 1}
_TIMESCALE = re.compile(r"(1|10|100)(s|ms|us|ns|ps|fs)")
_RANGE = re.compile(r"\[(-?\d+)(?::(-?\d+))?\]")
_SELECTABLE = ("wire", "reg")
_DUMPS = ("$dumpvars", "$dumpall", "$dumpon", "$dumpoff")
_STATES = frozenset("01xz")
_SCALARS = frozenset("01xXzZ")


class VcdError(ValueError):
    """A file that is not VCD we understand, or a signal it cannot supply."""


@dataclass(frozen=True)
class Var:
    """One ``$var``. ``msb`` / ``lsb`` are set for a vector, None for a scalar."""

    path: str
    kind: str
    width: int
    code: str
    msb: int | None = None
    lsb: int | None = None

    def position(self, name: str) -> int | None:
        """Offset from the most significant bit of the bit ``name`` selects, or None."""
        if self.msb is None or self.lsb is None:
            return 0 if name == self.path else None
        if self.width == 1 and name == self.path:
            return 0
        match = re.fullmatch(re.escape(self.path) + r"\[(-?\d+)\]", name)
        if match is None:
            return None
        index = int(match[1])
        if not min(self.msb, self.lsb) <= index <= max(self.msb, self.lsb):
            return None
        return abs(self.msb - index)


@dataclass(frozen=True)
class Selection:
    """One bit of one signal. ``name`` is its declared hierarchical path."""

    name: str
    code: str
    position: int
    width: int


@dataclass
class Signal:
    """One bit over time: ``values[i]`` (``0 1 x z``) holds from ``times[i]``.

    ``times`` ascend and neighbouring values differ. Several changes at one time
    collapse to the last of them. Before ``times[0]`` the bit has no value,
    which reads as ``x``.
    """

    times: list[int] = field(default_factory=list)
    values: list[str] = field(default_factory=list)

    def add(self, time: int, value: str) -> None:
        if self.times and self.times[-1] == time:
            self.times.pop()
            self.values.pop()
        if not self.values or self.values[-1] != value:
            self.times.append(time)
            self.values.append(value)


@dataclass
class Trace:
    """Selected signals, and the first and last time the file covers."""

    start: int
    end: int
    signals: list[Signal]


def _tokens(text: str) -> Iterator[str]:
    for line in io.StringIO(text):
        yield from line.split()


def _section(tokens: Iterator[str], keyword: str) -> list[str]:
    """The tokens of a ``keyword ... $end`` section."""
    words: list[str] = []
    for token in tokens:
        if token == "$end":
            return words
        words.append(token)
    raise VcdError(f"{keyword} has no $end")


def _var(words: list[str], scopes: list[str]) -> Var:
    text = " ".join(words)
    if len(words) < 4 or not words[1].isdecimal() or int(words[1]) < 1:
        raise VcdError(f"malformed $var {text!r}")
    kind, width, code = words[0], int(words[1]), words[2]
    reference, suffix = words[3], "".join(words[4:])
    if not suffix and (glued := re.fullmatch(r"(.+?)(\[-?\d+(?::-?\d+)?\])", reference)):
        reference, suffix = glued[1], glued[2]
    msb: int | None = None
    lsb: int | None = None
    if suffix:
        match = _RANGE.fullmatch(suffix)
        if match is None:
            raise VcdError(f"malformed $var range {text!r}")
        if match[2] is not None:
            msb, lsb = int(match[1]), int(match[2])
            if abs(msb - lsb) + 1 != width:
                raise VcdError(f"$var range does not match its width: {text!r}")
        elif width == 1:
            reference += suffix  # one bit of a split vector, e.g. data [3]
        else:
            raise VcdError(f"$var range does not match its width: {text!r}")
    elif width > 1:
        msb, lsb = width - 1, 0
    return Var(".".join([*scopes, reference]), kind, width, code, msb, lsb)


class Vcd:
    """A parsed header; ``trace`` reads the value changes."""

    def __init__(self, text: str) -> None:
        self._tokens = _tokens(text)
        self.vars: list[Var] = []
        self._widths: dict[str, int] = {}
        self._bit_codes: set[str] = set()  # identifiers declared wire or reg
        self.timescale_fs = self._header()
        self._read = False

    def _header(self) -> int:
        scopes: list[str] = []
        timescale: int | None = None
        for token in self._tokens:
            if token in ("$date", "$version", "$comment"):
                _section(self._tokens, token)
                continue
            if token not in ("$timescale", "$scope", "$upscope", "$var", "$enddefinitions"):
                raise VcdError(f"unexpected {token!r} in the VCD header")
            words = _section(self._tokens, token)
            if token == "$timescale":
                match = _TIMESCALE.fullmatch("".join(words))
                # "1ns" or "1 ns": a split number or unit is not a timescale.
                if (
                    match is None
                    or words not in ([match[0]], [match[1], match[2]])
                    or timescale is not None
                ):
                    raise VcdError(f"malformed or repeated $timescale {' '.join(words)!r}")
                timescale = int(match[1]) * _UNIT_FS[match[2]]
            elif token == "$scope":
                if len(words) != 2:
                    raise VcdError(f"malformed $scope {' '.join(words)!r}")
                scopes.append(words[1])
            elif token == "$upscope":
                if words or not scopes:
                    raise VcdError("unbalanced $upscope")
                scopes.pop()
            elif token == "$var":
                var = _var(words, scopes)
                if self._widths.setdefault(var.code, var.width) != var.width:
                    raise VcdError(f"aliases of identifier {var.code!r} differ in width")
                self.vars.append(var)
                if var.kind in _SELECTABLE:
                    self._bit_codes.add(var.code)
            else:
                if words or scopes:
                    raise VcdError("$enddefinitions inside an open $scope, or with content")
                if timescale is None:
                    raise VcdError("no $timescale in the VCD header")
                return timescale
        raise VcdError("no $enddefinitions; not a VCD file")

    def select(self, name: str, scope: str | None = None) -> Selection:
        """The one bit called ``name``.

        With ``scope``, only the full path ``scope.name``. Without it, the full
        path ``name``, or else every signal whose path ends in ``.name``; those
        must all be aliases of one bit.
        """
        full = f"{scope}.{name}" if scope else name

        def matches(exact: bool) -> list[tuple[Var, int]]:
            found = []
            for var in self.vars:
                # Exactly the full path, or ``full`` after any of its scope dots.
                prefixes = (
                    [""]
                    if exact
                    else [var.path[: i + 1] for i, char in enumerate(var.path) if char == "."]
                )
                for prefix in prefixes:
                    if (position := var.position(prefix + full)) is not None:
                        found.append((var, position))
                        break
            return found

        found = matches(exact=True) or ([] if scope else matches(exact=False))
        if not found:
            if any(v.width > 1 and f".{v.path}".endswith(f".{full}") for v in self.vars):
                raise VcdError(f"{full!r} is a vector; select one bit, e.g. {full}[0]")
            raise VcdError(f"no signal {full!r}")
        if len({(var.code, position) for var, position in found}) > 1:
            paths = ", ".join(sorted({var.path for var, _ in found}))
            raise VcdError(f"signal {full!r} is ambiguous: {paths}")
        var, position = found[0]
        if unsupported := sorted({v.kind for v, _ in found if v.kind not in _SELECTABLE}):
            raise VcdError(f"signal {full!r} is a {unsupported[0]}; only wire and reg compare")
        path = var.path
        if var.width > 1 and var.msb is not None and var.lsb is not None:
            path += f"[{var.msb - position if var.msb >= var.lsb else var.msb + position}]"
        return Selection(path, var.code, position, var.width)

    def trace(self, selections: Sequence[Selection]) -> Trace:
        """Read every value change, keeping those of ``selections``. Call once."""
        if self._read:
            raise RuntimeError("the value changes were already read")
        self._read = True
        signals = [Signal() for _ in selections]
        wanted: dict[str, list[tuple[int, Signal]]] = {}
        for selection, signal in zip(selections, signals, strict=True):
            wanted.setdefault(selection.code, []).append((selection.position, signal))
        first: int | None = None
        now: int | None = None
        dumping = False
        for token in self._tokens:
            head = token[0]
            if head == "#":
                if not token[1:].isdecimal():
                    raise VcdError(f"malformed timestamp {token!r}")
                time = int(token[1:]) * self.timescale_fs
                if now is not None and time < now:
                    raise VcdError(f"timestamp {token} goes backwards")
                now = time
                if first is None:
                    first = time
                continue
            if token in _DUMPS or token == "$end":
                if (token == "$end") != dumping:
                    raise VcdError(f"unbalanced {token}")
                dumping = not dumping
                continue
            if token == "$comment":
                _section(self._tokens, token)
                continue
            if head in _SCALARS:
                value, code = head.lower(), token[1:]
                if self._widths.get(code) != 1:
                    raise VcdError(f"scalar change {token!r} names no 1-bit variable")
            elif head in "bBrRsS":
                value, code = token[1:].lower(), next(self._tokens, "")
                if code not in self._widths:
                    raise VcdError(f"change {token!r} names no variable")
                if head in "rRsS":
                    if code in self._bit_codes:
                        raise VcdError(f"change {token!r} is not a value of a wire or reg")
                    continue
                width = self._widths[code]
                if not value or len(value) > width or not _STATES.issuperset(value):
                    raise VcdError(f"malformed vector change {token!r} for {width} bits")
            else:
                raise VcdError(f"unexpected {token!r} among the value changes")
            if code not in wanted:
                continue
            if now is None:  # values dumped ahead of the first timestamp are at time 0
                now = first = 0
            width = self._widths[code]
            if len(value) < width:  # left extension: 0 after 0 or 1, else x or z
                value = ("0" if value[0] in "01" else value[0]) * (width - len(value)) + value
            for position, signal in wanted[code]:
                signal.add(now, value[position])
        if dumping:
            raise VcdError("a $dump section has no $end")
        return Trace(first or 0, now or 0, signals)
