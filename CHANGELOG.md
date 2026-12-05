# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/). Until 1.0, a minor version may change behaviour.

## [Unreleased]

## [0.2.0] - 2026-12-05

### Added
- **On PyPI as `ravenrepo-ladder`.** `pipx install ravenrepo-ladder` installs the `ladder` command; the `ladder` package on PyPI is a different project. It has no runtime dependencies and needs Python 3.11 or later. `ladder --version` prints the release, for bug reports from a copy that has no commit to name. The sdist holds no tests, since they read files only a clone has; run them from a clone.
- **`ladder init <dir>`** creates a workspace from starter files shipped in the package: the numbered folders and their READMEs, the `triage-failures` launch, `SKILL.md`, `CONSTRAINTS.md` and the meta-review template. It never overwrites a file, and lists what it created and what it skipped.
- **Workspaces.** Commands run in the workspace given by `--root`, else `LADDER_HOME`, else the current folder. A clone's `./ladder` uses the clone unless `--root` says otherwise. Outside a workspace, every command but `init` and `tiers` prints one line and exits 2, instead of creating its folders wherever it was started. `ladder run` prints the run record's path so that it opens from the current folder.
- **Two thick-lane surfaces.**
  - `agy` (Antigravity, Gemini) judges at gate 3. It runs from an empty folder with `--sandbox`, never sees the repo and never generates.
  - `opencode` (OpenCode Go: DeepSeek, GLM and Qwen) generates read-only and verifies at gates 2 and 3. Each dispatch runs on a private standalone server through a dedicated agent that denies every tool that writes, and `ladder probe` marks it dead if a write gets through.
  - On a surface that serves several families, a rung's family follows its model id, so a Claude model on agy or opencode can't verify Claude work.
- **The run record says what its counts can't.** A Notes section records facts such as a mock run's skipped gates, and any return accepted with a caveat, such as agy's unknown spend or a model opencode didn't report. Each saved return names the model that answered, where the surface reports it.
- **Project housekeeping that missed the v0.1.0 tag.** The tag was cut before these landed, so v0.1.0's source doesn't have them: the website, `CITATION.cff`, CI on every pull request (tests, lint and a mock run), code owners, private security reports, and sponsorship links. The Code of Conduct was removed.

### Changed
- **Dollars charged and subscription quota are reported apart.** Each rung is billed as metered dollars or as subscription quota, and the run record and the `ladder run` summary report the two separately. `claude -p` spends dollars on an API key and quota on a subscription (`CLAUDE_CLI_BILLING` in `ladder_runner/tiers.py` says which). copilot counts as quota, priced at its overage rate as an API-equivalent price. agy reports no price, so its spend is reported as unknown.
- **`--dispatch` offers only the surfaces that may generate:** `mock`, `auto`, `kirocc`, `claude-cli` and `opencode`. `--dispatch copilot` is gone: copilot and agy are verifier-only.
- **The runner package is `ladder_runner`,** and the command lives in `ladder_runner/cli.py`. `./ladder` in a clone is a shim over it and works as before.
- **CI tests Python 3.11 to 3.14,** every version the package lists, and a test fails if the two drift apart. A second job builds the wheel with the hash-pinned tools, installs it, and outside the checkout runs `ladder --version`, `ladder init`, `ladder lint` and a mock run.
- **Links work outside the repo.** README links are absolute, so they also work on the PyPI project page. `SKILL.md` and the meta-review template link `SCHEMA.md` and `docs/principles.md` on GitHub, since a workspace made by `ladder init` doesn't have them.
- **The docs claim no more than the code does.**
  - `ladder probe` is the one command in the quick start that spends: it sends a real request to every surface it knows. The README, GETTING-STARTED and the website had called it free.
  - kirocc speaks the Anthropic Messages API and gets no API key; the docs had called it OpenAI-compatible.
  - Every thick-lane surface is read-only, and a different family checks the result only under `gate: checkable` or `full`.
  - `SKILL.md` and `CONSTRAINTS.md`, which every dispatch reads, told agents that nothing reads their confidence and that only locators count as evidence. A confidence below 0.5 escalates the work one rung, and a verbatim quotation from the instance counts too.
  - The launch examples lost their trailing comments, which the parser read as part of the value, so a launch copied from them failed validation.
  - The docs list every way work reaches the human queue, all six outcomes, what `--cap` counts, the verifier pairs in each lane, and the capability graph as a design that isn't built yet.

