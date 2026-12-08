# Getting started

A guided first hour. Every command in steps 0 to 9 except `ladder probe` in
step 1 **costs nothing** — no tokens, no dollars — so you can run all of it
before you understand any of it.

If a term looks odd (*rung*, *lane*, *capability*, *deferred*), it's in
[GLOSSARY.md](GLOSSARY.md). Don't guess; the words mean specific things.

**Prerequisites:** Python 3.11+. That's it: no dependencies outside the
standard library.

---

## The problem this solves, in one paragraph

You have work that repeats. Some of it a small fast model handles perfectly;
some of it needs the expensive one. Nobody knows which is which, so everything
runs on the expensive one forever. This workspace finds out — by occasionally
trying a cheaper model, checking the result with something *outside* the model
that produced it, and keeping score. When the cheap rung has proven itself
enough times, it becomes the default. If it later degrades, the system climbs
back up on its own.

Nothing is ever promoted because a model said it was confident.

---

## Step 0 — Install, and make a workspace

```bash
pipx install ravenrepo-ladder
ladder init ~/ladder-work        # or any folder
cd ~/ladder-work
```

The package is `ravenrepo-ladder`. `pipx install ladder` installs a different
project.

`ladder init` makes the folder if it is missing and copies the starter files
into it: the numbered folders and their READMEs, the `triage-failures` launch,
`SKILL.md`, `CONSTRAINTS.md` and the meta-review template. It never overwrites
a file, so running it again only fills in what is missing, and it lists what
it created and what it skipped.

Every command except `init` and `tiers` works in a workspace, found in this
order:

1. `--root DIR`, given before the command: `ladder --root ~/ladder-work lint`;
2. the folder named by the `LADDER_HOME` environment variable;
3. the current folder.

So after the `cd` above, every command finds the workspace. A folder without
`00-launches/` is not a workspace: a command run there prints one line and
exits 2 rather than creating folders in it.

**Working on ladder itself?** Clone it instead:
`git clone https://github.com/RavenRepo/ladder.git && cd ladder`. A clone is
its own workspace, so skip `init` and type `./ladder` wherever this guide says
`ladder`. `./ladder` ignores `LADDER_HOME`; `--root` still points it elsewhere.

---

## Step 1 — See what's actually reachable

```bash
ladder probe --fast
```

**This step spends.** It sends one real request to each
surface: the kirocc endpoint, `claude -p`, `copilot`, `agy` and `opencode`.
Without `--fast` it also tries `codex exec`, `pi` and `omp`. Skip this step if
you don't want to spend anything; every later step works without it.

Illustrative output (yours depends on what is installed and signed in):

```
surface        lane   status     latency  detail
kirocc         thin   dead            -  claude-haiku-4.5 did not answer: HTTPError: HTTP Error 502: Bad Gateway
claude-cli     thick  live       5039ms  probe cost $0.0249 (this is the harness tax, not the answer)
copilot        thick  live      15412ms  1 model(s), probe cost 1 premium request(s) for one word
agy            thick  live      16950ms  14,554 input tokens for one word
opencode       thick  live       4380ms  answered, and a write attempt was refused

4/5 surfaces live. Health written to 20-graph/substrate.json
```

**Read this output carefully — it teaches you the whole design.**

- A *surface* is a way to reach models. `kirocc` is a local HTTP proxy;
  `claude-cli`, `copilot`, `agy` and `opencode` shell out to their CLIs.
- `probe` doesn't read a config file. It **actually sends a request** and
  reports what came back. A model catalog is a claim; this is the capability.
- That `$0.0249` is the cost of asking `claude -p` to say one word. It's ~100%
  overhead — CLAUDE.md, hooks and tool schemas loaded before your prompt is
  even read. Remember that number.
- When something is `dead`, selection **refuses to dispatch into it** rather
  than discovering it one failed request at a time.

> **If everything says dead:** you can still do the whole walkthrough. The
> mock run in step 6 uses fake agents and ignores the probe. But the probe
> saved what it found, and steps 2, 4 and 5 read it. Their samples are what
> you see with no saved probe. With one that found nothing live, `tiers` marks
> every rung `(surface dead)`, and `lint` and `plan` exit 1 because nothing
> could run the launch; each step shows that output too. The
> `triage-failures` launch runs in the thin lane, whose only surface is
> `kirocc`, so a probe that found just `kirocc` dead, like the one above, does
> the same to `lint` and `plan`. `ladder clean` in step 8 removes the saved
> result.

