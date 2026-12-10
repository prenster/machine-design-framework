# Release notes

Newest first. Each release says what changed and what an existing project must do after pulling it.
Any Claude working in a project that predates a release: do its **Upgrading** steps before other work, and
show the chief engineer each step's result.

---

## 2026-12-10: controller sizing

SEW MOVI-C is no longer the default for every machine. A small machine may use a smaller, cheaper catalog
controller if Claude can program it from text in git. See `docs/TOOLCHAIN.md`, "Controller size: match the
machine", and the `mdf-controls` skill.

**Upgrading:** nothing to do for existing projects.

---

## 2026-12-01: field-report release (commits 119c45e, 098b6c8)

Fixes from a week of use on a real four-section bookbinding machine.

### What changed

| # | Problem found in use | What the framework does now |
|---|---|---|
| 1 | A lift unit overlapped its own carriage by 8.75 mm and every check passed | Guided pairs are checked for overlap at every step (contact allowed, interpenetration not). Parts fixed to the same frame are checked too. Intended overlaps must be declared with a reason. |
| 2 | Checks printed PASS on a guessed number | A result that rests on a guess or an estimate says **NOT VERIFIED** and names what would settle it. New number sources: `user_estimate` and `user_confirmed` (the chief engineer's estimate or confirmed fact, citing a decision). |
| 3 | Cross-station checks lived in a side script, outside verify and the commit hook | `mdf verify machines/<m>`: every station plus machine-level checks, one verdict. Unchanged stations are reused. The hook now finds stations nested in a machine folder. |
| 4 | Timing against the previous product or the binder stayed as hand arithmetic | `timing.yaml`: events and required gaps across consecutive cycles, stations and a second master (binder) with a latency range. Checked at every speed, format and mode. |
| 5 | No operating modes | `modes:` in `machine.yaml` (speeds, settings); anything mode-specific says `modes: [...]`; verify runs every mode x format. |
| 6 | The same requirement copied into three files, drifting | Machine requirements live once; station requirements say `implements: M-REQ-...` with no text. Copies are flagged. |
| 7 | Decisions buried in prose; the lock kept blocking things the chief engineer had approved | `decisions.yaml` + `mdf decide`: his stated decision, quoted, unlocks exactly that check change. `mdf decisions` shows what is locked or unlocked. See `docs/DECISIONS.md`. |
| 8 | Nothing said what a gate still needed | `mdf gate G<n> <folder>`: plain-language list of what is owed. Never says a gate passed. |
| 9 | 7 min per station; a comment edit made everything stale | About 3x faster, identical results. Comments and notes no longer make anything stale or trip the lock. |
| 10 | Numbers in notes went stale | TEXT-NUMBERS flags a note quoting a value the design has since changed; `{param_name}` in a note shows the current value. |
| 11 | Bench-test list kept by hand | `TESTS.md` is generated at every verify: cost, whether a purchase is needed, what each test settles, which gate needs it. |
| 12 | Small items | `mdf doctor`; gate-reviewer fallback when the agent type is missing; target market selects standards (US: NFPA 79, UL 508A, OSHA, ANSI B11); child processes no longer inherit stdin (suspected Windows hang). |

New operating rules: CLAUDE.md rules 15 (rewritten), 19 and 21-25. Reference machine: `examples/mini-machine`.

### Upgrading an existing project

Do these in order. Each step says what to expect.

1. **Pull the framework** and run `python mdf.py doctor`.
2. **Convert each lock file:** `python mdf.py lock <station> --upgrade` for every station. It keeps who approved
   it and changes nothing that was approved. If it refuses, something approved has changed since: it names
   what. That needs a decision (step 6), not a workaround.
3. **Create the machine folder files** (copy the shape from `examples/mini-machine`):
   - `machine.yaml`: `market` (US), `formats`, every station with `origin_mm` and `phase_deg`, the operating
     `modes` with their speeds, station-to-station `handoffs`, and machine-level `checks`.
   - Move the logic of any standalone cross-station script into `handoffs`, `checks` and `timing.yaml`, then
     delete the script. Nothing that decides the design may live outside `mdf verify`.
   - Put timing that involves the previous or next product, or the binder, in `timing.yaml`. Give the binder
     latency range a `source` (it is a guess until measured or confirmed).
4. **Requirements once:** write machine requirements in `machines/<m>/requirements.yaml` (ids `M-REQ-...`). In
   each station, replace a copied requirement with `implements: M-REQ-...` and delete its text. If two copies
   had drifted apart, ask the chief engineer which wording is right before deleting either.
5. **Modes:** tag requirements, rules and timing relations that apply to one mode only with `modes: [...]`.
6. **Decisions:** turn past decisions recorded as prose (questions file, commit messages) into entries with
   `python mdf.py decide <folder> --by <name> --said "<his words>" --meaning "<plain language>" [--unlocks <section>]`.
   Show him each command's output. Only record what he actually said.
7. **Questions and review findings:** move open questions into `questions.yaml` (each with the gate it blocks)
   and review findings into `reviews.yaml` (open or closed), including any found by an independent review.
8. **Bench tests:** in each `tests.yaml` add `needed_by_gate`, and `needs_purchase` / `purchase` where something
   must be bought. Delete any hand-kept test list; `TESTS.md` replaces it.
9. **Numbers you already know:** for each `source: assumed` number in the chief engineer's territory (paper,
   glue, binder, bindery practice), ask him for an estimate or a confirmed fact and record it (rule 19).
10. **Verify the machine:** `python mdf.py verify machines/<m>`, then `python mdf.py gate G<n> machines/<m>`.

**What to expect after upgrading** (these are the framework working, not regressions):
- New FAILs where fixed parts overlap, requirement text was copied, or stations disagree on speeds.
- Many PASS results become NOT VERIFIED. Verify ends with the tests or answers that would settle the most.
- A first `mdf verify` on the machine runs every station; later runs reuse unchanged stations.

**Not yet confirmed:** whether the Windows hang is fixed when Claude Code runs `python mdf.py verify` on a
laptop. CI on Windows passes, but it does not run commands the way Claude Code does. Report it if it still hangs.
