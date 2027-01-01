# Work Log

Chronological record of merged PRs and closed issues. Maintained by the Guide role.

## Entries

### 2026-12-31

- **PR #146**: Simplify align export loading by keeping signal names with reads
- **Issue #144** (closed): Simplify align export loading by keeping signal names with reads

### 2026-12-29

- **PR #142**: docs: bring ROADMAP.md up to date with slt align and landed work
- **PR #139**: Add slt align: offline simulation-vs-capture comparison with a stdlib VCD reader
- **Issue #141** (closed): Bring docs/ROADMAP.md up to date: simulation alignment has landed and #99 is closed
- **Issue #138** (closed): Add offline simulation-vs-capture VCD alignment and comparison (slt align and stdlib VCD reader)

### 2026-12-28

- **PR #136**: build(deps): Bump ruff from 0.17.6 to 0.17.7 in the minor-patch group
- **PR #137**: build(deps): Bump logic2-automation from 1.0.11 to 2.4.51

### 2026-12-26

- **PR #134**: refactor: remove unused analog capture parameters from capture_timed
- **Issue #133** (closed): Remove the unused analog capture parameters from capture_timed
- **Issue #126** (closed): Remove uncalled options in automation.py: analog capture parameters and the GUI-launch branch

### 2026-12-25

- **PR #131**: refactor: derive recorded slt spi timing limits from INTERVALS
- **Issue #128** (closed): Derive the recorded slt spi timing limits from INTERVALS instead of listing all eight by hand
- **PR #129**: feat: bound I2C timing per transaction with --min-<interval> limits on slt i2c
- **Issue #125** (closed): Add per-transaction I2C timing limits to slt i2c: SCL high/low, setup, hold and bus free time
- **PR #123**: feat: let slt timing take --profile --signal and record its bounds verdict
- **PR #124**: feat: bound SPI timing per transaction with --min-<interval> limits on slt spi
- **PR #122**: feat: fail slt uart on the worst per-frame drift with --max-frame-drift
- **PR #120**: perf: binary-search the clock edges of each SPI transaction
- **Issue #119** (closed): Let slt timing take a profile signal name and record its bounds verdict in run.json
- **Issue #116** (closed): Add per-transaction SPI timing limits to slt spi: clock high/low, CS lead/lag, setup and hold
- **Issue #118** (closed): Let slt uart fail on worst per-frame drift: --baud-tolerance passes when fast and slow frames cancel
- **Issue #117** (closed): SPI decode rescans every clock edge of the chunk for each transaction, so its time grows quadratically

### 2026-12-21

- **PR #114**: test: share mock bench fixture across session and record suites
- **PR #111**: perf: replace pin-through window scans with a running step count
- **Issue #112** (closed): Share the mock capture session fixture across session and record tests
- **Issue #109** (closed): Replace pin-through latency window scans with a running count
- **PR #110**: fix: exit 2 on non-finite --baud or unreadable export in slt uart
- **PR #108**: feat: record stage check verdicts in run.json with --record
- **PR #105**: fix: validate channel selections across offline decoders
- **PR #98**: docs: refresh the roadmap to 2026-12-21
- **PR #106**: docs: name the five offline stage checks in the status summaries
- **PR #104**: fix: take UART worst drift from the worst frame, not the pooled fit
- **Issue #107** (closed): slt uart exits 0 for --baud nan and exits 1 for an export it cannot open
- **Issue #100** (closed): Record offline bench assertion outcomes in run.json
- **Issue #102** (closed): Remove `_pin_through_paths`: fold it into `_resolve_channel_paths` so `--channels` has one parser
- **Issue #101** (closed): Update bench status summaries to identify the five available offline checks
- **Issue #99** (closed): Compute worst UART sampling drift across individual frames

### 2026-12-17

- **PR #95**: Bump Repo Skills 0.26.1 -> 0.29.20

### 2026-12-15

- **PR #93**: feat: add slt pin-through, an offline stage-1 register check
- **Issue #91** (closed): Add an offline pin-through check and slt pin-through verb for bring-up stage 1
- **PR #88**: feat: add --profile to slt uart, spi, syncserial and i2c
- **Issue #87** (closed): Add --profile offline decode support to slt uart, slt spi, slt syncserial, and slt i2c

### 2026-12-10

- **PR #85**: docs: drop stale committed hygiene snapshot .repo/audit.md
- **Issue #34** (closed): Remove .repo/audit.md: a 47-line hygiene snapshot nothing reads, with every number stale

### 2026-12-07

- **PR #83**: build(deps): Bump ruff from 0.17.5 to 0.17.6 in the minor-patch group

### 2026-12-01

- **Issue #81** (closed): Loom install drift: judge.md references two sibling role files that are not installed

### 2026-11-30

- **PR #78**: build(deps): Bump ruff from 0.17.4 to 0.17.5 in the minor-patch group

### 2026-11-23

- **Issue #71** (closed): Create the `dependencies` label on the forge so Dependabot can apply it
- **PR #70**: build(deps): Bump ruff from 0.17.3 to 0.17.4 in the minor-patch group

