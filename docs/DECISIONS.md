# Decisions, guesses and the check lock (plain-language guide)

## The check lock
The checks are promises the design must keep: clearances, tolerances, windows, limits. `checks.lock`
remembers them, so nobody (Claude included) can quietly loosen one to make a failing design pass.

## How a check gets changed: you say so
When you tell Claude something that changes a check ("0.5 mm registration tolerance is fine"), Claude records it:

```
python mdf.py decide <project> --by Jake --said "0.5 mm registration tolerance is fine" \
    --meaning "Registration may vary up to ±0.5 mm (was ±0.3)" --unlocks stacks.targets
```

and shows you what it printed:

```
Recorded D-014 (2026-12-01). Jake said: "0.5 mm registration tolerance is fine"
What this means: Registration may vary up to ±0.5 mm (was ±0.3)
This unlocks:
  - Tolerance stack targets [stacks.targets]
      stacks.targets: [0].target.tol: 0.3 -> 0.5
Allowed from now on: exactly the content above. Any further change to these sections is blocked again
until there is a new decision.
```

If that is not what you meant, say so; Claude records a corrected decision. The decision covers exactly the
values shown. If Claude later changes the same section again, verify blocks it and says your decision covered
an earlier version.

To see where everything stands: `python mdf.py decisions <project>` lists every check section as
*locked*, *unlocked by D-xxx*, or *CHANGED with no decision*.

What does not count as a decision: "looks good", "sure", silence, or Claude's own reasoning. Claude asks one
confirming question instead.

## Guesses, estimates and confirmed facts
Every number says where it came from:

| Source | Meaning | Check result |
|---|---|---|
| requirement, datasheet, measured, derived | settled | PASS can mean PASS |
| user_confirmed | you confirmed it from experience (cites your decision) | settled, no bench test needed |
| user_estimate | your estimate (cites your decision) | NOT VERIFIED, says "estimate by Jake" |
| assumed | Claude's guess (names the bench test that settles it) | NOT VERIFIED, says which test |

NOT VERIFIED means "no problem found, but it rests on a number nobody has confirmed". It does not block
anything. Verify ends with a list of what would settle the most results, e.g. "PT-03: 34 checks", so the
cheapest useful bench test is obvious. Claude asks you for an estimate or a confirmed fact before guessing
anything in your territory (paper, glue, binders, bindery practice).
