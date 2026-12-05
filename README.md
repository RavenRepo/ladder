# ladder: cut LLM costs with empirical model routing

[![CI](https://github.com/RavenRepo/ladder/actions/workflows/ci.yml/badge.svg)](https://github.com/RavenRepo/ladder/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/RavenRepo/ladder/blob/main/LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen.svg)
[![Sponsor](https://img.shields.io/badge/sponsor-%E2%9D%A4-db61a2.svg?logo=githubsponsors)](https://github.com/sponsors/RavenRepo)
[![Website](https://img.shields.io/badge/website-ravenrepo.github.io%2Fladder-7cc4ff.svg)](https://ravenrepo.github.io/ladder/)

Run recurring LLM work on the cheapest model tier that still passes an external gate, and let the run history -- not a guess -- decide which model that is.

Everything runs on the expensive model because nobody knows which tasks need it. `ladder` finds out empirically: it occasionally trials a cheaper rung, checks every result with a verifier *outside* the model that produced it, and promotes or demotes based on counted verdicts. Nothing is ever promoted because a model said it was confident.

---

## Why

LLM routing today is either a fixed config ("always use GPT-4") or a learned router that predicts query difficulty. The fixed config overspends. The learned routers -- across 400K instances and 33 models -- frequently [fail to beat Best-Single-Model](https://arxiv.org/abs/2601.07206), and the safe down-routing ceiling may be [~20% of queries](https://arxiv.org/abs/2404.14618). Per-query difficulty estimation itself [converges far below oracle](https://arxiv.org/abs/2606.07587) because routers learn global trends rather than query-specific signal.

`ladder` takes a different approach: **don't predict difficulty -- measure it.** Run work at your declared floor, explore cheaper rungs on a fraction of dispatches, gate every return (with a cross-family verifier under `gate: checkable` or `full`), and let counted pass rates drive promotion. The unit of learning is the *capability* (a recurring class of work), not the individual query, because that is where the signal actually lives.

The run record answers the question for *your* workload. "The expensive rung was right all along" is a valid, cheaply obtained result.

---

## Quick start

Python 3.11+. No dependencies outside the standard library.

```bash
pipx install ravenrepo-ladder
ladder init ~/ladder-work && cd ~/ladder-work     # a workspace; any folder will do
ladder probe --fast                               # which surfaces answer; spends one request each
ladder lint                                       # check all launches against their own gates
ladder run triage-failures --dispatch mock        # full pipeline, fake agents, zero cost
ladder policy                                     # what the system now believes
```

The package is `ravenrepo-ladder`. `pipx install ladder` installs a different project. `ladder init` creates a workspace: the numbered folders, a first launch, `SKILL.md`, `CONSTRAINTS.md` and the meta-review template. Commands then run in the workspace given by `--root`, else `LADDER_HOME`, else the current folder: see [Which workspace](https://github.com/RavenRepo/ladder/blob/main/README.md#which-workspace).

To work on ladder itself, clone it instead. A clone is its own workspace, and `./ladder` runs the same commands with no install or build step:

```bash
git clone https://github.com/RavenRepo/ladder.git && cd ladder
./ladder run triage-failures --dispatch mock       # full pipeline, fake agents, zero cost
python3 -m unittest discover -s tests -t .        # the test suite: under a second, zero tokens
```

Of the commands above, only `ladder probe` spends; outside this list, so does any `ladder run` without `--dispatch mock`. Probe sends one real request to each surface: the kirocc endpoint, `claude -p`, `copilot`, `agy` and `opencode`, and without `--fast` also `codex exec`, `pi` and `omp`. Use `--fast`. Every other command above is free. See [docs/GETTING-STARTED.md](https://github.com/RavenRepo/ladder/blob/main/docs/GETTING-STARTED.md) for the full guided walkthrough.

---

## How it works

### 1. Lane before tier

The same model costs wildly different amounts depending on how you reach it (its *surface*). Measured here, identical one-word prompt:

| Surface | Model | Input tokens | Cost |
|---|---|---|---|
| HTTP endpoint | `claude-haiku-4.5` | **91** | subscription-backed |
| `claude -p` | `claude-haiku-4.5` | **22,810** | **$0.0468** |
| `claude -p` | `claude-opus-4.5` | **22,804** | **$0.2297** |

`claude -p` drags ~22,800 tokens of harness -- CLAUDE.md, hooks, plugin tool schemas -- into every dispatch, identically on every model. Choosing a lane matters roughly **250x more** than choosing a model.

- **thin lane** (HTTP endpoint, ~91 tokens): classification, extraction, scoring, verification, summarising. Cheap rungs pay off enormously.
- **thick lane** (`claude -p`, ~22,800 tokens; read-only `opencode`, ~1,200–1,900): work that must read the repo (read-only: no edits, no shell). Inside `claude -p`, going cheap saves 4.9x on a floor that is 100% overhead.

A tier is a *(surface, model)* pair, not a model. `haiku-4.5` and `cli-haiku-4.5` are the same weights and two different rungs, because the fixed cost differs by 250x.

### 2. External gate with cross-family verification

Every return is judged by something outside the model that produced it. The gate has three automated stages, run cheapest-first; what they can't settle goes to a human:

1. **script** (free) -- structural checks, evidence validation against the instance text
2. **checkable** -- a cheap model from a *different* family verifies claims
3. **judgment** -- a peer-or-stronger model from a *different* family judges quality

Cross-family verification is a hard constraint. In the thin lane, Claude checks GPT's work and GPT checks Claude's. In the thick lane, Claude's work is checked by DeepSeek, GLM or Qwen (on `opencode`), Gemini (on `agy`) or copilot's router, and opencode's work by another of its families or by Claude. A model never judges its own family's output (agy is the one case that can't be checked; see Known limits), and a weaker verifier never substitutes for a stronger one.

### 3. The learning loop

```
explore cheaper rung --> dispatch --> gate verdict --> record outcome --> promote or demote
```

- A capability with no history starts at its declared **floor tier** (deliberately pessimistic)
- 15% of dispatches trial the cheapest undecided rung
- Promotion and demotion both wait for 12 trials on a rung; then promotion needs a 90% pass rate, and demotion a rate below 75%
- If a capability's instances vary too much for one tier, `needs_split` flags it

### 4. Six outcomes: a pass and five failure classes

| Class | Meaning | What happens |
|---|---|---|
| **passed** | cleared every gate stage | recorded, counts toward promotion |
| **quality failed** | real return, failed a gate | retried with the reason, one rung up; to human queue at retry cap |
| **transport failed** | never answered (timeout, 401, 502), or answered from another model family than the rung asked for | retried clean; **excluded from pass rate** |
| **malformed** | answered, not in the schema | logged, dropped, counts against the rung |
| **deferred** | passed but confidence < 0.5 | escalated one rung without consuming a retry; to human queue at the top of the ladder; excluded from pass rate |
| **unverified** | no admissible verifier could judge it: no gate 2 verifier, gate 3 refused, an inadmissible verifier, or a malformed verdict | not retried; straight to the human queue; **excluded from pass rate** |

Transport failures staying out of the pass rate is load-bearing: an outage must never push routing up the ladder.

---

## Command reference

| Command | What it does | Spends? |
|---|---|---|
| `ladder init <dir>` | Create a workspace in `<dir>`, making the folder if it is missing: the numbered folders and their READMEs, the `triage-failures` launch, `SKILL.md`, `CONSTRAINTS.md` and the meta-review template. Never overwrites a file; lists what it created and what it skipped | No |
| `ladder --version` | Print the version | No |
| `ladder probe [--fast]` | Measure which surfaces answer; writes `substrate.json`. `--fast` skips `codex exec`, `pi` and `omp` | **Yes**: one request per surface |
| `ladder tiers [--w-usd N] [--w-tokens N] [--w-seconds N]` | Print both ladders, cheapest-first under given weights | No |
| `ladder launches` | List defined launches | No |
| `ladder lint [launch]` | Run a launch's example through its own gate | No |
| `ladder plan <launch>` | Show what a run would dispatch and why | No |
| `ladder run <launch> [--dispatch mock\|auto\|kirocc\|claude-cli\|opencode] [--gate ...] [--cap N]` | Execute a run. `auto` picks the surface by tier; `agy` and `copilot` are verifier-only and can't be chosen. `mock` is the default and spends nothing at any gate level: gates 2 and 3 are skipped under mock, and the run record says so. Its outcomes are recorded as simulated, and routing never reads them. `--cap` counts generation dispatches only; verifier calls don't count toward it. It must be 1 or more, and the run record lists the instances it left undispatched as unfinished | Depends on dispatcher |
| `ladder clean` | Delete generated artifacts; keeps every README and `30-queries/needs-human.md`. **Erases policy memory** | No |
| `ladder review [--days 7] [--out FILE]` | Build the weekly meta-review prompt, in `40-runs/meta-review-prompt.md`. `--out` exports it to a file you choose, which may be outside the workspace; every other file ladder writes must be a real file inside it | No |
| `ladder policy` | Show current pass rates and promotion state per capability, with mock runs' trials listed apart as simulated | No |

### Which workspace

Every command except `init` and `tiers` works in a workspace, found in this order:

1. `--root DIR`, a global option, so it goes before the command: `ladder --root ~/ladder-work lint`;
2. the folder named by the `LADDER_HOME` environment variable;
3. the current folder.

A folder without `00-launches/` is not a workspace. A command run there prints one line and exits 2 instead of creating folders. `./ladder` in a clone uses the clone as its workspace and ignores `LADDER_HOME`; `--root` still points it elsewhere.

---

## Writing a launch

A launch names a **capability** and supplies instances. Which model runs them is the policy's answer, derived from history -- next month the same file dispatches somewhere else without anyone editing it.

```yaml
---
capability: triage-failures
question: Which failures are procedure defects?
lane: thin
floor_tier: sonnet-5
risk_class: reversible
gate: script
optimise: seconds
max_dispatches: 40
max_attempts: 2
---

## prompt
Classify {instance}. Cite the substring that decides it.

## return
{"capability":"...","instance":"...","claims":[{"statement":"...","evidence":"..."}]}

## instances
- one per line
```

`capability` names the recurring class of work. The allowed values are: `lane` thin or thick; `risk_class` reversible, costly or irreversible; `gate` script, checkable or full; `optimise` usd, seconds, tokens or balanced. Don't put a `#` comment after a value: the parser reads it as part of the value.

Three fields decide more than they look like they do:

- **`floor_tier`**: where a new capability starts. Never set it to the cheapest rung -- a new capability failing there teaches you about the rung, not the capability.
- **`risk_class: irreversible`**: anything that sends, pays, or publishes. Requires `gate: full`. `ladder run` never trials or routes it below its floor, even when a cheaper rung has passing history, and refuses a `--gate` override below `full`. An experiment you cannot undo is not controlled.
- **`optimise`**: names the cost objective. Get it wrong on a subscription-backed surface and every rung scores identically.

Then: `./ladder lint <name>` before you run it.

---

## The files, and who writes them

One author per directory. Numeric prefixes fix the write order.

### You write these

| File | What it is |
|---|---|
| `SCHEMA.md` | Node types, edge types, gate stages, thresholds. The contract. |
| `SKILL.md` | The procedure, loaded at the top of every dispatch |
| `CONSTRAINTS.md` | Corrections that carry forward, loaded before `SKILL.md` |
| `00-launches/*.md` | One question per sweep |

### The system writes these -- do not edit by hand

| Path | What it is |
|---|---|
| `10-returns/<run-id>/` | Raw returns, one file per dispatch |
| `20-graph/outcomes.jsonl` | **Append-only.** One row per dispatch. The entire learning substrate. A mock run's rows are marked simulated and never route work. |
| `20-graph/substrate.json` | Last probe result |
| `40-runs/<run-id>.md` | The audit trail; with the policy state, what the meta-review reads |

### The one shared file

`30-queries/needs-human.md` -- the system appends; you write decisions under the entries. Nothing ever rewrites it, because it is the only file holding work a human has already done.

---

## Running for real

Checklist before a first real run:

1. `ladder probe --fast` -- is anything alive? (spends one request per surface)
2. `ladder lint <launch>` -- clean?
3. `ladder run <launch> --dispatch mock` -- does the pipeline work?
4. `ladder plan <launch>` -- is the rung it picked the one you expected?
5. `ladder run <launch> --dispatch auto --gate script --cap 8` -- small, gate 1 only: no verifier calls, but generation still spends
6. Read `40-runs/`. Then widen the cap, then raise the gate.

### Surfaces and `kirocc`

`ladder` talks to models through **surfaces** -- an HTTP endpoint or a CLI harness.

The default thin-lane surface is `kirocc`, the name this project gives a local HTTP proxy at `127.0.0.1:3456` that speaks the Anthropic Messages API (`POST /v1/messages`, plus `GET /v1/models` for the probe) and serves Claude and GPT models. `ladder` sends it no API key. To point the thin lane at another server that speaks the same API without a key, change `KIROCC_BASE` in `ladder_runner/substrate.py` and the model ids of the thin-lane rungs in `ladder_runner/tiers.py`. [Ollama](https://ollama.com/), [vLLM](https://github.com/vllm-project/vllm) and [LiteLLM](https://github.com/BerriAI/litellm) can serve it if the version you run has an Anthropic-compatible `/v1/messages` endpoint. A server with a different API, such as OpenAI's `/v1/chat/completions`, needs its own surface: see [CONTRIBUTING.md](https://github.com/RavenRepo/ladder/blob/main/CONTRIBUTING.md#add-a-surface).

The thick lane has four surfaces, all CLIs billed as subscription quota, with two exceptions: `claude -p` on an API key spends dollars, and `copilot` charges each premium request at GitHub's overage rate once the plan's monthly allowance is used up.

| Surface | Families | Role | Fixed overhead |
|---|---|---|---|
| `claude-cli` (`claude -p`) | Claude | generates with Read, Glob, Grep and web search only: no edits, no shell, no MCP servers, no project settings or hooks | ~22,800 tokens |
| `opencode` (OpenCode Go) | DeepSeek, GLM, Qwen | generates read-only; gate 2 verifier; gate 3 judge for `cli-haiku-4.5` and opencode work | ~1,200–1,900 tokens |
| `agy` (Antigravity) | Gemini | gate 3 judge only, run without the repo | ~14,500 tokens |
| `copilot` | whatever its router picks | gate 2 verifier only; never gate 3. Shell and writes denied. Its built-in GitHub MCP server and any configured MCP servers stay enabled: copilot documents controls to turn them off, which ladder doesn't use yet (see SECURITY.md) | ~15,700 tokens |

`claude-cli` needs Claude Code 2.1.259 or later, for `--permission-prompts`; its other flags are older. Where an administrator has deployed a managed (enterprise) `managed-mcp.json`, `--strict-mcp-config` makes Claude Code exit at startup, so `claude-cli` can't run there ([Claude Code docs](https://code.claude.com/docs/en/managed-mcp)). Copilot's MCP controls are in the [Copilot CLI reference](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference). `opencode` is forced read-only by a dedicated agent injected per dispatch on a private `--standalone` server. `agy` cannot be made read-only from its CLI, so it never generates and never sees the repo. `CLAUDE_CLI_BILLING` in `ladder_runner/tiers.py` says whether `claude -p` spends dollars (API key) or quota (subscription); run records report the two separately. They count copilot as subscription quota: its premium requests come from the plan's allowance, and its dollar figure is one request at the overage rate, as an API-equivalent price. agy reports no price, so its spend is reported as unknown.

---

## Documentation

| Document | What it covers |
|---|---|
| [docs/GETTING-STARTED.md](https://github.com/RavenRepo/ladder/blob/main/docs/GETTING-STARTED.md) | Guided first hour -- every walkthrough step but `ladder probe` is free |
| [docs/ARCHITECTURE.md](https://github.com/RavenRepo/ladder/blob/main/docs/ARCHITECTURE.md) | Data flow, module map, mermaid diagram, how to extend |
| [docs/GLOSSARY.md](https://github.com/RavenRepo/ladder/blob/main/docs/GLOSSARY.md) | Precise definitions: rung, lane, capability, deferred, ... |
| [docs/principles.md](https://github.com/RavenRepo/ladder/blob/main/docs/principles.md) | Why it's built this way -- measurements and 33 cited papers |
| [SCHEMA.md](https://github.com/RavenRepo/ladder/blob/main/SCHEMA.md) | The contract: node types, edge types, thresholds |
| [AGENTS.md](https://github.com/RavenRepo/ladder/blob/main/AGENTS.md) | Conventions and invariants for changing the code |

---

## Known limits

- **Learning unit is the capability, not the query.** No per-query difficulty estimate. If instances vary too much, `needs_split` says so; split the capability.
- **Self-reported confidence is one-directional.** Low confidence escalates; high confidence grants nothing. Verbalized confidence is biased toward overconfidence (see `docs/principles.md` section 5).
- **Gate 3 refuses rather than using a weaker judge.** In the thin lane, `opus-5` and `opus-4.5` work has no peer-or-stronger GPT judge, so under `gate: full` it is filed unverified and goes to a human. In the thick lane the same happens to `cli-opus-4.5` and `cli-sonnet-4.5` work when agy is dead.
- **The cross-family rule can't be checked on `agy` verdicts.** agy doesn't report which model answered. If it fell back to a Claude model, Claude would judge Claude's work and nothing here would notice. Re-probe after any agy update.
- **opencode doesn't always say which model answered.** A rung's model is pinned with `-m`, so an answer is accepted when the session export names no model, or a blank one, or opencode reports no session, but its family goes unchecked. The run record notes every such return.
- **A copilot verdict counts only from a model of a known family.** Its router picks the model per call. When the id it reports names no family ladder knows, the verdict is refused and the work goes to a human as unverified.
- **Down-routing is riskier in the thick lane.** Multi-step failures compound; raise `floor_tier` there.
- **Thick-lane `gate: full` depends on `agy`.** It is the only non-Claude rung seated at rank 0, so with agy dead, gate 3 for `cli-opus-4.5` and `cli-sonnet-4.5` refuses -- the linter catches it. Its rank is declared, not measured.
- **Expect the boring end of the savings range.** RouteLLM's 3.66x is measured against a random router at equal quality, not against always calling the strong model. Across 400K instances and 33 models, several published routers [fail to beat Best-Single-Model](https://arxiv.org/abs/2601.07206) (arXiv:2601.07206), and Random is competitive on math and code (arXiv:2504.07113). This workspace gates on verifiable evidence, so assume the low end. The reason to run it is that the run record answers the question for *your* workload.
- **No per-query difficulty estimation, deliberately.** 21 routing methods across 5 benchmarks converge far below oracle (arXiv:2606.07587). The unit of learning here is the capability -- category-level signal, stated as design rather than discovered as failure.

---

## FAQ

**How do I reduce LLM API costs without losing quality?**
Measure instead of guessing. `ladder` starts every recurring task at a deliberately pessimistic floor model, trials a cheaper rung on 15% of dispatches, checks every result, with a verifier from a different model family under `gate: checkable` or `full`, and only promotes a cheaper model after 12 trials above the bar.

**How is `ladder` different from an LLM router?**
Most routers predict per-query difficulty. `ladder` learns per capability (a recurring class of work) from counted, externally verified outcomes, and never promotes a model because the model said it was confident.

**Why does the API surface matter more than the model?**
The same model cost about 250x more through `claude -p` than through a plain HTTP endpoint, because the CLI adds about 22,800 tokens of harness to every call. A tier is a *(surface, model)* pair for that reason.

**What does it take to try it?**
Python 3.11+ and `pipx install ravenrepo-ladder`; it has no other dependencies. The mock dispatcher runs the full pipeline for free, and the test suite runs in under a second with no network and no tokens.

## Contributing

See [CONTRIBUTING.md](https://github.com/RavenRepo/ladder/blob/main/CONTRIBUTING.md) for how to contribute, code conventions, testing, and the PR process.

## Author

`ladder` is built and maintained by [Amit Kumar](https://iamamitkumar.dev) ([@growthperclick](https://x.com/growthperclick)), a founder and AI engineer who builds open tooling around AI coding agents: model routing, evals, guardrails and governance. More at [growthperclick.com](https://growthperclick.com) and on [GitHub](https://github.com/RavenRepo).

## Sponsor

`ladder` is free and open source. Sponsorship pays for re-measuring the ladder as new models and surfaces ship, for the verifier runs behind those measurements, and for keeping the tool dependency-free. If it cuts your model bill, please consider [sponsoring on GitHub](https://github.com/sponsors/RavenRepo).

## License

[MIT](https://github.com/RavenRepo/ladder/blob/main/LICENSE)