### Fixed
- **Irreversible launches no longer explore.** 0.1.0 said `risk_class: irreversible` disables downward exploration and requires `gate: full`, and `ladder plan` said so too, but `ladder run` never passed the risk class on: an irreversible run still trialled cheaper rungs, and `--gate script` ran it below `full`. A run now never explores irreversible work, and refuses a `--gate` below `full` with one line on stderr and exit 2. Passing history on a rung below the floor, earned before the launch was declared irreversible, no longer routes it there, and `execute()` itself refuses a gate below `full` before it dispatches or writes anything.
- **A verdict passes only when `ok` is the boolean `true`.** 0.1.0 tested `ok` for truthiness, so a verifier that answered `{"ok": "false"}` or `{"ok": "no"}` passed the record it had rejected. A verdict whose `ok` isn't a boolean is now a schema failure, for every verifier, a custom one included, and so is one whose `reasons` isn't a list of strings: the work is filed `unverified`. A numeric `reasons` had crashed the run, and the verifier call's spend was lost with it.
- **Null evidence fails gate 1.** 0.1.0 turned a claim's statement and evidence into text, so a null evidence line became the quotation `None`, which matched any instance containing "none", and numbers and lists got through the same way. Both must now be non-empty strings.
- **A mock run never calls a real verifier.** 0.1.0 called the mock free, but a mock run at `gate: checkable` or `full` started real verifier calls and spent money. Under mock, gates 2 and 3 are skipped at every gate level, and the run record and the summary say so, so a mock run can't be read as verified work.
- **Mock runs no longer teach the routing policy.** A mock run's outcomes were recorded as ordinary passes under real rung names, so free mock passes could promote a cheap rung for real work. They now go to the same `outcomes.jsonl` marked `"simulated": true`; the policy never routes on them, and `ladder policy` lists them apart. Rows written before 0.2.0 have no marker and count as real.
- **`ladder clean` keeps the human queue.** 0.1.0's `clean` deleted `30-queries/needs-human.md`, where people write their decisions. It isn't tracked by git, so those decisions were lost for good. `clean` now leaves it alone.
- **Gate 1's evidence check catches made-up evidence.** A locator only had to start like one, so `x:1 this sentence is nowhere in the source` passed, and a one-letter quotation, or a phrase from the launch's own instructions, passed as a quotation. A locator must now match in full (a URL, `path#Lnn` or `path:nn`); anything else is a quotation of at least 8 characters that must occur in the instance text. A record about a different instance from the one dispatched fails too.
- **Verifiers judge the task the generator was given.** Gate 2 saw only the record, and gate 3 the launch's question, so neither could tell whether the record answered its task. Both now get the prompt as the generator saw it. A thin-lane gate 2 has no repo, so it is no longer asked whether a cited path exists, and an honest locator it couldn't open no longer fails the generator.
- **Work nobody could judge goes to a human, not up the ladder.** With no admissible verifier, a dead verifier surface, a gate 3 refusal or a verdict outside the schema, 0.1.0 filed the work as a quality failure of the generator and retried it a rung up: the generator was charged and re-dispatched for something no verifier had judged. It is now filed as `unverified`, kept out of the pass rate, not retried, and sent to `needs-human.md`, which names the class. `ladder policy` counts transport failures, deferrals and unverified work separately; it had counted deferrals as transport.
- **Work never goes to a dead or verifier-only rung.** When the floor tier's surface was dead, 0.1.0 dispatched there anyway, and `--dispatch copilot` made a verifier-only router generate. An escalation under a `--dispatch` override could climb onto another surface's rung, and the override itself could name a surface the probe had found dead. A probe that found nothing live was read as no probe at all, so work went everywhere. The run now leaves such work unfinished and says why in the run record, and `ladder plan` prints the refusal instead of crashing.
- **`--cap` holds.** Retries after a first batch could run past the cap: five instances that failed every attempt under `--cap 8` made 10 dispatches. Each batch is now sized by what the cap has left, and a stopped run keeps the unfinished work it had already recorded.
- **Every dispatch is saved, and its spend recorded.** Two instances alike in their first 60 characters, or a deferred re-dispatch, overwrote each other's file in `10-returns`, and verifier returns were never saved. Each dispatch now gets its own file, verifiers' included. A failed `claude -p` dispatch dropped the cost the CLI reported. A null token count crashed the run when kirocc sent it, and was filed as a transport failure when `claude -p` did.
- **One bad surface no longer stops `ladder probe`.** A reply of the wrong shape from `claude -p`, copilot or kirocc crashed the probe and lost every other surface's result. Each probe now checks what it reads.
- **Broken launches are reported.** `ladder lint` skipped a launch it couldn't parse, so a broken workspace looked clean, and `ladder lint <name>` and `ladder run <name>` ended in a traceback for a missing or unparseable launch. Each now prints one line and exits 2, and `ladder lint <name>` reports validation errors as findings.
- **Launch values are read as written.** A misspelt `optimise` value silently became `usd`, which on kirocc scores every rung at zero; it is now a validation error. An instance that started or ended with a dash lost it.
- **`ladder review` reads only run records.** It also fed the meta-review `40-runs/README.md` and its own previous output.

