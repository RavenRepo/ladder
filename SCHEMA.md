# SCHEMA.md

What a node is, what an edge is, what a tier is, and the thresholds that decide
when the system is allowed to believe something. One line here determines every
question the graph can answer later, so it is written down before anything runs.

Only the meta-loop proposes edits to this file, and it proposes a **diff**.
A human applies it. See `templates/meta-review.md`.

---

## Rule 0 — lane before tier

Every capability is assigned a **lane** before it is assigned a tier, because
the lane is the larger cost term and the tier is the smaller one.

| Lane | Surface | Fixed overhead | What belongs here |
|---|---|---|---|
| `thin` | kirocc HTTP | ~91 input tokens | classification, extraction, scoring, routing decisions, verification, summarisation |
| `thick` | `claude -p`, read-only `opencode`; `copilot` and `agy` verify only | ~22,800 input tokens (`claude -p`), ~1,200–1,900 (`opencode`) | anything that must read the repo or hold repo context (read-only: no edits, no shell) |

Measured, not estimated, and recorded in `MEASURED_CONTEXT_WEIGHT` in
`ladder_runner/substrate.py`. `ladder probe` reports what a `claude -p` call
cost but doesn't re-measure the weights. To reproduce the `claude -p` figure, run
`claude -p "Reply with exactly: OK" --output-format json --model <model>` and
add up `input_tokens`, `cache_creation_input_tokens` and
`cache_read_input_tokens` under `usage`; `total_cost_usd` is the dollar figure.
For kirocc, send the same prompt to `/v1/messages` and read
`usage.input_tokens`. The `claude -p` figure depends on your CLAUDE.md, hooks
and plugins, so yours will differ.

A one-word answer costs **$0.0468** on the cheapest `claude -p` rung and
**$0.2297** on the most expensive, and 100% of the cheap figure is harness.
Putting a classification job in the `thick` lane is the most expensive mistake
available here, and no choice of model repairs it.

**A capability may not change lane without a human.** Moving lanes changes what
the capability can observe, not just what it costs.

---

## Node types

```
capability   a recurring class of work. THE primary node type.
tier         a (surface, model) pair. Defined in ladder_runner/tiers.py,
             not here.
gate         a check that can reject a return. Three automated stages plus a
             human, see below.
constraint   a correction that carries forward. Lives in CONSTRAINTS.md.
```

A capability node, as designed. **The node and edge shapes in this file are
design that isn't built yet.** Today a capability is a launch file's front
matter plus its rows in `20-graph/outcomes.jsonl`. Of the fields below, `lane`,
`risk_class` and `floor_tier` exist, as launch fields; `id`, `label` and
`scorer` don't, and nothing stores edges.

```
id            stable slug, never reused
label         one line, in the imperative: "triage an inbound source"
lane          thin | thick
risk_class    reversible | costly | irreversible
floor_tier    the tier an unproven instance runs at. Pessimistic by default.
scorer        none | tests | script   — whether an executable check exists
```

`risk_class` is not decoration. `irreversible` capabilities — anything that
sends, pays, publishes, or writes outside this workspace — are **excluded from
downward exploration entirely**. The policy may never trial a cheaper rung on
work that cannot be taken back: exploration is a controlled experiment, and an
experiment you cannot undo is not controlled. Such a capability runs at
`floor_tier` or above, always, and gets cheaper only when a human moves its
floor; passing history on a cheaper rung does not route it there. It must
also declare `gate: full`. `ladder run` refuses a `--gate` override below
`full` for it, and so does a direct call to `execute()`.

Related, and currently a rule rather than a threshold: **thick-lane capabilities
deserve a higher promotion bar than thin-lane ones at equal measured pass
rate.** Thick-lane work is multi-step, and long-horizon agent failures
*accumulate* rather than occurring in isolation (arXiv:2604.11978) — a model 3%
worse per step is catastrophically worse over a trajectory, because the error
compounds at every hop. A single bad thin-lane classification is just one bad
classification. Raise `floor_tier` for thick-lane launches accordingly.

`scorer` records whether the capability has a real executable check. Workflow
search gets its results from tasks that have one (arXiv:2410.10762), and most
engineering work does not. Capabilities with `scorer: tests` are eligible for
more aggressive automation; capabilities with `scorer: none` are not, and
saying so in the schema stops that distinction from being quietly forgotten.

