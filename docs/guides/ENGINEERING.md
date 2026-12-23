# Engineering Intelligence

Jarvis's model is a 4B language model. It is good at choosing an approach and
explaining it, and unreliable at arithmetic and unit conversion. A 4B model
writes "T = 9550 × 15 / 1450 = 9.88 N·m" with the same confidence as the right
98.8. So the arithmetic, units, formula validity and checking are done by a
deterministic engine in `jarvis/engineering/`. The model decides what to
compute and explains the result. There are no new dependencies, and everything
runs in-process in milliseconds.

## How a question is handled

1. **Recognised** (`route.py`): a question with engineering vocabulary, numbers
   with units and an ask ("find", "calculate", "?") gets a note appended. The
   note gives the workflow and the tools to use. Code requests, pictures and 3D
   models are left to their own routes.
2. **Worked by the model** with three read-only tools:
   - `engineering_formulas`: search the library; each card shows variables,
     quantity ids, units, assumptions, validity conditions and limitations.
   - `engineering_solve`: knowns (`{"power": "15 kW", ...}`) and quantities to
     find; returns a full solution or a precise reason it cannot give one.
   - `engineering_calculate`: one expression with units, or a chain
     `a = b = 3.2 MPa` to check.
3. **Checked** (`verify.py`): every numeric `expression = value` in the final
   answer is recomputed. A link that disagrees beyond rounding, or whose units
   do not match, goes back to the model once as a blocker to correct.

The workflow the note asks for:

1. domain
2. knowns with units
3. unknowns
4. assumptions
5. equations
6. units
7. solution
8. verification
9. interpretation
10. limitations

It also asks the model to label every value given, assumed, calculated or
estimated, and to ask when something essential is missing.

## The parts

| File | What it does |
|---|---|
| `units.py` | Quantities as an SI value plus a 7-component dimension vector (exact fractions). About 120 units with SI prefixes, imperial units, °C/°F handled as absolute temperatures or as differences, never mixed. rpm is a frequency (rev/s); turning it into rad/s takes an explicit 2π, written into the working. |
| `expr.py` | Dependency-free expression parser. Numbers carry units (`0.5 kg/m^3`), implicit multiplication, functions with dimension checks (`sin(3 m)` is refused). Symbolic isolation when the unknown appears once; otherwise a bracketed numerical root search that refuses poles and reports multiple roots instead of choosing one. |
| `library.py` | `Formula`: equation, variables (symbol, quantity id, unit, bounds), assumptions, validity conditions, limitations, accuracy class (exact / theory / empirical), worked example, verification source. **Admission**: on load, each formula's units must balance, its example must reproduce the stated value to 0.5%, and each quantity id must mean one dimension everywhere. Anything else goes to `rejected()` and is never used. |
| `domains/*.py` | 132 formulas: mechanics 13, strength of materials 27, thermodynamics 9, fluids 14, heat transfer 11, machine design 16, theory of machines 10, manufacturing 9, electrical/mechanical 11, aerospace 12. |
| `solver.py` | Chains formulas from the knowns to the targets (see below). |
| `verify.py` | Checks the arithmetic written in an answer. |
| `route.py` | Recognises an engineering question and writes the routing note. |
| `tools/engineering_tools.py` | The three tools. |

### What the solver does

- **Names to quantities.** The match can be exact, a synonym, the word with its
  qualifier removed ("allowable shear stress"), a symbol, or a word match, and
  it is always filtered by the dimension of the value given. "speed: 150 rad/s"
  cannot become a linear speed. A given name may be re-read in context (a
  "diameter" in a pressure-vessel problem is the vessel diameter), but only if
  the problem then closes and the new reading is actually used. The answer says
  so ("taken as ... - confirm it"). A quantity asked for is never re-read, so
  missing information cannot be dodged by answering a different question.
- **Order.** Exact formulas come before theory, and theory before empirical
  ones. Formulas that presuppose a section shape nobody stated come last, and
  their results are labelled "ASSUMES a solid circular section - confirm it".
- **Validity.** Each formula's conditions are checked before it is used and
  again once everything is known. Examples: laminar below Re 2300, Blasius
  4000 < Re ≤ 10⁵, thin wall D/t ≥ 20, Euler above the Johnson transition.
  An inapplicable formula is skipped and an alternative is tried.
- **Configurations.** Alternatives for different configurations form a
  *family*: cantilever vs simply supported, point load vs distributed load,
  conduction vs convection. The beam cases cannot be told apart from the
  numbers, so without a stated `case` the solver asks. For heat transfer the
  inputs usually decide (k and a thickness, or h), and it asks only when both
  fit. One solution never mixes two configurations.
