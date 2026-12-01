---
name: mdf-safety
description: Machine safety - standards set by the target market (US - NFPA 79, UL 508A, OSHA, ANSI B11; EU - Machinery Regulation, ISO 12100, ISO 13849, EN 60204-1), risk assessment, guarding, performance levels, stop categories. Use at concept (G1) and detailed design (G3) and whenever motion, energy or access changes.
---
# Safety  [TIER-A - and always human sign-off]

Claude drafts. A qualified person signs off. Never state that a machine "is safe" or "compliant".

## Target market decides the standards (ask if it is not written down)
The machine's target market is a machine-level fact (`market:` in machine.yaml, or in the intake until that
file exists). If it is missing, ask the chief engineer before drafting anything; do not default.

| Market | Machine / risk | Electrical | Panel and listing | Other |
|---|---|---|---|---|
| US | ANSI B11.0 (risk assessment), B11.19 (safeguarding); ISO 12100 / 13849 accepted as method | NFPA 79 | UL 508A industrial control panel (listed panel shop or field evaluation); UL-listed components | OSHA 29 CFR 1910.212 (guarding), 1910.147 (lockout/tagout); local AHJ may require field labeling |
| EU | Machinery Regulation (EU) 2023/1230, ISO 12100, ISO 13849-1/-2, ISO 13857 | EN 60204-1 | CE technical file, declaration of conformity | EMC, low-voltage, pressure equipment if applicable |
| Both | Design to both: the stricter of each pair | | | |

State in every safety output which market's standards it was written against. A US machine still uses the
ISO 13849 risk graph as the method for safety-function performance; say that it is a method choice, not a US legal requirement.

## Risk assessment (ISO 12100 / ANSI B11.0), per hazard
Hazard (crushing, shearing, entanglement, pinch, hot surface, compressed air, electrical, ejected parts) -> where -> when in the cycle -> who (operator, setter, maintenance) -> severity / frequency / avoidability -> risk reduction:
1. Inherent design (eliminate the gap, reduce force/speed/energy).
2. Guarding and protective devices (fixed guards, interlocked guards, light curtains) with required Performance Level (ISO 13849-1 risk graph).
3. Information for use (warnings, procedures).

## Always include
Setup/jog modes with reduced speed and hold-to-run, lockout/tagout points (electrical AND pneumatic energy), stored energy (air reservoirs, gravity axes), glue system hazards (hot-melt temperature, pressure), safe distances for guards (ISO 13857).

## Output
`safety/risk_assessment.yaml` and the list of safety functions with PL, feeding `mdf-electrical`. Requirements REQ-SAFE-xxx verified by review.
