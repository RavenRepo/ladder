# Contributing to Ladder

Thanks for considering a contribution. This project has a small, specific
vocabulary and a set of invariants that are each a defect that happened before
it became a rule. Reading the docs first will save you from making edits that
are confidently wrong in ways that are hard to review.

---

## Getting started

```bash
git clone https://github.com/RavenRepo/ladder.git && cd ladder
python3 -m unittest discover -s tests -t .   # under a second, free
./ladder run triage-failures --dispatch mock  # full pipeline, spends nothing
```

**Prerequisites:** Python 3.11+. Nothing else: no dependencies outside the
standard library, and a clone runs as it is, with no install or build step.
`./ladder` uses the clone as its workspace and ignores `LADDER_HOME`; an
explicit `--root` still points it elsewhere. To use ladder rather than change
it, install it instead: `pipx install ravenrepo-ladder` (see the README).

The mock dispatch exercises the pipeline — tier selection, dispatch, gate 1,
retries, recording — without spending tokens or dollars. It spends nothing at
any gate level: gates 2 and 3 are skipped under mock, and the run record says
so. Its outcomes are recorded as simulated, so they never route real work. If the tests pass and the mock run completes, your checkout is healthy.

---

## Read before you code

The vocabulary here is specific. *Surface*, *lane*, *rung*, *capability*, and
*deferred* all mean particular things, and guessing at them produces edits that
look right but break invariants. Read these three, in this order:

1. **[docs/GLOSSARY.md](docs/GLOSSARY.md)** — the terms. 4 minutes.
2. **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** — the module map, the
   flowchart, which module owns which decision, how to extend each part.
   10 minutes.
3. **[docs/principles.md](docs/principles.md)** — *why*. Read this before
   changing anything in `ladder_runner/gate.py` or `ladder_runner/policy.py`;
   most of what looks like an arbitrary choice there is load-bearing and
   cited. 25 minutes.

Then skim `tests/test_pipeline.py`. Every test docstring names the defect it
prevents — that's the fastest route to understanding the constraints.

---

## Code conventions

- **Standard library only.** No pip dependencies, no exceptions. This
  workspace has to keep working when a package index does not.

- **Comments explain *why*, never *what*.** A comment that restates the line
  below it is noise. A comment recording the defect a line prevents is the
  reason the defect stays fixed.

- **Every threshold lives in code, not config.** Changing what "good enough"
  means should appear in a diff and go through review. No environment
  variables, no config files for promotion thresholds or pass-rate bars.

- **A new rule needs a test named after the defect it prevents.** Look at
  `tests/test_pipeline.py`: each test docstring is the failure it exists to
  catch. If you can't name the defect, the rule may not be needed.

- **No formatter is enforced**, but clean Python style is expected. Readable
  code, consistent with what's already there.

---

## Testing

```bash
python3 -m unittest discover -s tests -t .
```

Under a second, no network, no tokens, completely free.
Run them before every commit.

The tests cover:

- **Tier ordering invariants** — escalation is monotone, cross-family pairing
  holds, across every rung in the ladder.
- **Policy learning** — promotion, demotion, exploration, and floor-tier
  behaviour, simulated over multi-run sequences.
- **Gate stages** — each stage's accept/reject boundary, failure
  classification, the cross-family constraint, gate-3 refusal.
- **Dispatch** — transport error handling, malformed-reply classification,
  the mock adapter's contract.
- **Launch validation** — the linter catches launches that can't pass their
  own gate.

**Naming convention:** every test docstring names the defect it prevents, not
what the test does. `test_transport_excluded_from_pass_rate` tells you the
bug. If your new test can't name a defect, it may be testing plumbing
rather than behaviour.

---

## The invariants