- **Bounds and physics.**
  - Fractions stay within 0–1.
  - Absolute temperatures stay above 0 K.
  - Efficiency stays at or below the Carnot efficiency for the same
    temperatures.
  - A combined bending-and-torsion formula supersedes pure torsion once a
    bending moment is given.
- **Consistency.** Every formula whose quantities are all known but which was
  not used is evaluated as a cross-check. Disagreement beyond 1% means the
  givens contradict each other (10% between two empirical correlations).
- **Missing information.** The smallest sets of extra givens that would close
  the problem are listed, one level deep: "friction factor" is reported as
  "relative roughness".
- **Constants.** g, σ and R_u are assumed and labelled "assumed".
- **Verification.** Each step is back-substituted and its units re-balanced.
- **Significant figures.** Results are given to the precision of the inputs,
  with a floor of 3.

Statuses: `solved`, `needs_information`, `inconsistent`, `invalid` (a
condition or physical bound is violated), `error` (a bad input, such as a unit
of the wrong dimension).

## Benchmark

`bench/engineering_bench.py` holds 110 problems in three sets. The reference
for every problem is plain floating-point arithmetic written in the problem
table, which imports nothing from `jarvis`. For the traps, the reference is the
expected verdict (`needs_information`, `inconsistent`, `invalid`).

| Set | Problems | First run | Now |
|---|---|---|---|
| Development (used while building the engine) | 67 + 3 conversions | 64/69 on first run (92.8%), before engine fixes | 70/70 |
| Held-out 1 (written after the engine was frozen, natural names) | 25 | **16/25 (64%)** | 25/25 |
| Held-out 2 (written after the fixes held-out 1 prompted) | 18 | **14/18 (77.8%)**; one of the four failures was the bench's own reference (revolutions vs millions of revolutions), so 15/18 (83%) for the engine | 18/18 |

The "first run" column is the honest estimate of accuracy on unseen problems.
The "now" column is after fixing the general causes those runs exposed:

- context-free name matching;
- a missing second-law check;
- the LMTD 0/0 limit;
- a solid-section assumption that contradicted a given radius of gyration;
- two configurations mixed in one solution;
- a few library gaps (radius of gyration, y = h/2, linear spring force).

Each "now" score has been tuned on its own set, so it is a regression floor,
not an accuracy claim.

Categories covered:

- straightforward
- multi-step
- unit conversion
- formula selection: laminar/turbulent, solid/hollow, thin/thick wall,
  Euler/Johnson, Carnot with °C, rpm vs rad/s
- inconsistent input
- missing information
- boundary conditions: efficiency above 1 and above Carnot, below absolute
  zero, Dittus–Boelter outside its range, ISA above the troposphere, equal LMTD
  ends

Engine timings: library load 0.2 s once; a solve takes a median of about 21 ms
and at most about 0.35 s when re-readings of names are tried.

```
python bench/engineering_bench.py              # development set
python bench/engineering_bench.py --heldout    # held-out sets
python bench/engineering_bench.py --heldout2
python bench/engineering_bench.py --jarvis 10  # the real agent on 10 problems (local model)
python bench/engineering_bench.py --jarvis 10 --baseline   # tools on, routing note and answer check off
python bench/engineering_bench.py --jarvis 10 --no-engine  # Jarvis without the engineering subsystem
```

The agent tier runs `run_jarvis.py -p` per problem in an isolated project and
`JARVIS_HOME` under `.pytest-tmp/`. It grades only Jarvis's last answer: a value
within 2% of the reference (in any unit), or the right verdict worded in the
answer. A number seen only in a tool call, or in an answer Jarvis later
replaced, does not count.

### Live results (local Qwen 3.5 4B, RTX 3050 4 GB, 2026-12-18)

The same 40 problems, chosen across all ten domains and every category
(`.pytest-tmp/eng-bench-20261218-132250/live_ids.txt`):

| Run | Correct | Median time per problem |
|---|---|---|
| **No engine** - Jarvis as it was before this work (`engineering_tools`, assist and answer check off) | **26/40 (65%)** | 26 s |
| Engine, first run | 37/40 (92.5%) | 62 s |
| Engine, repeat run (routing note and answer check off, tools on) | 35/40 (87.5%) | 50 s |
| Engine after fixing the first run's failures | 36/40 (90%) | 58 s |
| **Engine, final code** | **39/40 (97.5%)** | 44 s |