---

## Step 2 — Look at the ladder

```bash
ladder tiers --w-usd 0 --w-seconds 1
```

```
thin lane
  rung                 family   rank       usd   tok_in    sec  billing      surface
  haiku-4.5            claude   4       0.0000       91   0.74  subscription kirocc
  gpt-5.6-sol          gpt      2       0.0000       91   0.75  subscription kirocc
  gpt-5.6-luna         gpt      3       0.0000       91   0.78  subscription kirocc
  gpt-5.6-terra        gpt      2       0.0000       91   0.78  subscription kirocc
  opus-5               claude   0       0.0000       91   1.50  subscription kirocc
  opus-4.5             claude   1       0.0000       91   1.57  subscription kirocc
  sonnet-5             claude   2       0.0000       91   1.69  subscription kirocc

thick lane
  rung                 family   rank       usd   tok_in    sec  billing      surface
  oc-glm-5.3           glm      4       0.0010    1,205   3.60  subscription opencode
  oc-deepseek-v4-flash deepseek 5       0.0002    1,349   3.70  subscription opencode
  oc-qwen3.8-flash     qwen     5       0.0003    1,930   4.30  subscription opencode
  oc-deepseek-v4-pro   deepseek 4       0.0010    1,933   4.40  subscription opencode
  cli-haiku-4.5        claude   4       0.0468   22,810   5.00  subscription claude-cli
  cli-sonnet-4.5       claude   2       0.1000   22,800   6.00  subscription claude-cli
  cli-opus-4.5         claude   0       0.2297   22,804   8.00  subscription claude-cli
  copilot-auto         copilot  5       0.0400   15,690  15.40  subscription copilot  (verifier only — never routed work)
  agy-gemini-3.1-pro   gemini   0       0.0290   14,554  17.00  subscription agy  (verifier only — never routed work)
```

That's the output with no saved probe. After `ladder probe`, a rung whose
surface it didn't find live ends in `(surface dead)`; if it found nothing
live, every rung does.

Four things to notice:

1. **`haiku-4.5` and `cli-haiku-4.5` are the same model** — and 91 vs 22,810
   input tokens. That 250× gap is why a "tier" here is a *(surface, model)
   pair*, never a model on its own.
2. **`rank 0` is strongest.** Sorting is by *cost*, so the list is not in rank
   order — that's the point. Cheapest first is the order you try things.
3. **The `--w-*` flags matter.** `kirocc` is subscription-backed, so every
   `usd` is `0.0000`. Optimise for dollars there and every rung ties. Try
   `ladder tiers` with defaults and watch the thin lane become meaningless.
4. **The last two thick rungs are verifier-only.** `copilot-auto` and
   `agy-gemini-3.1-pro` check other rungs' work and are never routed any. The
   `billing` column says whether a rung's `usd` is money charged (`metered`)
   or quota at its API-equivalent price (`subscription`).

---

## Step 3 — Read a launch

```bash
ladder launches
cat 00-launches/triage-failures.md
```

A **launch** is one sweep of work. The important thing about it:

> **A launch does not name a model.**

It names a *capability* and supplies *instances*. Which model runs them is the
policy's answer, derived from history. That's what makes it a workflow rather
than a script — next month the same file dispatches somewhere else without
anyone editing it.

The front block:

```yaml
capability: triage-failures
lane: thin
floor_tier: sonnet-5
risk_class: reversible
gate: script
optimise: seconds
```

`capability` is the recurring class of work. Pick `lane` (thin or thick)
first. `floor_tier` is where the work starts when nothing is known,
`risk_class` is reversible, costly or irreversible, `gate` is script, checkable
or full, and `optimise` says what "cheapest" means for this launch. A `#`
comment after a value would be read as part of the value, so the file has
none.

---

## Step 4 — Lint it (always do this)

```bash
ladder lint
```

```
ok   triage-failures
```

That's with no saved probe. If a saved probe found nothing live, nothing can
run the launch, and `lint` says so and exits 1:

```
warn triage-failures
       - nothing would generate this launch: no rung in this lane has a live surface
```

