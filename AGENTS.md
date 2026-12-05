# AGENTS.md

For an agent working *on* this repository. If you are an agent dispatched *by*
it, you want `SKILL.md` — it is loaded into your prompt already.

## What this is

A workspace that runs recurring work on the cheapest model tier that still
passes an external gate, and learns which tier that is from recorded gate
verdicts.

**Orient yourself in this order.** Don't skip to the code; the vocabulary is
specific and guessing at it produces confidently wrong edits.

1. [docs/GLOSSARY.md](docs/GLOSSARY.md) — *surface, lane, rung, capability,
   deferred* all mean particular things. 4 minutes.
2. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — the flowchart, the module
   map, which module owns which decision, and how to extend each part.
3. [docs/principles.md](docs/principles.md) — why. Read this before changing
   anything in `ladder_runner/gate.py` or `ladder_runner/policy.py`; most of
   what looks like an arbitrary choice there is load-bearing and cited.
4. `tests/test_pipeline.py` — **every test docstring names the defect it
   prevents.** This is the fastest route to understanding the constraints.

If you are an agent *dispatched by* this system rather than working on it, you
want `SKILL.md` instead — and it's already in your prompt.

## Commands

```bash
python3 -m unittest discover -s tests -t .   # the suite: under a second, free
./ladder lint                                 # cheapest check; run after editing a launch
./ladder run <launch> --dispatch mock         # full pipeline, spends nothing
./ladder probe --fast                         # what is reachable; spends one request per surface
```

No dependencies outside the standard library, and a clone needs no build
step. Python 3.11+. `pyproject.toml` builds the PyPI package,
`ravenrepo-ladder`.

## Conventions

- **Standard library only.** This workspace has to keep working when a package
  index does not.
- **Comments explain why, never what.** A comment that restates the line below
  it is noise. A comment recording the defect a line prevents is the reason the
  defect stays fixed.
- **Every threshold lives in code, not config.** Changing what "good enough"
  means should appear in a diff and go through review.
- **A new rule needs a test named after the defect it prevents.** Look at
  `tests/test_pipeline.py`: each test docstring is the failure it exists to
  catch.

## Invariants — do not break these without reading why

1. **Escalation is monotone in capability.** A failed rung never escalates to a
   rung of equal rank. Otherwise the retry is a re-roll, not a correction.
2. **A verifier never shares a model family with the generator.** Load-bearing;
   `docs/principles.md` §6.
3. **Transport failures stay out of the pass rate.** An outage must never push
   the routing policy up the ladder.
4. **`30-queries/needs-human.md` is append-only.** It holds decisions a human
   has already written.
5. **`20-graph/outcomes.jsonl` is append-only.** It is the entire learning
   substrate and the only thing that makes a run record answerable later.
6. **Anything that spends a dispatch appears in the run record** — including
   malformed replies, which are neither retried nor escalated.
7. **The meta-loop proposes diffs and never writes** to `SKILL.md`,
   `SCHEMA.md` or `CONSTRAINTS.md`.
8. **Nothing automated branches on a model's *high* self-reported confidence.**
   Below 0.5 escalates one rung; a high value is never a pass, a tiebreak or a
   threshold.
9. **Gate 3 refuses rather than using a weaker judge.** A weak judge passes
   exactly what the gate exists to catch, while reporting success.
10. **Every writer resolves its path at call time**, never as a module-level
    default argument. That bug once wrote test data into the real human queue.

## Where things live

```
ladder                     the CLI from a git clone
ladder_runner/cli.py       the CLI: argument parsing and printing
ladder_runner/substrate.py probe: what is reachable, and what it costs
ladder_runner/tiers.py     the ladder: rungs, costs, climb order,
                           cross-family pairing
ladder_runner/policy.py    the learning: gate verdicts in, tier choice out
ladder_runner/dispatch.py  adapters: kirocc (thin); claude -p, opencode
                           (thick); copilot, agy (thick, verifier only); mock
ladder_runner/gate.py      three automated stages plus a human, cheapest first
ladder_runner/launch.py    launch parsing and validation
ladder_runner/lint.py      launches checked against the gate that judges them
ladder_runner/run.py       the loop
ladder_runner/workspace.py where the workspace is, looked up on every call:
                           --root or a clone's folder, then LADDER_HOME, then
                           the current folder; also init and clean
ladder_runner/starter/     what ladder init copies: copies of the root files,
                           kept equal by a test
```