### Security
- **Nothing is written or removed outside the workspace.** A folder in the workspace that was a link to somewhere else was followed: `ladder init` wrote its starter files there, a run its returns, records and outcomes, and `ladder clean` would have deleted there. Each now checks that the folder resolves inside the workspace, a run before it dispatches anything, and the command refuses with one line and exit 2.
- **The copilot probe runs with the dispatcher's guards.** `ladder probe` ran copilot with `--allow-all-tools` and none of the dispatcher's denials (no shell, no writes, no remote export), in the current folder, with stdin open. Probe and dispatcher now share one flag list, and the probe runs in an empty folder. Every probe closes its stdin.
- **Signed releases.** From 0.2.0, publishing a release builds the wheel, the sdist and `SHA256SUMS` from the tag, only for a commit on `main`, signs their build provenance with GitHub artifact attestations and attaches them to the release. After a maintainer approves the `pypi` environment, the same wheel and sdist go to PyPI through Trusted Publishing, with no stored token. `SECURITY.md` ("Verifying what you install") gives the commands that check a file before you install it. v0.1.0 has no signed files.
- **A threat model in `SECURITY.md`.** The repo under work is trusted: its own Claude Code hooks and opencode plugins run whatever tools ladder denies. `claude-cli` rungs can reach the web, so a prompt injection in the repo could send its contents out; that limit is known and not yet fixed.

## [0.1.0] - 2026-11-26

The first public release: run recurring LLM work on the cheapest model tier that still passes an external gate, and let the run history decide which model that is. It ran from a clone, with no package or build step.

### Added
- **Lane before tier.** A tier is a (surface, model) pair. In ladder's measurements the same model cost about 250 times more through `claude -p` (about 22,800 tokens of harness per call) than through a plain HTTP endpoint (about 91 tokens).
- **A cross-family verifier gate.** Every return is judged outside the model that produced it, cheapest stage first: a free script check, then a cheap verifier from a different model family, then a peer-or-stronger judge from a different family.
- **An empirical learning loop.** Each capability starts at a pessimistic floor. 15% of dispatches trial the cheapest undecided rung. Promotion needs 12 trials above the bar; demotion does not.
- **Failure classes that keep the numbers honest.** Transport failures and low-confidence deferrals stay out of the pass rate, so an outage never pushes routing up the ladder.
- **Commands:** `probe`, `tiers`, `launches`, `lint`, `plan`, `run` (the mock dispatch is free), `policy`, `review` and `clean`.
- Python 3.11 or later and the standard library only. The 79 tests run in under a tenth of a second, with no network and no tokens.

[Unreleased]: https://github.com/RavenRepo/ladder/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/RavenRepo/ladder/releases/tag/v0.2.0
[0.1.0]: https://github.com/RavenRepo/ladder/releases/tag/v0.1.0