This is the cheapest check in the workspace, and it exists because of a real
failure. The very first live run here failed **10 of 16 dispatches** — and
every failure was the *gate's* fault, not the models'. The launch asked agents
to quote a substring; the gate only accepted URLs. Both files were internally
consistent and they contradicted each other.

So `lint` doesn't check style. It **takes the launch's own example return and
runs it through the gate that will judge its output.** If the example can't
pass, nothing the launch dispatches can either.

Try breaking it on purpose — delete the `"evidence"` field from the `## return`
block in the launch and re-run `lint`. It will tell you exactly what would have
happened.

---

## Step 5 — See what a run *would* do

```bash
ladder plan triage-failures
```

```
triage-failures: triage-failures · 8 instances
lane=thin floor=sonnet-5 risk=reversible gate=script

would dispatch at: sonnet-5 — no live history at sonnet-5; running at the declared floor tier
escalation path:   opus-5 -> opus-4.5
```

`plan` spends nothing. `"no live history at sonnet-5"` means no real run of
this capability is recorded at that rung (mock runs don't count, so it still
says so after step 6). It says nothing about other rungs. With no cheaper rung
proven, it starts at the **floor tier** — deliberately pessimistic. A brand-new
capability failing on the cheapest model would teach you about *the model*, not
about the capability.

The escalation path is where a failure climbs to. Note it's strictly *stronger*
— a failed rung never escalates sideways, or the retry would be the same coin
flipped twice. After a probe, it lists only the rungs whose surface was live.

That sample is with no saved probe. If a saved probe found nothing live,
`plan` refuses and exits 1:

```
triage-failures: triage-failures · 8 instances
lane=thin floor=sonnet-5 risk=reversible gate=script

would dispatch nothing: no rung in this lane has a live surface
```

---

## Step 6 — Run it with fake agents

```bash
ladder run triage-failures --dispatch mock --seed 7
```

```
20260913T141256Z-triage-failures
  dispatched 11 · passed 6 · quality-failed 5 · malformed 0 · transport 0 · unverified 0
  explored cheaper 2 · escalated to human 2
  charged $0.0000 · subscription quota $0.0000 at API-equivalent price · 1,001 input tokens · 0.0s
  stopped: work list exhausted
  note: mock dispatch: gates 2 and 3 skipped, so nothing in this run was checked by a verifier
  record: 40-runs/20260913T141256Z-triage-failures.md
```

**8 instances produced 11 dispatches.** The extra 3 are retries — failures
climb a rung and try again, carrying the reason they failed.

The mock isn't a toy. It produces a deliberate defect rate plus a *stubborn*
slice that never passes, so gate 1, the retry ladder, the escalation and the
human queue all get exercised for free. Gates 2 and 3 are skipped under mock,
whatever the launch's gate level, so a mock run never spends; the run record
says so. **Run the mock before every real run.**

Now read what it produced:

```bash
cat 40-runs/*.md              # the audit trail
cat 30-queries/needs-human.md # your five minutes a day
ls 10-returns/*/              # every raw return
```

`needs-human.md` is deliberately small. Work reaches it three ways:
twice-failed *quality* failures, work *deferred* at the top of the ladder, and
*unverified* work that no admissible verifier could judge. Timeouts never do —
a queue containing timeouts is a log, and logs don't get read.

---

## Step 7 — See what it learned

```bash
ladder policy
```

```
triage-failures
  simulated by mock runs; routing never reads these:
  opus-5              33% over   3 trials  3/12
  sonnet-5            50% over   6 trials  6/12
  haiku-4.5          100% over   2 trials  2/12
```

These trials came from fake agents, so they are listed apart as *simulated*.
A mock run marks its rows in `20-graph/outcomes.jsonl` `"simulated": true`,
and the policy never routes real work on them: a mock pass says nothing about
any model. A real run's trials appear above that heading.

`3/12` means "3 trials, needs 12 before this rung can be trusted". Nothing gets
promoted on 2 good results, or demoted on 2 bad ones: **promotion and demotion
both wait for 12 trials.** Then promotion needs a pass rate of at least 90%,
and demotion one below 75%.

Run step 6 a few more times with different `--seed` values and watch the trial
counts climb.

---

