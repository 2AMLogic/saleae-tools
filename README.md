# saleae-tools

Agent-friendly tools for the Saleae Logic Pro 16, built for FPGA bring-up work
(Lattice ECP5 boards at 3.3 V: SPI, I2C, UART, JTAG, QSPI flash, USB FS).

The idea is the same as `kicad-tools` and `klayout-tools`: every command has a
machine-readable output, nothing needs a GUI click, and captures land in the
same viewer as the RTL simulation traces.

**Status: pre-alpha, 2026-12-21.** Fixed board-1 probe profiles, edge-triggered
capture with a timeout, decoded CSV, named VCD, saved-capture re-export and
run manifests are ready for iCEPi bench work. Each of the five bring-up
stages has an offline check that exits 1 when it fails: `slt pin-through`
(stage 1), `slt syncserial` (stage 2, the program loader), `slt uart`
(stage 3), `slt spi` (stage 4) and `slt i2c` (stage 5). The command for each
is under [Use](#use) and, stage by stage, in the bring-up guide's
[Capture, decode, inspect](docs/bringup.md#capture-decode-inspect).

The five checks, the parsers, timing measurements and lifecycle error
handling have synthetic/mock tests only. The checks' inputs so far are
exports written by `binexport.write_digital`; none has been verified on a
capture from hardware. The hardware evidence on file is a Logic Pro 16 smoke
test on 2026-09-21 through Logic 2.4.46: SPI/UART/I²C analyzer setup and
exports on flat probe inputs, with no protocol traffic. No iCEPi capture is
on file, so real protocol traffic, board wiring and live trigger completion
still await documented verification; see
[Validation before hardware arrival](docs/bringup.md#validation-before-hardware-arrival).
The MCP server exposes 15 tools, listed in `docs/mcp.md`.

Start with the [iCEPi + Raspberry Pi bring-up guide](docs/bringup.md) and the
editable [bench profiles](examples/).

Repository maintenance uses [Repo Skills](.agents/skills/repo/SKILL.md),
installed for Codex and Claude Code. `repo:all` runs its audit, public-surface
scan, documentation, cleanup, tool/dependency checks, and branch review.
Installer-owned copies retain their upstream formatting and are excluded from
this package's Ruff checks.

## What is here

| Piece | Depends on | Notes |
|---|---|---|
| `saleae_tools.binexport` | stdlib | Reads and writes Logic 2 binary exports, format versions 0 and 1, digital and analog. v0 files are exposed as single-chunk v1 so callers handle one shape. |
| `saleae_tools.vcd` | stdlib | `digital_*.bin` to one VCD for GTKWave / Surfer. Gaps between chunks render as `x`. |
| `saleae_tools.automation` | `logic2-automation` (extra) | Connect or launch, list devices, timed/edge-triggered capture, binary export. |
| `saleae_tools.profile` / `session` | stdlib / automation extra for live runs | TOML signal maps and analyzer settings, resolved for capture and for the offline decoders' `--profile`; capture/export bundles with run metadata and artifact hashes. |
| `saleae_tools.timing` | stdlib | Complete pulse widths and like-edge periods, excluding chunk gaps and partial boundary pulses. Optional min/max bounds turn a measurement into a pass/fail check; `--profile` with `--signal` measures named signals of a run directory, and `--record` keeps a bounded check's verdict. |
| `saleae_tools.uart` | stdlib | Offline UART frame decoder (parity, stop bits, framing errors) and repeating-pattern check; measures bit time, baud error and worst per-frame drift (in bits, where 0.5 is the mis-decode threshold) from intra-frame edges, excluding frames with too short an edge baseline; chunk-cut frames are counted as truncated. |
| `saleae_tools.spi` | stdlib | Offline SPI decoder (modes 0-3, word size, bit order) over `digital_N.bin` exports; reports MOSI/MISO words per CS transaction and counts truncated transactions and leftover bits. Each transaction also carries its shortest SCLK high and low time, CS lead and lag, and MOSI/MISO setup and hold; `--min-<interval>` limits in seconds make them a per-transaction check. Synthetic-tested only; no iCEPi SPI capture has been verified. |
| `saleae_tools.syncserial` | stdlib | Offline decoder for the program loader's custom synchronous serial interface (bring-up stage 2), which has no stock Logic 2 analyzer. A thin adapter over `saleae_tools.spi`: a required enable line gates each interval of fixed-width words, sampled on a selectable clock edge. Synthetic-tested only; no iCEPi loader capture has been verified. |
| `saleae_tools.i2c` | stdlib | Offline I2C decoder (START / repeated START / STOP, 7-bit address, ACK/NACK per byte) over `digital_N.bin` exports; `--expect ADDR:w|r:BYTES` asserts one transaction, and a controller-NACKed final read byte is not a failure. Each transaction also carries its shortest SCL low and high time, data setup and hold, START, repeated START and STOP timing and the bus free time before it; `--min-<interval>` limits in seconds make them a check. Synthetic-tested only; no iCEPi I²C capture has been verified. |
| `saleae_tools.pinthrough` | stdlib | Offline check for the bring-up stage 1 pin-through stub: over `clk`, `ui_in_0`, `uo_out_0`, `rst_n` and optional `ena` exports it verifies that reset forces the output level and that the output tracks the input by `--latency` clock edges, and exits 1 on a mismatch or a capture with no checked clock edge. Synthetic-tested only; no iCEPi pin-through capture has been verified. |
| `saleae_tools.manifest` | stdlib | Appends a check's inputs, effective settings and pass/fail to the `checks` list of a completed run's `run.json` (`--record`), hashing the bytes each check decodes and comparing them with the manifest's SHA-256, then replacing the file in one rename under a lock that keeps concurrent checks' entries. |
| `saleae_tools.align` / `vcdread` | stdlib | Compares a simulation VCD with a capture (VCD or exports) from a shared anchor edge, by edge tolerance or at simulation clock edges, telling jitter from wrong logic, missing activity and unobserved spans; reads a documented subset of VCD. Synthetic-tested only. |
| `saleae_tools.mcp` | stdlib | Enumerates the tools on Logic 2's built-in MCP server, since Saleae does not publish the list. |
| `slt` CLI | | `info`, `dump`, `vcd`, `timing`, `uart`, `spi`, `syncserial`, `i2c`, `pin-through`, `align`, `devices`, `capture`, `export`, `mcp-tools`. |
| [`docs/survey.md`](docs/survey.md) | | The open source landscape as of 2026-09-21, with the reasoning behind the choices above. |
| [`docs/ROADMAP.md`](docs/ROADMAP.md) | | Where the work stands, what comes next and what waits on the bench. |

## Install

```bash
uv sync --extra dev --extra automation   # development
pip install 'saleae-tools[automation]'    # once published
```

## Use

```bash
# Describe exports Logic 2 wrote (File > Export raw data > binary)
slt info captures/run1/digital_*.bin --json

# Bundle 16 channels into one VCD, named in channel order
slt vcd captures/run1/digital_*.bin -o run1.vcd --names sclk,mosi,miso,cs_n,...

# Talk to a running Logic 2 (Settings > Automation > enable automation server)
slt devices
slt capture -o captures/run2 --channels 0,1,2,3 --rate 100000000 --seconds 0.5 --vcd

# Validate the UART probe map without connecting to Logic 2
slt capture --profile examples/icepi-uart.toml --dry-run

# Capture/decode UART, with named VCD, .sal, and a run.json manifest
slt capture --profile examples/icepi-uart.toml -o captures/uart-001 --vcd --save --json

# Offline timing measurements (JSON, seconds)
slt timing captures/uart-001/digital_6.bin

# Bound a measurement so it can fail a run (exit 1 on a violation, including an empty distribution)
slt timing captures/uart-001/digital_6.bin --min-high-pulse 8e-6 --max-rising-period 9e-6

# The same bound by signal name, through the profile that captured the run; --record keeps the verdict in run.json
slt timing captures/uart-001 --profile examples/icepi-uart.toml --signal uart_tx --min-high-pulse 8e-6 --record

# Decode UART bytes and assert a repeating pattern (exit 1 on mismatch/errors)
slt uart captures/uart-001/digital_6.bin --baud 115200 --expect 55,00,ff

# Report measured baud and drift too; exit 1 when the pooled error exceeds --baud-tolerance
slt uart captures/uart-001/digital_6.bin --baud 115200 --baud-tolerance 0.02

# Or exit 1 when the worst single frame's drift exceeds --max-frame-drift bits (0.5 is the mis-decode threshold)
slt uart captures/uart-001/digital_6.bin --baud 115200 --max-frame-drift 0.2

# Decode SPI words (D0..D3 = sclk,mosi,miso,cs_n) and assert MOSI (exit 1 on mismatch, truncation or leftover bits)
slt spi captures/spi-001 --channels 0,1,2,3 --mode 0 --expect 9f,00,00

# The same, bounding the timing inside every transaction (exit 1 on a limit any transaction misses)
slt spi captures/spi-001 --channels 0,1,2,3 --mode 0 --expect 9f,00,00 \
  --min-sclk-high 1e-6 --min-sclk-low 1e-6 --min-cs-lead 2e-6 --min-mosi-setup 50e-9

# Decode the program loader's clocked serial (clk,data,mode from examples/icepi-loader.toml); not SPI, so no stock analyzer exists
slt syncserial captures/loader-001 --channels 12,11,10 --expect a5a5,1234

# Decode I2C transactions (scl,sda from examples/icepi-i2c.toml) and assert one (exit 1 on mismatch, unexpected NACK or truncation)
slt i2c captures/i2c-001 --channels 4,5 --expect 3c:w:01,02,03

# The same, bounding the timing of every transaction (exit 1 on a missed limit)
slt i2c captures/i2c-001 --channels 4,5 --expect 3c:w:01,02,03 \
  --min-scl-low 4.7e-6 --min-scl-high 4.0e-6 --min-data-setup 250e-9 --min-start-hold 4.0e-6

# Check the stage-1 pin-through (clk,ui_in_0,uo_out_0,rst_n[,ena] from examples/icepi-pin-through.toml):
# reset forces the output level and the output follows the input by --latency clock edges
# (exit 1 on a mismatch or a capture with no checked clock edge)
slt pin-through captures/pin-001 --channels 12,11,15,8,9 --latency 1

# The same decodes take the profile that captured the run in place of --channels and --baud:
# channels come from [signals], settings from the matching analyzer, and a flag such as
# --baud or --mode overrides the profile. --analyzer picks one of several analyzers of a type.
slt uart captures/uart-001 --profile examples/icepi-uart.toml --analyzer uart_tx --expect 55,00,ff
slt spi captures/spi-001 --profile examples/icepi-spi.toml --expect 9f,00,00
slt syncserial captures/loader-001 --profile examples/icepi-loader.toml --expect a5a5,1234
slt i2c captures/i2c-001 --profile examples/icepi-i2c.toml --expect 3c:w:01,02,03
slt pin-through captures/pin-001 --profile examples/icepi-pin-through.toml --latency 1

# Compare a simulation with a capture, each timed from its own rst_n rising edge; edges may
# move 20 ns (exit 1 on a discrepancy, 2 on bad flags, signals or files)
slt align sim.vcd captures/uart-001/capture.vcd --anchor rst_n --map uart_tx=uart_tx --tolerance 20e-9

# The same from the run's exports, sampling at the simulation's clock edges, 10 ns early
slt align sim.vcd captures/pin-001 --profile examples/icepi-pin-through.toml --scope tb.dut \
  --anchor rst_n --map uo_out_0=uo_out_0 --clock clk --setup 10e-9 --record

# Keep a check's verdict, pass or fail, in the run's run.json (opt-in; a check never writes without --record)
slt uart captures/uart-001 --profile examples/icepi-uart.toml --analyzer uart_tx --expect 55,00,ff --record

# Trigger on board-1's event marker, saving all 16 channels and decoded buses
uv run python scripts/capture-board.py --note 'test=bringup; RTL=<commit>'

# Or trigger on SPI chip select without an FPGA event marker
uv run python scripts/capture-board.py --protocol spi --trigger cs_n --edge falling

# Re-export a saved capture through Logic 2, without a connected Saleae
slt export captures/uart-001/capture.sal --profile examples/icepi-uart.toml \
  -o captures/uart-001-redecode --vcd

# Same, but launch Saleae's native headless server instead of the GUI
slt capture --headless -o captures/run3 --channels 0-3 --seconds 0.5 --vcd

# See what the Logic 2 MCP server offers (Settings > Automation > enable MCP server)
slt mcp-tools
```

Capture/export directories must be new or empty. `--note` records firmware
revision, test case and wiring in `run.json`; `--json` prints that manifest.
`--headless` requires the preview client described in the survey; the regular
PyPI client uses the running GUI automation server.

`status: "complete"` in `run.json` only says the exports were written. Add
`--record` to `slt pin-through`, `syncserial`, `uart`, `spi`, `i2c`, `align`,
or to `slt timing` with at least one bound, to append that check's verb, input
files, effective settings (expected words, tolerance, SPI or I2C timing limits,
or the `timing` bounds given) and `passed` to the manifest's `checks` list, next
to the artifact hashes.
`passed` is the same verdict as the exit status, so an exit-1 mismatch is kept
as `"passed": false`. Nothing is recorded, and the command exits 2, when the
run is not `complete`, an export no longer matches its recorded SHA-256, the
check could not be evaluated, or the manifest cannot be rewritten. A pass
without `--expect` only means the verb's built-in conditions held, and they
differ by verb: `uart` still passes a truncated frame. See
[Recording check results](docs/bringup.md#recording-check-results) and
[What a recorded pass rules out](docs/bringup.md#what-a-recorded-pass-rules-out).
Without `--record` a check never writes to the run directory.

With `--profile`, a decoder's positional argument is the run directory. It reads
each `digital_<n>.bin` through the profile's `[signals]` map and takes its
settings from the analyzer of its type: `Bit Rate`, `Parity Bit` and `Stop Bits`
for UART; `Clock State`/`Clock Phase` as the SPI mode, `Bits per Transfer`,
`Significant Bit` and `Enable Line` for SPI. A setting the offline decoder cannot
apply, such as 7-bit frames or an inverted line, exits 2 rather than decoding
with other settings than Logic 2 used; so does `--profile` together with
`--channels` or a list of channel files. `slt syncserial` and `slt pin-through`
have no analyzer to read; they take their channels straight from `[signals]`
(`clk`, `serial_data`, `mode` for the loader; `clk`, `ui_in_0`, `uo_out_0`,
`rst_n` and, when present, `ena` for the pin-through). `slt timing` has no
analyzer either, so it takes the run directory with `--profile` and names the
signals to measure with `--signal NAME[,NAME...]`; each row then carries its
`signal` name. `slt pin-through` reads
each edge's output just before the next active edge, so a positive clock-to-out
delay and a same-timestamp synthetic export check the same; its input, reset and
enable are read just before each edge. Tracking skips disabled edges and
resumes after enough fresh enabled edges to refill the pipeline after reset,
including when reset pulses between edges. Every selected channel needs an
export. For an ungated check, supply four channel numbers or files, or use a
profile without `ena`.

`slt spi` measures the timing inside every decoded transaction, where
`slt timing` only bounds one channel over the whole export: the shortest SCLK
high and low time (a pulse whose two edges are inside the transaction), the CS
lead (assertion to the first SCLK edge) and lag (last SCLK edge to
deassertion), and the MOSI and MISO setup (last data change to a sampling
edge) and hold (the edge to the next change). `--json` reports each with the
time it occurs at, as `timing` on the transaction. Eight `--min-<interval>`
limits in seconds (`--min-sclk-high`, `--min-sclk-low`, `--min-cs-lead`,
`--min-cs-lag`, `--min-mosi-setup`, `--min-mosi-hold`, `--min-miso-setup`,
`--min-miso-hold`) make them a check: every transaction must meet each limit
given, or the command exits 1 with a `violations` list naming the
transaction, the time, the limit and the observed value, while the decoded
words are still checked against `--expect`. Setup or hold with no data change
inside the transaction is reported as a lower bound reaching to the CS edge.
An interval a transaction never shows fails its limit, as does any limit
with no transaction decoded, rather than passing silently. A MISO limit
without a MISO capture, or a limit that is negative or not finite, exits 2.
With no limit given the text output and exit status are unchanged. Edges are
recorded to one sample period of the capture, so that is the resolution of
every interval.

`slt i2c` does the same for each I2C transaction: SCL low and high (complete
pulses between a START and its STOP), data setup (SDA change to the next SCL
rise) and hold (SCL fall to the next SDA change), START hold, repeated START
setup, STOP setup and the bus free time before the transaction. Eight
`--min-<interval>` limits in seconds (`--min-scl-low`, `--min-scl-high`,
`--min-data-setup`, `--min-data-hold`, `--min-start-hold`,
`--min-restart-setup`, `--min-stop-setup`, `--min-bus-free`) make them a check
that exits 1 with a `violations` list, while the bytes are still checked
against `--expect`. Unlike SPI, a transaction that cannot hold an interval (a
plain START has no repeated START setup) is not a violation; a limit whose
interval no transaction in the run shows is one. A stretched clock only
lengthens SCL low, so it cannot break a minimum. A limit that is negative or
not finite exits 2, and with no limit given the text output and exit status are
unchanged. The resolution is one sample period of the capture. The
[bench workflow](docs/bringup.md#protocol-emulator-milestones) defines each
interval and its edge cases.

`slt align` has its own rules for the window, the tolerance and clocked
sampling; see
[Compare a capture with a simulation](docs/bringup.md#compare-a-capture-with-a-simulation),
which also has an example that runs without hardware.

## Enabling the servers in Logic 2

Both are off by default and both are toggled in the GUI:
**Settings > Automation** (or the Automation button in the bottom bar).

| Server | Port | Client |
|---|---|---|
| Automation (gRPC) | 10430 | `logic2-automation`, this package |
| MCP (Streamable HTTP) | 10530 | `claude mcp add --transport http logic2 http://127.0.0.1:10530` |

The native headless server (no Electron, no display) is a preview from
2026-08-08. See `docs/survey.md` for where to get it.

## Layout

```
src/saleae_tools/   package
tests/              synthetic-fixture tests, no hardware needed
docs/               survey and notes
examples/           editable iCEPi probe maps and analyzer profiles
scripts/            board capture helper with unique run directories
extensions/         Logic 2 HLA extensions (empty for now)
```

MIT licensed.
