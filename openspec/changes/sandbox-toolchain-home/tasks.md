# Tasks

## 1. Resolve toolchain roots and the floor

- [x] 1.1 Add `terminal.sandbox.toolchain_roots` (defaults per D2) and `terminal.sandbox.extra_toolchain_roots` to the config defaults and schema docs
- [x] 1.2 Resolve the toolchain set for a scope from the owning profile: expand, canonicalize, keep existing entries only
- [x] 1.3 Implement the never-grant floor (D5): refuse entries equal to, inside or containing a floor path; log each refusal once per profile
- [x] 1.4 Unit tests: defaults resolve; missing entries are skipped; `~`, `~/Library` and `~/.ssh/x` are refused; another profile's config is not read

## 2. Per-project tool cache

- [x] 2.1 Compute the cache folder per D3 (profile and project id; session scratch for projectless sessions) and create it 0700 on first confined command
- [x] 2.2 Pass the D4 cache variables into confined shell environments only, overriding inherited values

## 3. Backends

- [x] 3.1 Seatbelt: build read-only allows from the resolved set, read-write allow for the cache folder, and floor denies emitted last
- [x] 3.2 bubblewrap: `--ro-bind` toolchain roots, `--bind` the cache folder, `--setenv` the cache variables

## 4. Verification

- [x] 4.1 Real-execution Seatbelt tests (macOS): SDK-like folder readable but not writable; Gradle-style write lands in the project cache; project B cannot read project A's cache; a floor folder inside an allowed entry stays denied; a refused config entry grants nothing
- [ ] 4.2 bubblewrap test on Linux (`@pytest.mark.platforms("linux")`) covering the same toolchain and cache cases
- [x] 4.3 Run `scripts/run_tests.sh` for the scope, terminal and config test files and record results on the bead
- [x] 4.4 Manual check on the Mac: a hermes-material project chat runs `./gradlew :app:testDebugUnitTest` in `compose/` to completion; `hermes doctor` lists the toolchain set, refusals and cache sizes

## 5. Docs and doctor

- [x] 5.1 `hermes doctor`: show resolved toolchain roots, refused entries and per-project cache sizes
- [x] 5.2 User guide: toolchain list, cache location, the floor, and why signing stays outside the sandbox

## Workflow follow-up

- Deploy with `~/Code/handoffs/epic-runner-live-deploy.sh <sha>` after Ryder's OK.
- Archive the change after deploy.