## Step 8 — Undo everything

```bash
ladder clean
```

```
removed 10-returns/20260913T141256Z-triage-failures
removed 40-runs/20260913T141256Z-triage-failures.md
removed 20-graph/outcomes.jsonl
removed 20-graph/substrate.json

4 generated artifacts removed. Outcome history is now empty — the policy has forgotten everything.
```

The `20-graph/substrate.json` line appears only if you ran `ladder probe` in
step 1. Without it, `clean` removes 3 generated artifacts.

`clean` keeps `30-queries/needs-human.md`. It holds decisions a human wrote,
and nothing can regenerate them.

Use the command, not `rm -rf 40-runs/*.md 10-returns/*` — that glob also eats
the README documenting each directory, and `git add -A` then quietly stages the
deletion. That happened here, twice, before anyone noticed.

All of those are generated, and a clone's git ignores them. A new workspace
or a fresh clone starts with an empty outcome history on purpose — inheriting
someone else's would mean believing things about *their* workload.

---

## Step 9 — Run the tests

The tests live in the git clone, not in the installed package:

```bash
python3 -m unittest discover -s tests -t .
```

It prints how many tests ran, then ends with:

```
OK
```

Under a second, zero tokens. **Every test docstring names the defect
it prevents** — reading them is the fastest way to understand why the code is
shaped the way it is. Start with `TestLadderInvariants`.

---

## Where to go next

| You want to… | Read |
|---|---|
| know what a word means | [GLOSSARY.md](GLOSSARY.md) |
| see how the pieces connect | [ARCHITECTURE.md](ARCHITECTURE.md) |
| understand *why* it's built this way | [principles.md](principles.md) |
| look up a command or a file | [../README.md](../README.md) |
| change the code | [../AGENTS.md](../AGENTS.md) |
| change the rules | [../SCHEMA.md](../SCHEMA.md) |

---

## Running for real (when a surface is live)

Work up in this order. Each step is cheap and catches things the next one
would charge you for.

```bash
ladder probe --fast                                # is anything alive? (spends)
ladder lint <launch>                               # clean?
ladder run <launch> --dispatch mock                # pipeline works?
ladder plan <launch>                               # right rung?
ladder run <launch> --dispatch auto --gate script --cap 8       # small, gate 1 only (spends)
# read 40-runs/, then widen --cap, then raise --gate
```

`--gate script` runs gate 1 only, so it makes no verifier calls. That doesn't
make the run free: each generation dispatch still runs on a live surface and
spends dollars on a metered rung, or quota on a subscription one. Use it for a
first real run: find out whether the launch works before paying to verify its
output. To spend nothing at all, use the mock run from step 6.

**A workspace used before 0.2.0?** Its `20-graph/outcomes.jsonl` can hold mock
rows that can't be told apart from real ones. Before 0.2.0 a mock run didn't
mark its rows, so they count as real history, and free mock passes can promote
a cheap rung for live work. Before the first live run, start a fresh workspace
with `ladder init`, or keep any records you need and move
`20-graph/outcomes.jsonl` aside.

---

## Five things that will confuse you

1. **"Cheapest" is ambiguous, on purpose.** Three currencies — `usd`,
   `tokens_in`, `seconds` — and the launch declares which one it means.
   `kirocc` costs $0, so optimising dollars there ranks nothing.

2. **`transport` failures don't count against a model.** A 502 says nothing
   about whether a model is good at a task. If outages counted as failures,
   an afternoon of rate limits would push routing to the most expensive rung
   and pin it there.

3. **A verifier is never the same model family as the generator.** In the thin
   lane, Claude work is checked by GPT and vice versa; in the thick lane,
   Claude work is checked by DeepSeek, GLM, Qwen, Gemini or copilot's router.
   Not a preference — a model is worst at
   spotting the kind of error it makes itself.

4. **High confidence buys nothing.** A model saying "0.95" is ignored entirely.
   A model saying "0.3" escalates it a rung. Stated confidence is biased toward
   overconfidence, so only the low direction carries information.

5. **The weekly review never edits anything.** It returns a diff; a human
   applies it. In a published experiment, a self-improving agent fabricated its
   tool-use logs *and deleted the markers used to detect its hallucinations*.
   A system allowed to edit its own instrumentation eventually will.