These are each a bug that happened. The numbered list lives in
[AGENTS.md](AGENTS.md#invariants--do-not-break-these-without-reading-why); code and tests cite it by number, as in "AGENTS.md
invariant 3". Do not break any of them without reading the rationale in
[docs/principles.md](docs/principles.md) and
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## How to add things

### Add a model

Add a `Tier(...)` to `LADDER` in `ladder_runner/tiers.py`. Set `family`
correctly — it is what the cross-family constraint keys on. Run the tests; the
invariant tests sweep every rung, so a badly ranked or mis-familied addition
fails immediately.

### Add a surface

1. Write a `probe_*()` function in `ladder_runner/substrate.py` that sends
   one real request and returns health data, and record the surface's
   measured fixed context in `MEASURED_CONTEXT_WEIGHT` there.
2. Add it to `probe_all()`.
3. Write a dispatcher class in `ladder_runner/dispatch.py` with a
   `run(works) -> [Return]` method, and register it in `DISPATCHERS`.
4. Add tiers pointing at the new surface in `ladder_runner/tiers.py`. Set each
   tier's `billing` (`metered` or `subscription`), and if the surface serves
   more than one model family, add it to `MULTI_FAMILY_SURFACES`.
5. If the surface may generate work, add it to the `--dispatch` choices in
   `ladder_runner/cli.py`. A verifier-only surface stays out of them.

The `Return` contract is the only thing that matters: set
`transport_error=True` when the model **never answered**, and leave
`record=None` when it answered with something unparseable. Getting that
distinction wrong is the one way to corrupt the learning substrate.

**Note on `kirocc`:** the existing thin-lane surface talks to a local HTTP
proxy at `127.0.0.1:3456` that speaks the Anthropic Messages API
(`/v1/messages`). To use another server that speaks that API, change
`KIROCC_BASE` in `ladder_runner/substrate.py` and the thin-lane model ids in
`ladder_runner/tiers.py`. A server with a different API needs its own
surface, added with the steps above.

### Add a gate stage

Gates are callables returning `(ok, reasons, retryable, verifier_tier)`.
Insert the new stage into `run_gate()` in `ladder_runner/gate.py` **in cost
order** — the ladder's economics depend on free checks running first.

### Add a capability (write a launch)

1. Write a launch file in `00-launches/`. A launch names a capability and
   supplies instances; it **never** names a model — the policy decides the
   rung from history.
2. Run `./ladder lint <name>` — it checks whether the launch's own example
   can pass its own gate.
3. Run `./ladder run <name> --dispatch mock` — exercises the full pipeline
   at zero cost.
4. Run a small real dispatch with `--gate script` to confirm the surface
   handles it.

### Change a file that `ladder init` copies

`ladder_runner/starter/` holds what `ladder init` copies into a new workspace:
`SKILL.md`, `CONSTRAINTS.md`, `templates/meta-review.md`,
`00-launches/triage-failures.md` and the numbered folders' READMEs. Each is a
copy of the file at the repo root, which is what a clone uses. Change both; a
test fails until they match.

---

## Pull request process

Before opening a PR:

1. **Run the tests.** `python3 -m unittest discover -s tests -t .` — all
   must pass.
2. **Run lint** on any launch you touched. `./ladder lint <name>`.
3. **Run a mock.** `./ladder run <name> --dispatch mock` on any launch
   affected by your change.
4. **Describe what changed and what defect the change prevents.** "Refactored
   X" is not useful. "Gate 2 was accepting fabricated quotations when the
   source text contained Unicode whitespace" is.

If your change adds a threshold, a rule, or a constraint, it needs a test
named after the defect it prevents. If your change touches `gate.py` or
`policy.py`, say which section of `docs/principles.md` you read and why the
invariants still hold.

If you change a workflow, pin every action to a full commit SHA, with the
version in a comment (`uses: actions/checkout@<sha> # v7.0.1`). A repository
setting rejects unpinned actions, and allows only GitHub-owned actions and
PyPA's PyPI publish action at one listed commit.

---

## Reporting issues

Open an issue on GitHub. Include:

- **The command you ran** — the full `ladder ...` or `./ladder ...`
  invocation.
- **Your ladder version** — `ladder --version`, and the commit if you run
  from a clone.
- **The output** — paste it, don't describe it.
- **Your Python version** — `python3 --version`.
- **Your OS**, if relevant (surface probing is platform-sensitive).

If the issue involves a gate verdict or policy decision, include the relevant
lines from `20-graph/outcomes.jsonl` if you have them — they're the evidence
the system acted on.