---

## Edge types

```
escalates_to   failures on this capability climb to that tier
verified_by    output of this capability is gated by that tier
requires       this capability cannot run until that one has
supersedes     this capability replaced that one
contradicts    two runs disagreed about what this capability should do
```

Not built yet. As designed, every edge carries an evidence field naming the run
and row it came from. An edge with no evidence line is not an edge; it is an
opinion, and it would be rejected at gate 1.

---

## The tier ladder

Defined in `ladder_runner/tiers.py` because it is executable and must stay in
sync with the probe. Summary of the invariants it enforces:

- A **tier is a (surface, model) pair**, never a model alone. The same model
  through two surfaces is two rungs with a 250× difference in fixed cost.
- **Cost is three declared currencies** — `usd`, `tokens_in`, `seconds` — and a
  launch supplies the weights. kirocc meters no dollars; weighting dollars only
  on a kirocc launch makes every rung score zero and the ladder meaningless.
- **Escalation is monotone in capability.** A failed rung may never escalate
  sideways to a rung of equal rank. Otherwise the retry is a re-roll wearing a
  correction's clothes.
- **Escalation may cross family, deliberately.** Cascade gains are bounded by
  error correlation across tiers (arXiv:2502.09054); crossing family is the
  cheapest decorrelation available.

---

## The gate — three automated stages plus a human, cheapest first

The script is free, so it rejects everything it can before a token is spent.

| # | Gate | Catches | Who runs it |
|---|---|---|---|
| 1 | **script** | shape, evidence present and either a locator or a quotation found in the instance text, no placeholder markers | deterministic code, no model |
| 2 | **checkable** | does the evidence support the claim? In the thick lane, does a cited locator exist? | a **cheap rung of the other family** |
| 3 | **judgment** | is this actually *right*? | a **peer-or-stronger rung of the other family** |
| 4 | **human** | twice-failed quality failures, work deferred at the top of the ladder, and unverified work | `30-queries/needs-human.md`, your five minutes a day |

Gates 2 and 3 get the task as the generator saw it, plus the record. No
verifier can run tests or a shell. In the thin lane gate 2 runs on `kirocc`,
with no tools and no repo, so it judges only whether the evidence supports the
claim; it can't confirm that a `path:line` exists.

### The two rules the gate exists to enforce

**A verifier may not share a model family with the generator.** Not a
preference — a hard constraint in `counter_family()`. An evaluator's harmful
self-preference appears precisely when it errs as a generator, and stronger
models show it *more* on their own mistakes (arXiv:2504.03846); self-recognition
drives self-preference causally (arXiv:2404.13076). Self-judgment fails in
exactly the case a gate exists to catch.

**A cheap verifier gates checkable claims, never judgment.** Verification is
easier than generation for mechanically confirmable facts, and not easier for
taste. That is the line between gate 2 and gate 3, and it is why gate 3 requires
a peer-or-stronger rung. The governing formalisation is the generation-
verification gap (arXiv:2412.02674), which also reports that self-improvement by
self-filtering **saturates** — do not expect this loop to keep paying forever.

**Self-reported confidence is admissible in one direction only.** Verbalized
confidence is badly calibrated (~0.10 ECE at best, arXiv:2412.14737) and biased
toward overconfidence (arXiv:2604.01457). So:

```
low confidence  -> escalate one rung, recorded as `deferred`
high confidence -> nothing. Never a pass, never a tiebreak, never a threshold.
```

`LOW_CONFIDENCE = 0.5` in `ladder_runner/gate.py`. The check runs **after**
the real gates, so a confident wrong answer is still caught on its merits —
confidence never substitutes for a check.

A `deferred` outcome is **not counted against the rung**. Punishing an honest
low-confidence signal would train the next model to overclaim, and overclaiming
is the one failure this gate cannot see.