How to read this:

- Without the engine the model handles straightforward problems but fails the
  ones that need care: thin vs thick wall, laminar vs turbulent, a hollow
  shaft, imperial units, contradictory or missing givens.
- The two runs on identical code (37 and 35) show the run-to-run spread on 40
  problems: a few problems either way. Differences smaller than that are not
  evidence.
- The final run comes after fixes for problems this same set exposed (see
  below), so 39/40 is partly tuned on it. The 26 → 37 gap from the first engine
  run, before any live fix, is the untuned estimate.
- Two of the 39 passes stated the right result next to a wrong remark: the
  short column also called Euler's load 79 kN and Johnson's "higher"; the
  removal rate gave a wrong cm³/min conversion beside the correct mm³/min.
- The remaining failure: Dittus-Boelter at Re = 3000. The model computed
  Nu = 26.5 with the calculator, which does not know about validity ranges,
  then warned that the correlation needs Re > 10 000. The solver would have
  refused it.

What the live runs exposed and what changed:

- A given value left out of the solver call (a yield strength that decides
  Euler vs Johnson): engineering_solve now lists the question's values that were
  not passed.
- An invented value (a car's drag coefficient): values the question never gave
  are flagged; one that is not a standard constant gets "ASK FIRST".
- A validity condition that could not be checked is now in the result's first
  line ("SOLVED, BUT VALIDITY NOT CONFIRMED").
- A numeric answer worked without the solver gets one self-check prompt to
  run it with every given, implied ones too ("from rest" = 0 m/s).
- Column end conditions ("pinned-pinned") set the effective length factor.
- "moment of inertia" is the second moment of area, never re-read as the polar
  moment; section shapes are no longer chained through an assumed diameter.
- The kinetic energy of a flywheel is read as rotational energy when that
  reading uses every given; ω = 2πn was added.
- The calculator refuses rpm divided by 60 a second time, and torque or power
  from rpm without the 2π.
- Bench bugs found on the way: the first "baseline" wrote its settings to the
  wrong file, so the engine stayed on (it is the "repeat run" above); bold
  markers around a value hid its unit from the grader.

### After the benchmark (2026-12-20)

Found with "15 kW at 300 rpm, allowable shear stress 40 MPa: shaft diameter?" (39.3 mm) and repaired for
calculations in general:

- **Units:** expressions such as `N*m/s`, `kW/(2*pi*300*rpm)` or `MPa^(1/3)` are read; one that cannot be read
  says what to write instead. Dimensions are checked before anything is calculated.
- **The final text is compared with the solver.** A value that contradicts its result, also one with the right
  digits and the wrong prefix (755 kW for 755 W), is sent back once; the complete answer is then written again.
- **Names are read within their subject.** A beam's "span" was taken for a wingspan and its "width" for the width of a
  cut, so the solver asked for values that were given. If a problem does not close, the formulas of one subject are
  tried alone; that is accepted only when every given is used and no name fits just loosely. 586 phrasings of one
  beam: 177 solved, none of them wrong, the others ask back (half of them do not say how the beam is supported).
- **Numbers without units do not confirm a unit.** "2500000*40/1706666.67 = 58.59 Pa" agrees as a number only, and
  the calculator says so. If the solver did not solve the problem, the answer ends with "[partly verified]".
- **A check that failed is not a check.** If problems remain or the verification itself failed, the answer ends
  with "[not verified] Do not rely on this result yet" and the reason.

## Limits

- 132 formulas is a textbook subset. There are no tables (steam, material
  properties, standard sections), no stress concentrations, no thick-wall radial
  stress, no compressible-flow relations beyond the speed of sound, and no
  vibration beyond single degree of freedom. A question outside the library
  gets "no formula in the library gives it", not an improvised one.
- No computer-algebra system: derivations are the model's. The engine checks
  their numbers and units, not their algebra.
- Equations where the unknown appears more than once are solved numerically.
  With several roots it reports the ambiguity rather than choosing.
- The answer checker recomputes numeric links only. "σ = M·y/I = 32 MPa" with
  symbols is not checked, while "16 × 98.8 / (π × 0.025³) = 32.2 MPa" is.
- Recognising a question is a keyword-and-units heuristic: 107 of the 110
  benchmark questions are caught, and none of 17 coding prompts. The tools are
  available on every turn regardless.
- Choosing which formulas apply to a real design is still engineering
  judgement. The engine refuses formulas outside their stated range, but it
  cannot know about a notch or a corrosive environment the question did not
  mention.