### 2026-11-18

- **PR #65**: ci: qualify CI workflow for GitHub merge queues
- **Issue #64** (closed): ci: qualify PR checks for GitHub merge queues

### 2026-11-17

- **PR #61**: docs: correct CI claim in agent notes (install step uses uv sync --locked)
- **Issue #60** (closed): CLAUDE.md/AGENTS.md say "CI runs exactly that" over a bare uv sync, but ci.yml now uses --locked

### 2026-11-16

- **PR #59**: fix: require a consistent uv.lock in check:ci via uv sync --locked
- **PR #57**: ci: pin uv sync to the committed lockfile with --locked
- **Issue #58** (closed): check:ci no longer mirrors ci.yml after --locked was added to the CI install step
- **Issue #55** (closed): CI: pin the lockfile with 'uv sync --frozen' so dependency-bump PRs are verified against the committed lock
- **PR #54**: Bump the minor-patch group with 3 updates
- **PR #52**: refactor: drop i2c's _level copy of DigitalChunk.level_at
- **PR #50**: docs: replace line-range sync check with marker-anchored diff
- **Issue #51** (closed): Remove i2c.py's _level helper: the third copy of DigitalChunk.level_at that #32 hoisted out of uart.py and spi.py
- **Issue #48** (closed): Make the AGENTS.md/CLAUDE.md sync proof range-free so appended drift cannot escape it

### 2026-11-15

- **PR #46**: refactor: share decoder command scaffolding in cli.py
- **Issue #45** (closed): Deduplicate the four decoder commands' scaffolding in cli.py (channel paths, --expect parsing/printing, JSON emit)
- **PR #47**: feat(uart): report measured baud and drift, with --baud-tolerance
- **PR #44**: feat: add slt i2c, an offline decoder for I2C transactions
- **PR #43**: docs: make AGENTS.md and CLAUDE.md note regions byte-identical
- **PR #41**: fix: defer unset capture-board wrapper flags to the profile
- **PR #40**: refactor: give the shared --expect matcher a typed home in expect.py
- **PR #36**: refactor: replace the duplicated _level helper with DigitalChunk.level_at
- **PR #26**: docs: roadmap as of 2026-11-13
- **Issue #39** (closed): Remove the duplicated capture defaults in scripts/capture-board.py: a third copy that silently overrides the profile's [trigger] table
- **Issue #37** (closed): Stop maintaining two wordings of the project notes: AGENTS.md and CLAUDE.md already drifted once
- **Issue #33** (closed): Give the shared --expect matcher a home: move match_expected out of uart.py and type its result
- **Issue #32** (closed): Remove the duplicated `_level` helper: hoist it onto `DigitalChunk` before a third copy lands
- **Issue #30** (closed): Report measured bit time and sampling drift in `slt uart`, with an optional tolerance
- **Issue #27** (closed): Add an offline I2C decoder and `slt i2c --expect` over digital exports (bring-up stage 5)
- **PR #35**: feat: bound pulse widths and periods in slt timing so it can fail a run
- **Issue #29** (closed): Let `slt timing` fail a run: min/max bounds on pulse widths and periods

### 2026-11-14

- **PR #38**: feat: add slt syncserial, an offline decoder for the loader's clocked serial
- **Issue #28** (closed): Add an offline clocked-serial decoder and `slt` verb for the program loader (bring-up stage 2)

### 2026-11-13

- **PR #24**: docs: correct AGENTS.md MCP bullet to .mcp.json.bench
- **Issue #23** (closed): AGENTS.md:22 names a .mcp.json that does not exist (file is .mcp.json.bench)
- **PR #22**: docs: drop committed MCP schema snapshot, regenerate with slt mcp-tools
- **Issue #19** (closed): Remove docs/mcp-tools.json: 9.7k-line regenerable snapshot nothing reads

### 2026-11-12

- **PR #17**: Bump Repo Skills 0.25.10 -> 0.26.1

### 2026-11-09

- **PR #15**: Bump ruff from 0.17.1 to 0.17.2 in the minor-patch group

### 2026-11-07

- **PR #13**: feat: add offline SPI decoder and slt spi verb
- **Issue #12** (closed): Add an offline SPI decoder and `slt spi --expect` over digital exports (bring-up stage 4)
- **PR #10**: Bump Repo Skills 0.12.2 -> 0.25.10

### 2026-11-06

- **PR #8**: feat: add offline UART decoder and slt uart verb
- **Issue #7** (closed): Add an offline 8N1 UART decoder and `slt uart --expect` byte assertion over digital exports

### 2026-11-05

- **PR #5**: Bump the minor-patch group with 2 updates
- **PR #4**: Bump the github-actions group with 2 updates
- **PR #3**: ci: add Dependabot config for uv and GitHub Actions
- **Issue #2** (closed): Add .github/dependabot.yml for uv and GitHub Actions per the rjwalters org policy

### 2026-11-04

- **PR #1**: Install Loom ahead of fleet admission