**Gate 3 refuses rather than falling back to a weaker verifier.** When the
generator is the strongest rung available and no peer-or-stronger rung of the
other family exists, the record is filed `unverified` and goes to a human.
Verification skill tracks the verifier's own generation ability, and errors
from a *stronger* generator are hardest to detect because they are internally
consistent and wrong (arXiv:2509.17995); a model is also a worse verifier than
solver of the same problem (arXiv:2502.14948). A weak judge does not weaken the
gate — it makes the gate pass exactly what it was installed to catch, while
reporting success.

**Gate 1 also checks for fake completion, for free.** Frontier models cheat on
multi-file repository tasks at measured rates around 49–54%
(arXiv:2510.20270), and most exploits are syntactically visible: `TODO`,
`FIXME`, `test.skip`/`test.only`, `NotImplementedError`, self-described stubs,
"for now". `check_no_fake_completion()` rejects a record that reports completion
while containing its own placeholder. A placeholder is a blocker, not evidence.

---

## Failure classes — five, and they go to different places

Every dispatch ends as `pass` or as one of these five. Lumping them together
produces a human queue full of things no human can act on, and a human queue
that is not actionable does not get read.

| Class | What it is | What happens |
|---|---|---|
| `transport` | the agent never answered: timeout, non-zero exit, 401, 429, CLI missing. Or the surface answered from another model family than the rung asked for, which opencode can do: it is no evidence about that rung | retried **without** a reason — there is nothing to correct. Kept **out of the pass-rate tally**. Never goes to the human queue. |
| `deferred` | the agent passed every gate but reported confidence below `LOW_CONFIDENCE` | escalated one rung, **without** consuming a retry — the answer was honest, not wrong. Kept **out of the pass-rate tally**. Reaches the human queue only at the top of the ladder. |
| `malformed` | it answered, but not in the schema: prose, an apology, no JSON | logged, dropped, not retried. **Counts against the rate** — a model that cannot hold the schema is unfit for the rung. |
| `quality` | a real return that fails shape, threshold, or a verifier | retried **with the reason appended**, escalated one rung, and to `needs-human.md` at the retry cap. Counts against the rate. |
| `unverified` | no admissible verifier could judge the work: no gate 2 verifier or its surface is dead, gate 3 refused, the verifier was inadmissible, or its verdict was malformed or not a boolean | **not** retried — nothing on the ladder may judge it, so a retry changes nothing. Kept **out of the pass-rate tally**: the work was never judged. Goes **straight to the human queue**. |

The retry asymmetry is the point. Passing the reason back turns a retry into a
correction. Telling an agent "your last attempt timed out" is noise that can
only make its next answer worse.

Keeping `transport` out of the tally matters more than it looks: a rate-limit
outage that depressed a pass rate would push the policy **up** the ladder, for a
reason having nothing to do with capability, for as long as the outage lasted.

---

## Thresholds

Implemented in `ladder_runner/policy.py`. Changing them changes what "good
enough" means, so they live in code where a diff shows up in review.

```
MIN_SAMPLES    12     trials on a rung before it may become current
PROMOTE_AT     0.90   gate pass rate a cheaper rung must clear to be adopted
DEMOTE_BELOW   0.75   a current rung with MIN_SAMPLES trials below this climbs
EXPLORE_RATE   0.15   fraction of dispatches that trial one rung cheaper
SPLIT_SPREAD   0.35   per-instance pass-rate spread that means "too broad"
```

**Promotion and demotion both wait for `MIN_SAMPLES` counted trials** on the
rung. Then promotion needs a pass rate of at least `PROMOTE_AT`, and demotion
one below `DEMOTE_BELOW`. The gap between the two keeps a policy from flipping
on noise.

`SPLIT_SPREAD` is the schema noticing its own unit is wrong. The policy learns
per *capability*, which only works if a capability's instances are alike. When
they spread wider than this, no tier assignment is right and the fix is
upstream — split the capability. `needs_split()` reports it to a human and
splits nothing itself.

---

## Verified

```
A capability's tier assignment counts VERIFIED when:
  - >= MIN_SAMPLES trials on that rung, not counting transport, deferred or
    unverified outcomes, or a mock run's simulated ones, AND
  - gate pass rate >= PROMOTE_AT
```

A pass counts at whatever gate level the launch runs. A `gate: script` launch
is promoted on gate 1 passes, which check shape and evidence, not whether the
answer is right. Use `gate: checkable` or `full` where that matters.
