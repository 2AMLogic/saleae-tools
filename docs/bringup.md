# iCEPi + Raspberry Pi bench workflow

Updated 2026-12-21. This guide covers capturing from the iCEPi Zero with the
Logic Pro 16 and checking each of the five bring-up stages. Every stage has
an offline check that exits 1 when it fails: `slt pin-through` (stage 1),
`slt syncserial` (stage 2, the program loader), `slt uart` (stage 3),
`slt spi` (stage 4) and `slt i2c` (stage 5). The command for each is under
[Capture, decode, inspect](#capture-decode-inspect); what each stage
exercises is in the table under
[Protocol-emulator milestones](#protocol-emulator-milestones).

The five checks are synthetic-tested only: their inputs so far are exports
written by `binexport.write_digital`. The hardware evidence on file is a
Logic Pro 16 smoke test on 2026-09-21, which exercised capture, exports and
analyzer setup on flat probe inputs, with no protocol traffic. No iCEPi
capture is on file, so FPGA pin assignments, gateware, real protocol traffic
and live trigger completion still await documented verification on the
board; see [Validation before hardware arrival](#validation-before-hardware-arrival).

## Start with UART and a repeating FPGA pattern

Keep the Logic Pro 16 attached to the Mac running Logic 2. Use the Raspberry
Pi to coordinate programming, reset and UART traffic. Start with a repeating
pattern in the FPGA so a short timed capture includes traffic, without
depending on Linux/SSH scheduling to start a transaction at the right instant.

| Component | First job |
|---|---|
| Raspberry Pi | Coordinate the test; send/receive UART bytes once the interface is routed |
| iCEPi | Run the DUT and an initial repeating test pattern |
| Saleae + Mac | Observe physical pins, decode, save raw data and VCD |
| RTL simulation | Supply expected bytes and cycle counts for the same test case |

The board's [upstream repository](https://github.com/cheyao/icepi-zero)
identifies it as an ECP5 board and documents onboard USB JTAG/UART support.
Use its hardware files for the **received PCB revision** and the FPGA
wrapper's LPF to assign pins. A USB UART route can avoid Pi header setup if
the chosen gateware exposes it. Otherwise enable a free Pi UART with its
serial console disabled. Check the Pi model: `/dev/serial0` can refer to the
Pi 5 debug connector instead of the GPIO header. See the
[Raspberry Pi UART documentation](https://www.raspberrypi.com/documentation/computers/configuration.html#configuring-uarts).

The emulator specification calls for **controller** SPI and I²C. A MOSI→MISO
loopback is a useful first SPI receive check; a separate FPGA responder or a
known peripheral can follow. For I²C, use a known target or a small FPGA
target with physical open-drain pins and pull-ups. Pi `spidev` is normally
the controller side, so using it as the emulator's SPI responder needs a
different setup; see the [Pi SPI documentation](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html#serial-peripheral-interface-spi).

## Probe assignments

Plan of record: **board-1 is the instrumented reference**, with the same
header assignments on all five Pi Zero 2 W + iCEPi boards. The Logic Pro 16
stays on the Mac and taps board-1's signals. Probing a bus does not consume
additional GPIO. All profiles use this fixed harness; changing protocols
does not require moving probes. The FPGA wrapper/LPF still needs to implement
these assignments for the received board revision before wiring is validated.

The numbers in `examples/*.toml` are **Saleae channel numbers**, not physical
header pins, BCM GPIO numbers, or FPGA package pads:

| Saleae | Signal | Physical header pin | Pi BCM GPIO | Intended role |
|---|---|---|---|---|
| D0 | `sclk` | 23 | 11 | SPI clock |
| D1 | `mosi` | 19 | 10 | SPI controller → target |
| D2 | `miso` | 21 | 9 | SPI target → controller |
| D3 | `cs_n` | 24 | 8 | SPI chip select, active low |
| D4 | `scl` | 5 | 3 | I²C clock, open drain |
| D5 | `sda` | 3 | 2 | I²C data, open drain |
| D6 | `uart_tx` | 10 | 15 | FPGA → Pi RX |
| D7 | `uart_rx` | 8 | 14 | Pi TX → FPGA |
| D8 | `rst_n` | 11 | 17 | Pi → DUT reset, active low |
| D9 | `ena` | 13 | 27 | Pi → DUT enable |
| D10 | `mode` | 15 | 22 | Pi → program-loader mode (`ui_in[7]`) |
| D11 | `serial_data` / `ui_in_0` | 16 | 23 | Pi → loader data / pin-through input |
| D12 | `clk` | 18 | 24 | Slow DUT clock or output clock monitor; select one driver per test |
| D13 | `event` | 22 | 25 | FPGA → test-start/event marker; Pi input |
| D14 | `error` | 29 | 5 | FPGA → error/status; Pi input |
| D15 | `uo_out_0` | 31 | 6 | FPGA → pin-through output / spare debug; Pi input |

Connect Saleae ground to a header ground (for example physical pin 6), using
short ground leads near signals where practical. Start with D0–D7 and ground;
add D8–D15 as their gateware is implemented. Keep physical pins 27/28
(GPIO0/1) available for Pi HAT identification. Header numbering is supported
by the [Pi GPIO documentation](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html#gpio)
and the [iCEPi v1.3 PCB](https://github.com/cheyao/icepi-zero/blob/main/hardware/v1.3/icepi-zero.kicad_pcb).
D8–D15's functions are our wrapper plan, not existing iCEPi firmware features.

For the emulator's SPI/I²C **controller** tests, disable the Pi's controller
drivers on those pins and leave them as inputs. Use a loopback, FPGA responder
or peripheral as described above. Pi-generated SPI/I²C traffic is appropriate
when the FPGA runs a target/responder design. UART remains available for Pi
coordination. Never enable two push-pull drivers on a shared net.

Power plan: remove **physical contacts 1 and 17 from the inter-board riser**
to separate the boards' regulated 3.3 V outputs. Supply the Pi through its
micro-USB power input from the planned 5 V / 4 A PoE supply, and feed iCEPi
through header pins 2/4 plus common ground. Both boards still generate their
own 3.3 V. The 4 A supply rating does not establish the rating of the Pi's
connector/cable/PCB path; verify voltage under the combined load. On v1.3,
USB VBUS and header 5 V are directly connected, so a powered USB cable to
another computer introduces another supply onto that rail.

This is our circuit-based stacking plan, pending received-revision checks:
the [iCEPi maintainer confirms 5 V input](https://github.com/cheyao/icepi-zero/issues/29#issuecomment-4495522851),
and the [Pi HAT guide prohibits external power on its 3.3 V header pins](https://github.com/raspberrypi/hats/blob/master/designguide.md#back-powering-the-pi-via-the-gpio-header).
We found no explicit iCEPi instruction to remove contacts 1/17. Saleae needs
signal and ground connections, not a connection to either 3.3 V supply pin.

Verify bank voltage and signal directions. `threshold_v = 3.3` selects
Saleae's 3.3 V logic preset for a verified 3.3 V bank; it does not set a
literal 3.3 V comparator trip point. I²C needs pull-ups and open-drain drivers.

`icepi-board.toml` records all 16 channels and decodes SPI mode 0, I²C and
115200 8N1 UART. Other profiles select only their bus/control channels plus
D13. The pin-through profile calls D11 `ui_in_0`; the loader and board
profiles call that same wire `serial_data`.

`uart_tx`/`uart_rx` are named from the DUT's perspective. Start at a slow
test clock for the pin-through and loader checks. At 100 MS/s each sample
is 10 ns; a 50 MHz clock only gets two samples per cycle, insufficient for
useful margin measurements. Use a supported higher Saleae rate with fewer
channels when needed, and record it. Digital captures do not measure analog
rise time or prove metastability margins.

## Capture, decode, inspect

Run from this checkout on the Mac. Enable Logic 2's **automation server** in
Settings > Automation (10430); the MCP toggle (10530) is independent.

```bash
uv sync --extra dev --extra automation
uv run slt devices --json

# Resolve channel references and validate without hardware or file writes.
uv run slt capture --profile examples/icepi-uart.toml --dry-run

# With repeating UART traffic already running on the FPGA:
uv run slt capture --profile examples/icepi-uart.toml \
  -o captures/uart-001 --save --vcd --json \
  --note 'RTL revision + bitstream hash; firmware test; board revision; wiring'

# Pulse widths and periods from exports, with no Logic 2 dependency:
uv run slt timing captures/uart-001/digital_6.bin
uv run slt timing captures/uart-001 --profile examples/icepi-uart.toml --signal uart_tx,uart_rx

# Stage 1: check the pin-through registers (exit 1 on a reset or tracking mismatch, or no checked edge):
uv run slt pin-through captures/pin-001 --channels 12,11,15,8,9 --latency 1

# Stage 2: decode the loader's clocked serial, gated on MODE, and assert the shifted words:
uv run slt syncserial captures/loader-001 --channels 12,11,10 --expect a5a5,1234

# Stage 3: decode bytes and assert the repeating pattern (exit 1 on mismatch or frame errors):
uv run slt uart captures/uart-001/digital_6.bin --baud 115200 --expect 55,00,ff

# Stage 3, continued: read the measured baud and drift back, failing past a tolerance
# (the pooled baud error; --max-frame-drift 0.2 instead fails on the worst single frame):
uv run slt uart captures/uart-001/digital_6.bin --baud 115200 --baud-tolerance 0.02
uv run slt uart captures/uart-001/digital_6.bin --baud 115200 --max-frame-drift 0.2

# Stage 4: decode SPI words from the exports and assert MOSI (and optionally --expect-miso); exit 1 on mismatch, truncation or leftover bits:
uv run slt spi captures/spi-001 --channels 0,1,2,3 --mode 0 --expect 9f,00,00

# Stage 4, continued: bound the timing inside every transaction (exit 1 on a limit any transaction misses):
uv run slt spi captures/spi-001 --channels 0,1,2,3 --mode 0 --expect 9f,00,00 \
  --min-sclk-high 1e-6 --min-sclk-low 1e-6 --min-cs-lead 2e-6 --min-cs-lag 2e-6 --min-mosi-setup 50e-9

# Stage 5: decode I2C transactions and assert one (exit 1 on mismatch, unexpected NACK or truncation):
uv run slt i2c captures/i2c-001 --channels 4,5 --expect 3c:w:01,02,03

# Stage 5, continued: bound the timing of every transaction (exit 1 on a missed limit).
# These are the 100 kHz I2C minimums, for one capture that holds a repeated START and a second transaction:
uv run slt i2c captures/i2c-001 --channels 4,5 --expect 3c:w:01,02,03 \
  --min-scl-low 4.7e-6 --min-scl-high 4.0e-6 --min-data-setup 250e-9 --min-data-hold 0 \
  --min-start-hold 4.0e-6 --min-restart-setup 4.7e-6 --min-stop-setup 4.0e-6 --min-bus-free 4.7e-6

# Each decode also takes the profile that captured the run instead of --channels and --baud.
# --analyzer picks between icepi-uart.toml's two Async Serial analyzers:
uv run slt uart captures/uart-001 --profile examples/icepi-uart.toml --analyzer uart_tx --expect 55,00,ff
uv run slt syncserial captures/loader-001 --profile examples/icepi-loader.toml --expect a5a5,1234
uv run slt spi captures/spi-001 --profile examples/icepi-spi.toml --expect 9f,00,00
uv run slt i2c captures/i2c-001 --profile examples/icepi-i2c.toml --expect 3c:w:01,02,03
uv run slt pin-through captures/pin-001 --profile examples/icepi-pin-through.toml --latency 1

# Add --record to keep a check's verdict, pass or fail, in the run's own run.json.
# Without it a check only reads the run directory.
uv run slt uart captures/uart-001 --profile examples/icepi-uart.toml --analyzer uart_tx --expect 55,00,ff --record
uv run slt timing captures/uart-001 --profile examples/icepi-uart.toml --signal uart_tx \
  --min-high-pulse 8e-6 --max-rising-period 9e-6 --record

# Re-decode an existing .sal with edited analyzer settings; no device needed.
uv run slt export captures/uart-001/capture.sal \
  --profile examples/icepi-uart.toml -o captures/uart-001-redecode --vcd --json
```

With `--profile` a decoder takes the run directory, reads each channel through
the profile's `[signals]` map and takes its settings from the analyzer of its
type, so the decode matches what `decoded.csv` shows. `--baud`, `--mode` and the
other flags still override the profile. `slt syncserial` has no analyzer to
read; it takes `clk`, `serial_data` and `mode` from `icepi-loader.toml`, with
bits, edge and enable polarity left to the flags. `slt pin-through` likewise
takes `clk`, `ui_in_0`, `uo_out_0`, `rst_n` and, when the profile has it, `ena`
from `icepi-pin-through.toml`. `slt timing` has no analyzer to name its
channels either, so it takes the run directory with `--profile` only together
with `--signal NAME[,NAME...]`, the signals to measure, and each row of its
report carries that `signal` name. A setting the offline decoder
cannot apply, such as 7-bit frames or an inverted line, exits 2 rather than
decoding with other settings than Logic 2 used, as does `--profile` together
with `--channels` or a list of channel files.

Each output directory must be new or empty. A run writes:

- `digital_<n>.bin`: raw data for the selected channels.
- `decoded.csv`: Logic 2's analyzer data table, when the profile has analyzers.
- `capture.vcd`: named traces with `--vcd`; open alongside simulation in Surfer/GTKWave.
- `capture.sal`: original capture plus configured analyzers, with `--save`.
- `run.json`: status, resolved profile, requested acquisition settings, versions,
  selected device, user note, and SHA-256 hashes of the completed artifacts.
  Checks run later with `--record` add a `checks` list (next section).

## Recording check results

`status: "complete"` says the exports were written, not that they passed
anything. `--record` on a stage check (`slt pin-through`, `slt syncserial`,
`slt uart`, `slt spi`, `slt i2c`), on `slt align` or on a bounded `slt timing`
appends that
check's verdict to the `run.json` beside the exports it read, so a copied run
directory says which assertions it passed and failed without rerunning them.
It works with `--profile`, `--channels` or plain channel files, as long as
every file read sits in one run directory. Without `--record` a check never
writes there.

```bash
uv run slt uart captures/uart-001 --profile examples/icepi-uart.toml --analyzer uart_tx \
  --expect 55,00,ff --record        # exit 0, appends "passed": true
uv run slt uart captures/uart-001 --profile examples/icepi-uart.toml --analyzer uart_tx \
  --expect 55,00,fe --record        # exit 1, appends "passed": false
uv run slt timing captures/uart-001 --profile examples/icepi-uart.toml --signal uart_tx \
  --min-high-pulse 8e-6 --record    # exit 0 or 1, by whether every pulse met the bound
```

Each entry of `checks` holds the settings the check applied and its outcome:

```json
{
  "verb": "uart",
  "passed": true,
  "recorded_at": "2026-12-21T17:04:05.123456+00:00",
  "saleae_tools_version": "0.1.0",
  "profile": "examples/icepi-uart.toml",
  "inputs": [{"role": "input", "file": "digital_6.bin", "sha256": "9f2c..."}],
  "settings": {
    "baud": 115200.0,
    "parity": "none",
    "stop_bits": 1,
    "baud_tolerance": null,
    "max_frame_drift": null,
    "expect": [85, 0, 255]
  }
}
```

`passed` is the value that sets the exit status: `true` with exit 0, `false`
with exit 1. A failed assertion is recorded exactly like a passing one.
`settings` are the effective values after the profile and the flags were
combined; expected words are integers, as in the `--json` reports, and an
assertion that was not given is `null`. With no expectation, tolerance, drift
limit or timing limit, `passed` says only that the verb's own built-in
conditions held, and those differ by verb
([What a recorded pass rules out](#what-a-recorded-pass-rules-out)).
`profile` is the `--profile` path as typed, or `null`.

| Verb | `inputs` roles | `settings` |
|---|---|---|
| `pin-through` | `clk`, `input`, `output`, `reset`, and `enable` when read | `edge`, `latency`, `reset_active_high`, `reset_level`, `enable_active_high` (`null` without an enable) |
| `syncserial` | `clk`, `data`, `enable` | `bits`, `lsb_first`, `edge`, `enable_active_high`, `expect` |
| `uart` | `input` | `baud`, `parity`, `stop_bits`, `baud_tolerance`, `max_frame_drift`, `expect` |
| `spi` | `sclk`, `mosi`, `miso` when read, `cs_n` | `mode`, `bits`, `lsb_first`, `cs_active_low`, `expect`, `expect_miso`, `min_sclk_high`, `min_sclk_low`, `min_cs_lead`, `min_cs_lag`, `min_mosi_setup`, `min_mosi_hold`, `min_miso_setup`, `min_miso_hold` |
| `i2c` | `scl`, `sda` | `expect` with `address`, `read` and `data`; `min_scl_low`, `min_scl_high`, `min_data_setup`, `min_data_hold`, `min_start_hold`, `min_restart_setup`, `min_stop_setup`, `min_bus_free` |
| `timing` | each `--signal` name, else each file's stem | the bounds given: `min_high_pulse`, `max_low_pulse`, ... in seconds |

`timing` keeps one entry per command however many signals it measured, and
`passed` is `true` only when every export met every bound. `--record` without a
bound is refused (exit 2): there would be no assertion, so a recorded pass
would say nothing. So are two files with one stem, which could not both be
kept.

### What a recorded pass rules out

`passed: true` means every condition below held for the exports, plus whatever
was asserted with `--expect`, `--expect-miso`, `--baud-tolerance`,
`--max-frame-drift`, a `--min-<interval>` limit or a `slt timing` bound. The
built-in conditions are not the same for every verb. In particular, only `uart`
lets a truncated frame through:

| Verb | Fails `passed` without any expectation | Does not fail it |
|---|---|---|
| `uart` | a frame with a framing error or a parity error | a frame cut off by the end of the capture (counted as truncated and not decoded, so a capture holding only one prints `0 frames` and `1 truncated` and still passes; `--max-frame-drift` does not check it either); a baud rate that differs from `--baud` (only `--baud-tolerance` checks it, pooled over all frames, and `--max-frame-drift` the worst single measured frame); a frame excluded from the baud measurement for want of an edge baseline, such as `ff` (`--max-frame-drift` skips it too, and fails only when no frame at all is measurable); a capture with no frames |
| `spi` | a transaction cut off by the end of the capture; leftover bits that fill no word; with a `--min-<interval>` limit given, a transaction whose shortest interval is below it or that never shows that interval, and a capture with no transactions | wrong or missing words (`--expect`, `--expect-miso`); a capture with no transactions when no timing limit is given; any interval no limit was given for |
| `syncserial` | an interval cut off by the end of the capture; leftover bits that fill no word | wrong or missing words (`--expect`); a capture with no intervals |
| `i2c` | a transaction cut off by the end of the capture; an unexpected NACK (an address NACK, or a data NACK on a write); with a `--min-<interval>` limit given, a transaction whose shortest interval is below it, and a capture in which no transaction shows that interval | a wrong or missing transaction (`--expect`); a capture with no transactions when no timing limit is given; a transaction without the interval, when another has it; any interval no limit was given for |
| `pin-through` | an output that differs from the level reset forces or from the input `--latency` edges earlier; no checked clock edge at all | nothing further: the check is its own assertion |
| `align` | any [discrepancy](#results) between the mapped signals in the window | signals not mapped, time outside the window, edge shifts within `--tolerance`, and with `--clock` anything between sample points on the simulation side |
| `timing` | is never recorded without a bound; with one, a pulse or period outside it, and a bounded distribution with no measurement at all | every distribution left unbounded |

So a `uart` entry with `"expect": null`, `"baud_tolerance": null` and
`"max_frame_drift": null` says only that the frames it could decode had valid
framing and parity. Give `--expect`, `--baud-tolerance` where the pooled rate
matters and `--max-frame-drift` where a single frame's drift does, when the
recorded verdict has to say more. The `settings` of each entry show which
assertions were made. For `timing` they are the bounds that were applied, so the
entry says exactly which pulse widths and periods were checked.

### When nothing is recorded

With `--record`, exit 0 means a pass was recorded and exit 1 means a fail was
recorded. Nothing is recorded, and the command exits 2, when:

- the directory has no readable version-1 `run.json`, or its status is
  `running`, `failed` or `timeout`. This is refused before the check prints
  anything. The same check without `--record` still runs on such a directory.
- `slt timing` was given `--record` without a bound.
- an export the check reads is not listed under `artifacts`, cannot be read,
  or does not have the SHA-256 recorded there. Each export is read once, and
  that read is both hashed and decoded, so the digest in an entry is of the
  bytes the verdict is about, even if the file is replaced while the check
  runs. A recorded verdict therefore always describes the bytes the manifest
  hashes, and the manifest is compared with those digests again just before
  the entry is written.
- the check could not be evaluated: a malformed export, one it cannot read,
  an invalid flag (`--baud nan`, `--signal` without `--profile`) or any other
  error the verb reports instead of a verdict.
- the result cannot be written (a read-only `run.json` or directory, a full
  disk). `run.json` is replaced in one rename, so a failed write leaves the
  previous manifest whole, and the exit status is 2 whether the check passed
  or failed, because neither verdict was kept.
- another check recording into the same run holds its lock for more than 10
  seconds (see below).

`slt timing` gives exit 2 for an export it cannot read under `--profile` or
`--signal` as well, without recording anything. Only `slt timing FILE` with
none of those flags still reports an unreadable file as exit 1, the status of
a missed bound; do not read a 1 from that form as a measured violation.

Entries are only appended. Earlier entries and every other field stay as the
run wrote them, and `schema_version` stays 1.

Checks may record into one run at the same time. Each takes a lock on the
empty `.run.json.lock` file it leaves beside `run.json` while it reads the
manifest, adds its entry and renames the new file into place, so the checks
take turns and every entry that was reported as recorded is in the list. The
operating system drops the lock when its holder exits, so a killed check does
not block the next one. The lock file is not an artifact; delete it only when
no check is running.

## Compare a capture with a simulation

`slt align` compares a simulation VCD with a capture offline. The two were
timed from unrelated starts, so each has the time of its own **anchor edge**, a
shared reset release or event marker, subtracted before anything is compared.

```bash
# A capture VCD from `slt vcd` or `slt capture --vcd`, signals named explicitly as sim=capture
uv run slt align sim.vcd captures/uart-001/capture.vcd \
  --anchor rst_n --map uart_tx=uart_tx --tolerance 20e-9

# A run directory: its digital_<n>.bin exports, named by the profile's [signals].
# With no --map, every profile signal is compared with the simulation signal of the same name.
uv run slt align sim.vcd captures/pin-001 --profile examples/icepi-pin-through.toml \
  --scope tb.dut --anchor rst_n --map ui_in_0=ui_in_0 --map uo_out_0=uo_out_0 \
  --clock clk --setup 10e-9 --json
```

This example needs no hardware. The capture starts 5 µs before the simulation
does and its `tx` edges are a few nanoseconds off:

```bash
cat > /tmp/sim.vcd <<'END'
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! rst_n $end
$var wire 1 " tx $end
$upscope $end
$enddefinitions $end
#0 0! 1"
#100 1!
#200 0"
#300 1"
#600
END
cat > /tmp/cap.vcd <<'END'
$timescale 1ns $end
$var wire 1 ! rst_n $end
$var wire 1 " tx $end
$enddefinitions $end
#0 0! 1"
#5100 1!
#5212 0"
#5292 1"
#5600
END
uv run slt align /tmp/sim.vcd /tmp/cap.vcd --anchor rst_n --map tx=tx --tolerance 20e-9  # exit 0
uv run slt align /tmp/sim.vcd /tmp/cap.vcd --anchor rst_n --map tx=tx --tolerance 10e-9  # exit 1
```

### Signals and anchors

- `--map SIM=CAP` names one signal to compare and repeats. Without it,
  `--profile` compares each of its signals by the same name on both sides.
- A name is a signal's full hierarchical path (`tb.dut.tx`) or any unambiguous
  tail of it (`tx`); several matches are accepted only when they are aliases of
  one signal. With `--scope tb.dut`, every simulation name (`--map`, the profile
  names, `--anchor`, `--clock`) is exactly `tb.dut.<name>`. A bit of a vector is
  `name[i]`.
- `--anchor SIM[=CAP]` is required. Time zero in each trace is the
  `--occurrence`-th (default 1) `--anchor-edge` (default `rising`) of that
  trace's anchor signal. Only a change from 0 to 1 or from 1 to 0 is an edge: a
  first value, and a change from `x` or `z`, is not.

### Window

`--after`, `--window`, `--setup` and `--tolerance` are in seconds, read exactly
as written. The first three must be whole numbers of femtoseconds (else exit 2);
a `--tolerance` between two rounds down. Comparison covers
`[after, after + window)` relative to the anchor: the start is included and the
end is not. `--after` defaults to 0; write a negative one as
`--after=-1e-6`. Without `--window` the end is where the first of the two traces
ends, its last timestamp, so only the shared part is compared: check the
reported window covers the activity you care about. With `--window`, both
traces must cover all of it, or the comparison fails.

### Without a clock: `--tolerance`

`--tolerance` (seconds, required, 0 allowed) is how far an edge may move.

- Levels must agree, and edges pair one to one, in order, with the same
  direction and no more than the tolerance apart, **inclusive**. Each edge is
  timed from the anchor, so drift that accumulates past the limit fails.
- It is not a glitch filter. A pulse that one side has and the other lacks
  fails however narrow it is, even when narrower than the tolerance.
- An edge just inside the window may pair with one just outside it, on either
  side, so jitter across a boundary passes. A partner that a trace ends before
  showing is missing: keep the end of the window clear of edges, or simulate
  past it.
- Set the tolerance from the sample period of the capture plus the real delays
  the simulation does not model. A tolerance near half a signal's period cannot
  tell neighbouring edges apart.

### With a clock: `--clock`

`--clock SIM` names a **simulation** signal, which is the reference clock for
both traces; the capture's clock is not used. For each `--clock-edge` (default
`rising`) at time `t` in the window, both traces are read at `p = t - setup`,
when `p` is after the window's start. `--setup` is in seconds and defaults to 0.

The value read is the one held **just before** `p`: a change on the same
timestamp as `p` is not seen, so with `--setup 0` a register that updates on
the clock edge is read before it updates, as hardware samples it. Capture edges
are only as accurate as the sample period, so give a `--setup` that puts `p`
well clear of data changes, for example a quarter of the period. Both traces
are read at the same time from the anchor, so a bench clock that drifts from
the simulated one eventually reads the neighbouring bit.

### Unknowns

A capture `x` or `z`, a gap between export chunks or a missing span anywhere in
the window fails as `capture_unknown`, even within the tolerance or between
clock samples: that logic was not observed. A simulation `x` or `z` fails as
`sim_unknown` wherever its value is needed, which without a clock is the whole
window and with one is the sample points and the clock itself.

Discrepancies are ordered by time. Without a clock, an edge that goes
unmatched up to a tolerance before an unknown, on the same mapping, may have
its partner inside it, so the unknown is reported instead. Export times are
read to 1 fs and chunk bounds are never snapped, so even a sub-picosecond gap
between chunks is unknown (the export's doubles resolve about 60 fs at 300 s;
identical bounds leave no gap). Chunks
that overlap or hold transitions outside themselves are malformed (exit 2).

### Results

Exit 0 is a match, 1 a failed comparison, and 2 an invalid flag, a signal that
is absent or ambiguous, or an input that is malformed or unreadable. A failure
prints (and `--json` reports as `first_discrepancy`) the earliest discrepancy:
the signal, its time from the anchor and in each trace, and the expected
(simulation) and observed (capture) values.

| `reason` | Meaning |
|---|---|
| `level_mismatch` | the levels differ, at the window's start or at a sample point |
| `edge_shift` | the paired edges are further apart than the tolerance |
| `missing_transition`, `extra_transition` | a simulation edge with no capture edge, or the reverse |
| `capture_unknown`, `sim_unknown` | that trace has no 0 or 1 where one is needed |
| `missing_anchor` | a trace has no such anchor edge; `missing_anchor` lists which |
| `no_overlap` | the traces share nothing after `--after` |
| `no_samples` | `--clock` found no eligible edge |

`--record` appends an `align` entry to the capture's `run.json` for every
comparison, passed or failed. The capture must be a completed run's exports, or
a VCD listed among its artifacts (`capture.vcd` from `slt capture --vcd`);
anything else, or an altered file, exits 2 and leaves the manifest alone. The
entry holds the exports' SHA-256, and in `settings` the simulation file's name
and SHA-256, the mappings, anchor, window, tolerance or clock settings and the
`reason`.

### Supported VCD

`$timescale` of 1, 10 or 100 `s` to `fs` (required), nested scopes, aliases,
scalar `wire` and `reg`, single bits of their binary vectors, `0 1 x z` in either
case and the `$dumpvars` family. Other variable types may be declared but not
selected; real and string changes are skipped, except on an identifier declared
`wire` or `reg`. Anything else is rejected.
Several changes of one signal on one timestamp collapse to the last, so delta
cycle glitches are not compared. Like the other offline checks this is
synthetic-tested only; no capture from hardware has been compared.

## Triggered acquisition

Run this on the Mac to capture the next rising edge of the **FPGA event marker
on D13 / header pin 22**, followed by 50 ms of data:

```bash
uv run python scripts/capture-board.py --dry-run
uv run python scripts/capture-board.py --note 'test=uart-55; RTL=<commit>; bitstream=<sha256>'

# Before the marker exists, use SPI chip-select assertion instead:
uv run python scripts/capture-board.py --protocol spi --trigger cs_n --edge falling

# DUT reset release, keeping 20 ms before and 100 ms after:
uv run python scripts/capture-board.py --trigger rst_n --pre .02 --post .1

# Collect three separate transactions, rearming between runs:
uv run python scripts/capture-board.py --count 3 --timeout 60
```

The helper saves binary exports, decoded CSV, `.sal`, VCD and `run.json` under
`captures/board-1/<UTC timestamp>-<protocol>-<run>/`. `--board board-2` changes
the recorded identity/output path when the probes are moved; it does not
select a board electronically. `--device` selects a Saleae when several are
connected. Failures stop a repeated series; already completed runs remain.
There are gaps while exporting and rearming, so this is not lossless streaming.

Wait for **"Capture started"** before initiating a Pi test in another terminal.
This reports Logic 2's successful start response; its API exposes no separate
hardware-ready acknowledgement. Allow the requested prehistory to accumulate
before the event. The FPGA wrapper should hold D13 low at idle and raise it
just before the transaction (a pulse at least 1 μs wide is a useful initial
convention). Keep Pi GPIO25 an input. Once triggered, later edges do not
restart that capture. Gateware must implement the marker before using it.

Equivalent CLI, useful in your own scripts:

```bash
uv run slt capture --profile examples/icepi-spi.toml \
  --trigger cs_n --edge falling --pre .01 --post .05 --timeout 30 \
  -o captures/spi-trigger-001 --save --vcd --json
```

`[trigger]` in a TOML profile accepts `signal`, `edge` (`rising`/`falling`),
`pre_trigger_s`, `post_trigger_s`, and `timeout_s`. The trigger signal must be
in `[signals]`; the dry run validates this without the SDK or hardware. CLI
options override those fields. `--timed --seconds .1` disables a profile's
trigger. `--seconds` otherwise applies only to timed capture.

The timeout covers waiting for the edge **and completing post-trigger data**,
not exports. On timeout the command exits nonzero, attempts to close the
capture, writes `status: "timeout"`, and exports no successful capture bundle.
If cleanup fails, the error and manifest say to check Logic 2. Setup/cleanup
RPCs also have deadlines. Ctrl-C cancels the wait and attempts cleanup.
`capture_started_at` records the host start acknowledgement, not the sampled
trigger timestamp. `status: "complete"` means acquisition/export completed,
not that protocol contents passed an assertion; that verdict is a `checks`
entry added by a check run with `--record`.

Prehistory is requested using Saleae's total-window trimming; it is not a
guarantee of that many seconds before an early trigger. The capture buffer is
256 MB; high transition density or a long wait can exhaust it and fail the
run. Logic 2 can round recording windows. Trigger handling uses the SDK's
`WaitCapture` gRPC call with a deadline because SDK 1.0.11's public `wait()`
has no timeout parameter. It never combines `wait()` with `stop()`; see the
[Saleae capture API](https://saleae.github.io/logic2-automation/automation.html#saleae.automation.Capture.wait).

Check `status == "complete"`. A failed/interrupted run can leave partial
artifacts and a `failed` manifest; a trigger timeout produces `timeout`.
A process killed abruptly can leave
`running`. Neither is evidence of a successful capture. A complete run means
the files were produced, **not** that their decoded contents pass a test:
look for a `checks` entry with `"passed": true` ("Recording check results").
Record the RTL/bitstream/firmware identity explicitly with `--note`; the tool
does not infer what is programmed into the FPGA. Captures under `captures/`
are gitignored.

Acquisition settings in the manifest are the requested settings. Logic 2
can round capture duration; `slt info`/`slt timing` report exported bounds.
When re-exporting `.sal`, `acquisition` is `null`: profile rate/duration do
not describe the original capture. Only channel selection, names and decoder
settings are applied. Loading and conversion go through Logic 2's API.

`timing` always prints JSON, in seconds. High/low pulse statistics include
only intervals bounded by two observed edges. Leading/trailing partial
levels and gaps between chunks are excluded. Rising/falling periods are
calculated within chunks and can include idle time between transactions.
Empty distributions have count 0 and null min/max/mean; they must not be
interpreted as a passing timing check or a baud estimate — `slt uart --baud`
is the verb that measures baud, from the edges inside decoded frames;
`--baud-tolerance` turns the pooled baud error into a failing check and
`--max-frame-drift` the sampling drift of the worst single frame. That rule is
enforced, not just advised: `--min-high-pulse`, `--max-high-pulse` and their
low-pulse, rising-period and falling-period counterparts (all in seconds) add
a `violations` list to each file's JSON and exit 1 when any bound is missed,
and an empty distribution violates **either** bound because nothing was
measured. With no bound given the output and exit status are unchanged.
Bounds that no capture could satisfy -- not finite, negative, or a minimum
above its own maximum -- exit 2 before any file is read.

Those bounds describe one channel over the whole export: they cannot tell a
slow gap between transactions from a slow clock inside one, and they measure
no signal against another. `slt spi` measures the timing that stage 4 asks
for inside each decoded transaction instead ("Protocol-emulator
milestones", stage 4).

With `--profile` and `--signal NAME[,NAME...]` the positional argument is the
run directory instead, each name is resolved through the profile's `[signals]`,
and each row of the report carries its `signal` name. A name the profile does
not have exits 2, as does either flag without the other. `--record` keeps the
verdict of a bounded check in `run.json` under the signal names, or under each
file's stem when no profile is given ([Recording check results](#recording-check-results)).

## Profile format

See [the SPI example](../examples/icepi-spi.toml) for a complete profile.
`version = 1` is required. `[signals]` maps unique identifier names to distinct
channels 0–15. `[capture]` holds `sample_rate`, `duration_s`, and `threshold_v`.
`[[analyzers]]` supplies the exact Logic 2 analyzer name and a unique label.
`[analyzers.channels]` maps analyzer setting names to signal names;
`[analyzers.settings]` holds literal dropdown values, bit rates and flags.
Use the channels table for channel selection so it is validated against the
probe map. Logic 2 validates analyzer names, dropdown choices and supported
sample-rate/channel combinations when the run executes.

`--rate`, `--seconds` and `--threshold` override capture settings in a
profile. Edit `[signals]` to change a profile's wiring; `--channels` and
`--names` cannot be combined with `--profile`. Without a profile,
`--channels 10,0-2 --names cs_n,sclk,mosi,miso` associates names in the given
order; VCD output sorts the pairs by channel number. Default acquisition
without a profile remains channels 0–3, 100 MS/s, 1 second, 3.3 V preset.
An explicit `--device` is required if multiple real Saleaes are connected or
if using a simulation device. Offline commands and `--dry-run` need no SDK.

Analyzer settings follow Saleae's
[API documentation](https://saleae.github.io/logic2-automation/automation.html)
and analyzer settings sources:
[SPI](https://github.com/saleae/spi-analyzer/blob/master/src/SpiAnalyzerSettings.cpp),
[Async Serial](https://github.com/saleae/serial-analyzer/blob/master/src/SerialAnalyzerSettings.cpp),
[I²C](https://github.com/saleae/i2c-analyzer/blob/master/src/I2cAnalyzerSettings.cpp).
The UART profile is 115200, 8N1; change both TX and RX bit rates together.
For SPI modes 1–3, change the CPOL/CPHA dropdowns to match the firmware.

## Protocol-emulator milestones

These are bench acceptance tasks, not implemented firmware or passing results.
The inspected emulator checkout was commit
`420c370994deff79f18849113b0d2a6985d47715`. Its top level was still a registered
pin-through stub; the program-loader RTL existed separately. The
[target specification](https://github.com/2AMLogic/sg13cmos5l-protocol-emulator/blob/420c370994deff79f18849113b0d2a6985d47715/spec/target-spec.md)
and [ISA decision record](https://github.com/2AMLogic/sg13cmos5l-protocol-emulator/blob/420c370994deff79f18849113b0d2a6985d47715/spec/decision-records/0001-isa.md)
are the source for the intended tests:

| Stage | Exercise | Observe |
|---|---|---|
| 1: pin-through | Slow clock, repeated input pattern, reset and enable | Reset output state, registered input-to-output behavior, stable probe mapping |
| 2: loader | Reset with MODE=`ui_in[7]` high; shift known 16-bit words MSB-first on `ui_in[0]`; lower MODE | Clock/data/mode/reset sequence, word boundaries; correlate readback with the RTL test |
| 3: UART | Repeating `55 00 ff` at 115200 8N1, then 9600–1 Mbaud cases | Expected bytes, framing/parity errors, bit-width and frame drift against the reference test |
| 4: SPI | Known bytes, initially slow, then modes 0–3 and SCLK up to f_clk/4 | CS boundaries, both data directions, CPOL/CPHA, high/low times |
| 5: I²C | Known target address/data at 100 kHz, then 400 kHz | START/repeated START/STOP, ACK/NACK, high/low and setup/hold intervals |

Stage 1 has no stock analyzer either: a pin-through is just a register. `slt
pin-through` checks it offline instead (`examples/icepi-pin-through.toml` maps
`clk = 12`, `ui_in_0 = 11`, `uo_out_0 = 15`, `rst_n = 8`, `ena = 9`).
Selecting `ena` requires its export. For an ungated check, supply four channel
numbers or files, or use a profile without `ena`. The check
confirms that each active clock edge taken in reset produces `--reset-level`
(0 by default; `rst_n` is read as active low unless `--reset-active-high`), and
that the output follows the input by `--latency` register stages (1 by default),
on the `--edge` chosen. Each edge's output is read just before the next active
edge, so a real clock-to-out delay and a same-timestamp synthetic export are
checked alike; the input, reset and enable are read just before each edge, as a
register would capture them. An edge taken while `ena` is deasserted
(`--enable-active-low` inverts it) is not a pipeline step, and tracking is only
checked across consecutive steps, so a DUT that holds while disabled and one
that keeps shifting both pass. A reset pulse between clock edges clears the
tracking history. Comparisons resume after `--latency` consecutive enabled
edges out of reset. The check exits 1 on any reset or tracking mismatch,
reporting the first with its edge and time, and on a capture with no checked
edge at all — an idle or unclocked capture, or one that never leaves reset or
disable long enough to check — rather than passing vacuously. Like the other
offline verbs it is synthetic-tested only; no pin-through capture from hardware
has been verified.

The loader is custom synchronous serial, so its example has no stock SPI
analyzer. `slt syncserial` decodes it offline instead: it gates on MODE
(`examples/icepi-loader.toml` maps `clk = 12`, `serial_data = 11`,
`mode = 10`), reports each asserted interval's 16-bit words, and exits 1 on an
`--expect` mismatch, leftover bits or an interval cut by a chunk end, so a
stage-2 run can fail. Like `slt uart` and `slt spi` it is synthetic-tested
only; no loader capture from hardware has been verified. Core
readback/internal state still needs an exposed debug path or a test wrapper;
raw pin captures alone do not establish that program memory was written
correctly.

SPI has a stock Logic 2 analyzer, but reading its table needs the application
and gives no exit status. `slt spi` decodes the same exports offline instead
(`examples/icepi-spi.toml` maps `sclk = 0`, `mosi = 1`, `miso = 2`,
`cs_n = 3`): it reports each transaction's MOSI and MISO words and exits 1 on
an `--expect` or `--expect-miso` mismatch, leftover bits or a transaction cut
by a chunk end, so a stage-4 run with wrong bytes can fail. It also measures,
inside each transaction, the intervals the stage's high/low times and the
CS boundaries need, in seconds:

| Interval | `--json` key | Limit | Shortest |
|---|---|---|---|
| SCLK high, SCLK low | `sclk_high`, `sclk_low` | `--min-sclk-high`, `--min-sclk-low` | clock pulse whose two edges fall inside the transaction |
| CS lead, CS lag | `cs_lead`, `cs_lag` | `--min-cs-lead`, `--min-cs-lag` | CS assertion to the first SCLK edge; last SCLK edge to CS deassertion |
| MOSI setup, MISO setup | `mosi_setup`, `miso_setup` | `--min-mosi-setup`, `--min-miso-setup` | last data change at or before a sampling edge, to that edge |
| MOSI hold, MISO hold | `mosi_hold`, `miso_hold` | `--min-mosi-hold`, `--min-miso-hold` | a sampling edge to the next data change |

`--json` reports each as `timing` on the transaction, with the minimum over
the transaction and the time of the SCLK edge it is measured from or to
(`min_s`, `at_s`). A limit applies to every decoded transaction: one whose
minimum is below it adds a `violations` entry with the transaction index,
the time, the limit and the observed value, and the command exits 1 while
the words are still checked against `--expect`. The rules are those of
`slt timing`: a limit that is negative or not finite exits 2 before any file
is read, and an interval that was never observed fails its limit rather than
passing it. Here that is judged per transaction, so a transaction with no
complete clock pulse fails `--min-sclk-high` even when other transactions
have pulses, and with no decoded transaction every limit given fails. A MISO
limit without a MISO capture exits 2. SCLK edges and data changes count only
when they fall strictly inside the transaction, the window the decoder
samples in, so the idle time around a transaction changes no interval; a
data change at the same time as a sampling edge is read as the new value, as
the decoder reads it, and has zero setup. A setup or hold with no data
change inside the transaction on that side of the edge is reported as a
lower bound (`lower_bound`, `at least` in the text) reaching to the CS edge,
so a constant word gives the lead as its setup and the lag as its hold; a
lower bound below the limit still fails, since the transaction does not show
the limit met. A transaction that begins at the start of the capture with CS
already asserted has no CS edge to measure a lead from, and reports none.
Edges are recorded to one sample period of the capture, so that is the
resolution of every interval. With no limit given, the text output and exit
status of `slt spi` do not change, and `--record` stores each limit in
`settings` as given or `null`. Like the other offline verbs this is
synthetic-tested only; no SPI capture from hardware has been verified.

I2C does have a stock Logic 2 analyzer, but reading its table needs the
application and gives no exit status. `slt i2c` decodes the same exports
offline instead (`examples/icepi-i2c.toml` maps `scl = 4`, `sda = 5`): it
reports each transaction's START/repeated START/STOP framing, 7-bit address,
direction, bytes and ACK/NACK, and exits 1 on an `--expect` mismatch, an
unexpected NACK (an address NACK or a data NACK on a write — the controller
normally NACKs a read's final byte to end the transfer) or a transaction cut
by a chunk end, so a stage-5 run can fail. It also measures the stage's
high/low and setup/hold intervals in each transaction, in seconds:

| Interval | `--json` key | Limit | Shortest | `at_s` |
|---|---|---|---|---|
| SCL low, SCL high | `scl_low`, `scl_high` | `--min-scl-low`, `--min-scl-high` | complete pulse between a START and its STOP | the SCL edge that opens the pulse |
| Data setup | `data_setup` | `--min-data-setup` | SDA change to the next SCL rise | that rise |
| Data hold | `data_hold` | `--min-data-hold` | SCL fall to the next SDA change | that fall |
| START hold | `start_hold` | `--min-start-hold` | SDA fall of a START or repeated START to the next SCL fall | the START |
| Repeated START setup | `restart_setup` | `--min-restart-setup` | SCL rise to the SDA fall | the repeated START |
| STOP setup | `stop_setup` | `--min-stop-setup` | SCL rise to the SDA rise | the STOP |
| Bus free time | `bus_free` | `--min-bus-free` | STOP to the next START | that START |

`--json` reports each as `timing` on the transaction (`min_s`, `at_s`, and
`lower_bound`, which is always `false` here). A transaction whose minimum is
below a limit adds a `violations` entry with the transaction index, the time,
the limit and the observed value, and the command exits 1 while the bytes are
still checked against `--expect`. A limit that is negative or not finite exits
2 before any file is read. Edges are recorded to one sample period of the
capture, so that is the resolution of every interval.

Some transactions cannot hold some intervals, and that is not a violation:
the first one of a capture chunk has no bus free time (unless a STOP precedes
it) and one opened by a repeated START has none either; a plain START has no
repeated START setup; a transaction ended by a repeated START has no STOP
setup; and one in which SDA never changes while SCL is low has no data setup
or hold. A limit whose interval **no** transaction shows fails with
`"transaction": null`, as an unobserved bound does on `slt timing`, so
`--min-bus-free` on a single transaction fails as not observed, as does every
limit when nothing is decoded. Give only the limits the captured traffic can
show.

The intervals are cut as follows:

- A data change is any SDA edge while SCL is low, including the one that
  releases or pulls SDA to prepare a STOP or repeated START. The SDA edge of a
  START or STOP is never a data setup or hold.
- START hold is measured after a repeated START too.
- The SCL high pulse that a repeated START falls in belongs to the transaction
  it opens, so each pulse is counted once. The high before a START from idle
  and the high in which the STOP comes are not complete pulses.
- The bus free time belongs to the transaction after the gap. Any STOP starts
  it, including one whose START was before the capture. It is never measured
  across a chunk gap.
- An SDA edge on the same timestamp as an SCL edge reads the new SCL level: on
  an SCL fall it is a data change with zero hold; on an SCL rise it is a START
  or STOP with zero setup, which in the middle of a byte also leaves the
  transaction truncated.
- A target that stretches the clock makes SCL low longer. That cannot break a
  minimum, and no limit here bounds the longest stretch.

With no limit given, the text output and exit status of `slt i2c` do not
change, and `--record` stores each limit in `settings` as given or `null`.
There are no built-in limit sets for the bus speed grades, and rise and fall
times cannot be measured from a digital export. Like `slt uart` and `slt spi`
it is synthetic-tested only; no I²C capture from hardware has been verified.

Automation supports timed and edge-triggered captures with a bounded trigger
wait. Aggregate pulse-width and period bounds now ship on `slt timing` (above)
and per-transaction timing limits on `slt spi` (stage 4) and `slt i2c`
(stage 5, above); remote stimulus orchestration remains follow-on work. VCD
tick zero is the earliest exported sample, so compare bench and simulation from
a shared reset or marker edge with
[`slt align`](#compare-a-capture-with-a-simulation) rather than assuming both
clocks started together.

## Validation before hardware arrival

On 2026-09-21, Logic 2.4.46 with `logic2-automation` 1.0.11 and the connected
Logic Pro 16 completed a timed SPI-profile run, binary/CSV/VCD/`.sal` exports,
then `.sal` reloads with the UART and I²C analyzer profiles. These were flat
probe inputs: analyzer configuration and export compatibility were checked,
but no protocol payload, FPGA timing or physical pin assignment was verified.
Synthetic-file tests cover pulse measurements, chunk gaps, profile validation,
channel/name pairing, run manifests and cleanup on export errors.

On 2026-09-22, the fixed harness and trigger workflow passed 117 tests,
including a local synthetic gRPC server exercising actual WaitCapture
completion/deadlines. Ruff lint/format and mypy passed. Logic 2's live API
timed out during device discovery, so hardware trigger completion and cleanup
after a missing physical edge still need a bench check when the API responds.
