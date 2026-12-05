# Security Policy

## Scope

ladder is a CLI orchestrator that dispatches prompts to external LLM APIs. It
does **not** store, log, or transmit API keys or credentials itself -- it relies
on the external surfaces (HTTP endpoints, CLI harnesses) that you configure to
handle authentication.

Security concerns most likely to be in scope:

- Command injection via crafted prompt or gate output
- Unexpected subprocess behavior in CLI-harness (thick-lane) surfaces
- File-system path traversal in log or artifact handling

## Threat model

- **The target repo is trusted.** Thick-lane CLIs run inside the repo under
  work. Its own opencode plugins still run, whatever tools ladder denies the
  model. Point ladder only at repos you trust.
- **`claude-cli` gets a fixed tool set, and loads only your user settings.**
  `--tools` makes Read, Glob, Grep, WebSearch, WebFetch and ToolSearch the
  only built-in tools; `--strict-mcp-config`, with no `--mcp-config`, loads
  no MCP server; and `--setting-sources user` keeps the repo's project and
  local settings, and the hooks in them, from loading. Hooks in your own user
  settings still run. `ladder probe` runs `claude -p` with the same flags,
  from an empty folder. These flags need Claude Code 2.1.259 or later.
- **`claude-cli` can't run where a managed MCP config is deployed.** If an
  administrator has deployed a managed (enterprise) `managed-mcp.json` that
  Claude Code can read, `--strict-mcp-config` makes Claude Code exit at
  startup
  ([Claude Code docs](https://code.claude.com/docs/en/managed-mcp)).
  On such a machine `ladder probe` reports `claude-cli` dead, and no
  `claude-cli` rung runs.
- **`claude-cli` rungs can reach the web.** They have WebSearch and WebFetch
  allowed, so a prompt injection in the repo could make one send repo contents
  out. This is a known limit, and its fix is being decided.
- **The workspace is yours alone.** ladder refuses to write through a link,
  or to a path that resolves outside the workspace, but it checks just before
  each write rather than in the same step. Someone who can write to your
  workspace could swap a link in between, and could change its records in
  any case. Don't share a workspace folder with users you don't trust.
- **copilot runs with every tool allowed but two.** It needs
  `--allow-all-tools` to run unattended. ladder denies its shell and write
  tools, and the denials take precedence. In ladder's current configuration
  copilot's built-in GitHub MCP server and any MCP server configured for it
  stay enabled. Copilot documents controls that turn them off
  (`--disable-builtin-mcps` and `--disable-mcp-server`), which ladder doesn't
  use yet
  ([Copilot CLI reference](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference)).
  It runs only as a gate 2 verifier, inside the repo under work.

## Reporting a Vulnerability

If you discover a security issue, please report it privately: open a
[private security advisory][advisory] on the GitHub repository. This keeps the
report confidential until a fix is released.

Please include:

- A description of the vulnerability and its potential impact
- Steps to reproduce, or a proof of concept if possible
- The version of ladder and Python you are using

We will acknowledge receipt within 72 hours and aim to release a fix or
mitigation within 14 days of confirmation.

## Supported Versions

Only the latest release on the default branch receives security fixes. There
are no long-term support branches at this time.

## Verifying what you install

ladder starts coding-agent CLIs inside the repos you point it at, so check
what you install:

- **Install `ravenrepo-ladder` from PyPI, or install from this repository by
  tag:** the `ladder` package on PyPI is a different project.
- **Install a release, not `main`:** `pipx install ravenrepo-ladder==0.2.0`,
  `pipx install git+https://github.com/RavenRepo/ladder.git@v0.2.0`, or
  `git clone --branch v0.2.0`. PyPI never lets a published file be replaced.
  Release tags can't be moved or deleted, and no branch can be created with a
  `v` name that would shadow one. Installing from git builds the package on
  your machine, which fetches the current `setuptools` from PyPI.
- **Better: install a verified wheel.** v0.1.0 has no signed files: it was
  released as source only. From 0.2.0 on, the release workflow builds the
  wheel, the sdist and a `SHA256SUMS` file from the tag (only for a commit
  already on `main`) and signs their build provenance, and the same run
  uploads the same wheel and sdist to PyPI, so a file from PyPI passes the
  same check. The commands below don't take that workflow's word for it. They
  check three things themselves and install only if all three hold:
  - the tagged commit is on `main`, so it went through review;
  - the file was built from exactly that commit;
  - `release.yml` signed it, for that tag, on a GitHub-hosted runner.

  ```sh
  v=<version>; f="ravenrepo_ladder-$v-py3-none-any.whl"
  sha=$(gh api "repos/RavenRepo/ladder/commits/v$v" --jq .sha) &&
    case "$(gh api "repos/RavenRepo/ladder/compare/$sha...main" --jq .status)" in
      ahead|identical) ;; *) echo "v$v is not on main" >&2; false ;; esac &&
    gh release download "v$v" --repo RavenRepo/ladder --pattern "$f" &&
    gh attestation verify "$f" --repo RavenRepo/ladder \
      --signer-workflow RavenRepo/ladder/.github/workflows/release.yml \
      --source-ref "refs/tags/v$v" --source-digest "$sha" --deny-self-hosted-runners &&
    pipx install "./$f"
  ```

  To check the wheel from PyPI instead, replace the `gh release download` line
  with `pip download --no-deps --only-binary=:all: "ravenrepo-ladder==$v" &&`.

  `SHA256SUMS` is attested the same way. Run the same commands with
  `f=SHA256SUMS`, replacing the `pipx install` line with
  `sha256sum -c --ignore-missing SHA256SUMS`, so the checksums of whichever
  files you downloaded are checked only once their own attestation has
  passed.

## Disclosure

We follow coordinated disclosure. Once a fix is available, we will publish a
description of the issue, credit the reporter (unless they prefer anonymity),
and tag a new release.

[advisory]: https://github.com/RavenRepo/ladder/security/advisories/new
