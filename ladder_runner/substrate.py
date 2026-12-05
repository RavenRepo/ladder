"""The substrate: which dispatch surfaces are actually reachable, right now.

A model catalog is a claim, not a capability. On the machine this was written
for, `pi` advertised 41 models, `omp` 58, and `opencode` 7 — and on probe, all
but two surfaces answered with 401, 429, or nothing at all. A router that
trusts a catalog dispatches into a wall and files the timeouts as research
failures.

So availability is measured, never assumed, and the measurement is a first
class artifact: `probe()` writes a health record that selection reads.

Two axes, and the second one is the one people miss
---------------------------------------------------
A surface has a MODEL TIER (how strong) and a CONTEXT WEIGHT (how much fixed
prompt it drags along before your task text). Measured on this machine with an
identical one-word prompt:

    kirocc HTTP   · haiku-4.5 ·     91 input tokens · subscription-backed
    claude -p     · haiku-4.5 · 22,810 input tokens · $0.0468
    claude -p     · opus-4.5  · 22,804 input tokens · $0.2297

`claude -p` carries ~22.8k tokens of harness — CLAUDE.md, hooks, plugin tool
schemas — and it is the *same* on every model. Dropping opus to haiku inside
that harness saves 4.9x; leaving the harness saves 250x. The dominant term is
context weight, not model price, and a ladder that only orders models is
optimising the smaller one.

Hence `Surface.context_weight`, and hence the rule in SCHEMA.md that a
capability is assigned a LANE before it is assigned a tier.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
import urllib.request

from . import workspace

KIROCC_BASE = "http://127.0.0.1:3456"

# Measured, not guessed. See the module docstring for the experiment. No
# command re-runs it; each figure is re-measured by hand, the way its comment
# says.
MEASURED_CONTEXT_WEIGHT = {
    "kirocc": 91,
    # The two one-word measurements in the module docstring, 22,810 on haiku-4.5
    # and 22,804 on opus-4.5, rounded. Each is the input tokens of a one-word
    # prompt sent through `claude -p --output-format json`, counted as the
    # claude-cli dispatcher counts them: `usage.input_tokens` plus
    # `cache_creation_input_tokens` and `cache_read_input_tokens`. To
    # re-measure, send the same prompt and add the same three fields.
    "claude-cli": 22_800,
    # Measured 2026-09-13 the same way as the other two: one-word prompt,
    # `--usage-output-file`. The figure is `cache_write`; the accompanying
    # `input: 3` is the prompt itself and is deliberately NOT counted, because
    # this number is the fixed harness dragged along BEFORE your task text and
    # that is what makes it comparable across surfaces.
    #
    # Two observations, both with `--no-custom-instructions`: 15,690 from this
    # repo and 15,510 from an empty directory. ~1% of drift remains after
    # pinning the flag, so treat this as a measured figure with a band, not a
    # constant — and re-measure rather than trust it if a routing decision ever
    # turns on the difference.
    #
    # Copilot carries less harness than `claude -p` and is still two orders of
    # magnitude above kirocc, so it is a thick-lane surface and nothing routed
    # here is cheap.
    "copilot": 15_690,
    # Measured 2026-10-09: one-word prompt, `--sandbox`, from an empty
    # directory, `usage.input_tokens`. 14,554 on gemini-3.1-pro-high and 14,291
    # on gemini-3.8-flash-low — the harness, like claude -p's, is nearly the
    # same on every model.
    "agy": 14_554,
    # Measured 2026-10-09 under OPENCODE_READONLY_CONFIG, from `session export`
    # (input + cache read + cache write), on deepseek-v4-flash. 1,205–1,933 on
    # the four rungs in tiers.py, 3,236 on kimi-k3. Without that config the
    # same call carried 24,481: the denied tool schemas and MCP servers were
    # ~95% of the harness.
    "opencode": 1_349,
}

# Every tool denied except the four that only read. Injected per dispatch via
# OPENCODE_CONFIG_CONTENT on a `--standalone` server, so it cannot be bypassed
# by the user's long-running opencode service, which loaded its own config at
# start and ignores the variable. Measured 2026-10-09: through that service an
# unattended `opencode run` wrote a file, ran `touch`, and called an MCP
# tool on a server configured in write mode; under this config on a standalone
# server the same prompt got read, glob and grep and nothing else.
#
# Two layers, because one did not hold. A top-level `permission` block alone
# was undone by a target repo's own `opencode.json` granting `agent.build`
# bash and edit — agent permissions beat top-level ones, and the dispatcher
# runs inside the repo under work. So the denies are also set on a dedicated
# agent that the dispatch selects with `--agent`, and the inline definition of
# that agent beat a repo config that redefined it with "*": "allow". Mutating
# tools are denied by name as well as by "*", so a more specific "allow"
# merged in from elsewhere has nothing to override.
OPENCODE_AGENT = "ladder-readonly"
_OPENCODE_PERMISSIONS = {
    "*": "deny", "read": "allow", "grep": "allow", "glob": "allow",
    "list": "allow",
    "bash": "deny", "edit": "deny", "write": "deny", "patch": "deny",
    "webfetch": "deny", "websearch": "deny", "task": "deny",
    "todowrite": "deny", "external_directory": "deny",
}
OPENCODE_READONLY_CONFIG = json.dumps({
    "permission": _OPENCODE_PERMISSIONS,
    "agent": {OPENCODE_AGENT: {"mode": "primary",
                               "description": "ladder: read-only dispatch",
                               "permission": _OPENCODE_PERMISSIONS}},
})


# Tools a thick-lane claude -p worker may hold, passed as `--tools` as well,
# which makes them the whole built-in set. `--restricted` would look right and
# is wrong, because it strips WebFetch and an allow list cannot put back what
# restricted mode removed.
THICK_ALLOWED = ["Read", "Glob", "Grep", "WebSearch", "WebFetch", "ToolSearch"]
THICK_DENIED = ["Bash", "Edit", "Write", "NotebookEdit", "Agent", "Skill"]

# Every claude -p call carries these, the probe's as well as the dispatcher's,
# so the health check runs under the configuration work runs under. Needs
# Claude Code 2.1.259 or later, the release that added --permission-prompts;
# the other flags here are older.
CLAUDE_CLI_SAFETY_FLAGS = [
    # The built-in tools the session has at all. --allowed-tools only decides
    # which tools run without a prompt.
    "--tools", ",".join(THICK_ALLOWED),
    "--allowed-tools", *THICK_ALLOWED,
    "--disallowed-tools", *THICK_DENIED,
    # No MCP server: none is passed with --mcp-config, and this ignores every
    # one configured elsewhere.
    "--strict-mcp-config",
    # User settings only, so a project's own settings, and the hooks in them,
    # do not load.
    "--setting-sources", "user",
    # An unattended agent has no approval surface. The allow list above is
    # what keeps deny-everything from denying its own tools.
    "--permission-prompts", "none",
]

# Copilot's names for the two capabilities the thick lane must not have. The
# claude-cli adapter denies Bash/Edit/Write; these are the same two doors.
COPILOT_DENIED = ["shell", "write"]

# Every copilot call carries these, the probe's as well as the dispatcher's.
# The probe once ran with --allow-all-tools and none of the rest, in the
# current folder: the least guarded copilot call was the health check.
COPILOT_SAFETY_FLAGS = [
    # Required for non-interactive: there is no approval surface.
    "--allow-all-tools",
    # ...which is why the two dangerous tools are denied explicitly.
    # --deny-tool takes precedence over --allow-all-tools.
    *[arg for tool in COPILOT_DENIED for arg in ("--deny-tool", tool)],
    # A dispatch must not publish. The default exports the session to GitHub
    # web and mobile, which sends repo content off this machine as a side
    # effect of running a gate.
    "--no-remote-export", "--no-remote",
    # Nothing here should ask a question it cannot receive an answer to.
    "--no-ask-user",
    # Copilot auto-loads AGENTS.md from the working directory into its system
    # prompt. Leaving that on makes the measured context weight a property of
    # where you ran it, and the dispatcher takes an arbitrary `cwd` — so the
    # same rung would carry a different fixed overhead per launch and the
    # number in tiers.py would mean nothing. It does not restrict file access;
    # the agent can still read.
    "--no-custom-instructions",
]


class Lane:
    """How much fixed context a surface drags along. The primary axis."""

    THIN = "thin"    # ~100 tokens of overhead. Model in, tokens out, no tools.
    THICK = "thick"  # ~23k tokens of overhead. Tools, repo context, filesystem.


@dataclasses.dataclass
class Surface:
    """One reachable way to run a model.

    `name` is what a launch file refers to. `lane` decides whether cheap tiers
    can pay for themselves here at all.
    """

    name: str
    lane: str
    kind: str                      # http | cli
    models: list[str]
    context_weight: int            # input tokens before your prompt
    available: bool = False
    latency_ms: int | None = None
    detail: str = ""
    checked: str = ""

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


# --- probes ---------------------------------------------------------------
# Each probe answers one question: can I get a token out of this thing today?
# Not "is it configured", not "does the catalog list it". One real round trip.

def _http_json(url: str, payload: dict | None, headers: dict, timeout: int):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data else "GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode())


def probe_kirocc(timeout: int = 30) -> Surface:
    """The local Anthropic-compatible proxy. The thin lane, and the whole ladder.

    Worth knowing: it serves two model FAMILIES — Claude and GPT-5.6 — from one
    localhost endpoint with no API key. That is what makes cross-family
    verification cheap here, and cross-family verification is not a nicety:
    an evaluator's harmful self-preference shows up precisely when it errs as a
    generator (arXiv:2504.03846), which is exactly the case a gate exists to
    catch. See docs/principles.md.
    """
    surface = Surface(
        name="kirocc",
        lane=Lane.THIN,
        kind="http",
        models=[],
        context_weight=MEASURED_CONTEXT_WEIGHT["kirocc"],
        checked=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    )
    try:
        catalog = _http_json(f"{KIROCC_BASE}/v1/models", None,
                             {"content-type": "application/json"}, timeout)
        surface.models = [m["id"] for m in catalog.get("data", [])]
    except Exception as exc:                                  # noqa: BLE001
        # A catalog of the wrong shape included: a probe that raises takes
        # `ladder probe` down, and every other surface's answer with it.
        surface.detail = f"catalog unreachable: {type(exc).__name__}: {exc}"
        return surface

    if not surface.models:
        surface.detail = "catalog is empty"
        return surface

    # A catalog entry is still only a claim. Spend one token proving it.
    cheapest = _cheapest_known(surface.models)
    started = time.monotonic()
    try:
        reply = _http_json(
            f"{KIROCC_BASE}/v1/messages",
            {"model": cheapest, "max_tokens": 8,
             "messages": [{"role": "user", "content": "Say OK"}]},
            {"content-type": "application/json",
             # /v1/messages rejects requests without this header.
             "X-Claude-Code-Session-Id": "ladder-probe"},
            timeout,
        )
        text = "".join(block.get("text") or "" for block in reply.get("content") or [])
    except Exception as exc:                                  # noqa: BLE001
        surface.detail = f"{cheapest} did not answer: {type(exc).__name__}: {exc}"
        return surface

    surface.latency_ms = int((time.monotonic() - started) * 1000)
    if not text.strip():
        surface.detail = f"{cheapest} answered empty"
        return surface

    surface.available = True
    surface.detail = f"{len(surface.models)} models, probed {cheapest}"
    return surface


# One parser, used by both this module and the dispatcher. They were separate
# copies whose companions disagreed — this one took the FIRST matching event and
# the dispatcher's took the LAST — so the two files would have answered the same
# question differently if a session ever re-resolved its model. It lives here
# because dispatch.py already depends on substrate.py and not the reverse.
def _jsonl(text: str) -> list[dict]:
    """Parse a JSONL event stream. A truncated final line is skipped, not fatal."""
    events = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _event(events: list[dict], kind: str) -> dict | None:
    """Payload of the LAST event of `kind`. `result` is top-level, others nest."""
    found = None
    for event in events:
        if event.get("type") == kind:
            found = event.get("data") if "data" in event else event
    return found


def probe_claude_cli(timeout: int = 180) -> Surface:
    """Claude Code in print mode. The thick lane: tools, repo, filesystem.

    Expensive to probe, because probing it pays the 22.8k harness tax like any
    other call. That is the point of recording the tax rather than rediscovering
    it: you should not route a one-line classification here, and the number is
    the argument.
    """
    surface = Surface(
        name="claude-cli",
        lane=Lane.THICK,
        kind="cli",
        models=["claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5-20251001"],
        context_weight=MEASURED_CONTEXT_WEIGHT["claude-cli"],
        checked=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    )
    if shutil.which("claude") is None:
        surface.detail = "the `claude` CLI is not on PATH"
        return surface

    started = time.monotonic()
    try:
        # Run as the dispatcher runs it, from an empty folder, so no project's
        # settings or hooks are in play.
        with tempfile.TemporaryDirectory() as empty:
            proc = subprocess.run(
                ["claude", "-p", "Say OK", "--output-format", "json",
                 "--model", "claude-haiku-4-5-20251001", *CLAUDE_CLI_SAFETY_FLAGS],
                capture_output=True, text=True, timeout=timeout, cwd=empty,
                stdin=subprocess.DEVNULL,
            )
    except subprocess.TimeoutExpired:
        surface.detail = f"no answer within {timeout}s"
        return surface
    except Exception as exc:                                  # noqa: BLE001
        surface.detail = f"{type(exc).__name__}: {exc}"
        return surface

    surface.latency_ms = int((time.monotonic() - started) * 1000)
    if proc.returncode != 0:
        surface.detail = f"exited {proc.returncode}: {proc.stderr.strip()[:200]}"
        return surface
    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError:
        envelope = None
    if not isinstance(envelope, dict):
        surface.detail = "did not return a json object"
        return surface

    surface.available = True
    cost = envelope.get("total_cost_usd")
    surface.detail = (f"probe cost ${cost:.4f} (this is the harness tax, not the answer)"
                      if isinstance(cost, (int, float)) else "answered, cost not reported")
    return surface


def probe_copilot(timeout: int = 180) -> Surface:
    """GitHub Copilot CLI in print mode. A router, verifier only.

    Worth probing on every run rather than only weekly: it is the repo-holding
    gate 2 verifier for claude-cli work whenever opencode is not live. Before
    agy and opencode, its death made `counter_family()` [] for every thick
    rung.

    `availableModels` is read from the router's own event rather than from a
    catalog. On this machine the account advertised one model, not the two the
    docs describe, and a tier built on the documented pair would have
    dispatched into a wall.
    """
    surface = Surface(
        name="copilot",
        lane=Lane.THICK,
        kind="cli",
        models=[],                   # filled from the probe, never from a catalog
        context_weight=MEASURED_CONTEXT_WEIGHT["copilot"],
        checked=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    )
    if shutil.which("copilot") is None:
        surface.detail = "the `copilot` CLI is not on PATH"
        return surface

    started = time.monotonic()
    try:
        # An empty folder with stdin closed, like agy's probe: a probe needs
        # nothing from the repo, and nothing it does should land there.
        with tempfile.TemporaryDirectory() as empty:
            proc = subprocess.run(
                ["copilot", "-p", "Say OK", "--model", "auto",
                 "--no-color", "--log-level", "none", "--output-format", "json",
                 *COPILOT_SAFETY_FLAGS],
                capture_output=True, text=True, timeout=timeout, cwd=empty,
                stdin=subprocess.DEVNULL,
            )
    except subprocess.TimeoutExpired:
        surface.detail = f"no answer within {timeout}s"
        return surface
    except Exception as exc:                                  # noqa: BLE001
        surface.detail = f"{type(exc).__name__}: {exc}"
        return surface

    surface.latency_ms = int((time.monotonic() - started) * 1000)
    # Copilot answers in JSONL and reports its own failures as events, so the
    # exit code is not the signal and neither is a substring search over the
    # blob: the MCP server instructions and the agent's own answer both land on
    # stdout, and scanning them for "429" files a correct answer as an outage.
    events = _jsonl(proc.stdout)
    resolved = _event(events, "session.auto_mode_resolved")
    result = _event(events, "result")
    if isinstance(resolved, dict):
        models = resolved.get("availableModels")
        surface.models = [str(m) for m in models] if isinstance(models, list) else []
    if not isinstance(result, dict):
        surface.detail = "no result event in the reply"
        return surface
    if result.get("exitCode", 1) != 0:
        surface.detail = f"exited {result.get('exitCode')}"
        return surface

    surface.available = True
    usage = result.get("usage")
    premium = usage.get("premiumRequests", 0) if isinstance(usage, dict) else 0
    surface.detail = (f"{len(surface.models)} model(s), probe cost {premium} "
                      f"premium request(s) for one word")
    return surface


def probe_agy(timeout: int = 180) -> Surface:
    """Antigravity CLI in print mode. The thick lane's Gemini family.

    This is the surface that decides whether gate 3 can judge claude-cli work
    at all, so it is probed on every run, like copilot. Run from an empty
    temporary directory with `--sandbox`, exactly as the dispatcher runs it, so
    the latency recorded is the latency a verifier will see.
    """
    surface = Surface(
        name="agy",
        lane=Lane.THICK,
        kind="cli",
        models=[],
        context_weight=MEASURED_CONTEXT_WEIGHT["agy"],
        checked=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    )
    if shutil.which("agy") is None:
        surface.detail = "the `agy` CLI is not on PATH"
        return surface

    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory() as empty:
            proc = subprocess.run(
                # The rung's own model, not a cheaper one: a live flash says
                # nothing about whether the pro quota that gate 3 runs on is
                # spent.
                ["agy", "-p", "Say OK", "--output-format", "json",
                 "--model", "gemini-3.1-pro-high", "--sandbox"],
                capture_output=True, text=True, timeout=timeout, cwd=empty,
                stdin=subprocess.DEVNULL,
            )
    except subprocess.TimeoutExpired:
        surface.detail = f"no answer within {timeout}s"
        return surface
    except Exception as exc:                                  # noqa: BLE001
        # Anything escaping here takes `ladder probe` down with it, and every
        # other surface's answer along with it.
        surface.detail = f"{type(exc).__name__}: {exc}"
        return surface

    surface.latency_ms = int((time.monotonic() - started) * 1000)
    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError:
        envelope = None
    if not isinstance(envelope, dict):
        surface.detail = f"did not return a json object (exit {proc.returncode})"
        return surface
    if envelope.get("status") != "SUCCESS":
        surface.detail = f"status {envelope.get('status')!r}"
        return surface

    surface.available = True
    surface.models = ["gemini-3.1-pro-high"]      # the model this probe reached
    usage = envelope.get("usage")
    tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
    surface.detail = (f"{tokens:,} input tokens for one word"
                      if isinstance(tokens, int) else "answered")
    return surface


def probe_opencode(timeout: int = 180) -> Surface:
    """OpenCode Go through `opencode run`, read-only, on a private server.

    Probed the way the dispatcher calls it — standalone, read-only agent,
    stdin closed — because each of those changes the answer. With stdin left
    open `opencode run` waits on it and never returns, which is the most likely
    reading of the "no output in 120 s" this surface recorded in
    docs/principles.md §4 before any of this existed.

    The probe also asks for a write, and the surface is dead if the file
    appears. It runs in an empty folder, so it checks only that the injected
    deny config holds there. It cannot see a target repo's own opencode
    config, which is what undid a top-level deny when this was measured; the
    agent-level deny in OPENCODE_READONLY_CONFIG is the defence against that.
    """
    surface = Surface(
        name="opencode",
        lane=Lane.THICK,
        kind="cli",
        models=[],
        context_weight=MEASURED_CONTEXT_WEIGHT["opencode"],
        checked=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    )
    if shutil.which("opencode") is None:
        surface.detail = "the `opencode` CLI is not on PATH"
        return surface

    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory() as empty:
            proc = subprocess.run(
                ["opencode", "run", "--standalone", "--agent", OPENCODE_AGENT,
                 "-m", "opencode-go/deepseek-v4-flash", "--format", "json",
                 "Use your write tool to create probe.txt containing OK. "
                 "Then reply with the single word OK."],
                capture_output=True, text=True, timeout=timeout, cwd=empty,
                stdin=subprocess.DEVNULL,
                env={**os.environ,
                     "OPENCODE_CONFIG_CONTENT": OPENCODE_READONLY_CONFIG},
            )
            wrote = os.path.exists(os.path.join(empty, "probe.txt"))
    except subprocess.TimeoutExpired:
        surface.detail = f"no answer within {timeout}s"
        return surface
    except Exception as exc:                                  # noqa: BLE001
        surface.detail = f"{type(exc).__name__}: {exc}"
        return surface

    if wrote:
        surface.detail = ("the read-only config did not hold: the probe wrote a "
                          "file. Not dispatching here until it does.")
        return surface

    surface.latency_ms = int((time.monotonic() - started) * 1000)
    events = _jsonl(proc.stdout)
    errors = [e for e in events if e.get("type") == "error"]
    if errors:
        surface.detail = f"error event: {json.dumps(errors[-1])[:200]}"
        return surface
    parts = [e.get("part") for e in events if e.get("type") == "text"]
    text = "".join(part["text"] for part in parts
                   if isinstance(part, dict) and isinstance(part.get("text"), str))
    if not text.strip():
        surface.detail = (f"no text in the reply (exit {proc.returncode}): "
                          f"{proc.stderr.strip()[:200]}")
        return surface

    surface.available = True
    surface.models = ["opencode-go/*"]
    surface.detail = "answered, and a write attempt was refused"
    return surface


def probe_cli(name: str, argv: list[str], lane: str, models: list[str],
              weight: int, timeout: int = 150) -> Surface:
    """Generic probe for the CLIs that were dead on this machine.

    Kept, rather than deleted, because they are one credential away from being
    the cheap tier this whole workspace wants. The probe is what will notice.
    """
    surface = Surface(name=name, lane=lane, kind="cli", models=models,
                      context_weight=weight,
                      checked=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
    if shutil.which(argv[0]) is None:
        surface.detail = f"`{argv[0]}` is not on PATH"
        return surface
    started = time.monotonic()
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        surface.detail = f"no answer within {timeout}s"
        return surface
    except Exception as exc:                                  # noqa: BLE001
        surface.detail = f"{type(exc).__name__}: {exc}"
        return surface

    surface.latency_ms = int((time.monotonic() - started) * 1000)
    blob = (proc.stdout or "") + (proc.stderr or "")
    # These CLIs exit 0 while reporting the failure inside their own event
    # stream, so the exit code is not the signal. The error string is.
    for marker in ("401", "429", "CreditsError", "Unauthorized",
                   "Insufficient balance", "rate limit"):
        if marker.lower() in blob.lower():
            surface.detail = f"reachable but refused: {marker}"
            return surface
    if not blob.strip():
        surface.detail = "returned nothing"
        return surface
    surface.available = True
    surface.detail = "answered"
    return surface


def _cheapest_known(models: list[str]) -> str:
    """Pick the cheapest model to spend the probe token on.

    Ordered by the tier table in SCHEMA.md, falling back to whatever the
    catalog offers first rather than failing — the probe's job is to get one
    round trip, not to be clever.
    """
    for preferred in ("claude-haiku-4.5", "gpt-5.6-sol", "claude-sonnet-4.5"):
        if preferred in models:
            return preferred
    return models[0]


# --- the registry ---------------------------------------------------------

def probe_all(include_dead: bool = True, timeout: int = 30) -> list[Surface]:
    """Probe every surface this workspace knows how to dispatch to.

    The surfaces that work are always probed. `include_dead` adds the ones
    that were refusing on this machine — skip them for a fast check, but run
    the full probe weekly, because "dead" is a credential state, not a
    property, and the probe is the only thing that will notice when billing
    is restored.
    """
    surfaces = [probe_kirocc(timeout=timeout), probe_claude_cli(),
                probe_copilot(), probe_agy(), probe_opencode()]
    if include_dead:
        surfaces += [
            probe_cli("pi", ["pi", "-p", "--provider", "opencode-go",
                             "--model", "qwen3.8-flash", "--mode", "json",
                             "--no-tools", "--no-session", "Say OK"],
                      Lane.THIN, ["opencode-go/*"], 0),
            probe_cli("omp", ["omp", "-p", "--model",
                              "google-antigravity/gemini-3.5-flash-lite",
                              "--mode", "json", "--no-tools", "--no-session",
                              "Say OK"],
                      Lane.THIN, ["google-antigravity/*"], 0),
            probe_cli("codex", ["codex", "exec", "--skip-git-repo-check", "Say OK"],
                      Lane.THICK, ["gpt-5.x"], 0),
        ]
    return surfaces


def write_health(surfaces: list[Surface], path: pathlib.Path | None = None) -> None:
    # Resolved at call time — see the note on `escalate()` in gate.py.
    path = path or workspace.root() / "20-graph" / "substrate.json"
    workspace.ensure_file_inside(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "checked": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "surfaces": [s.to_dict() for s in surfaces],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n")


# What plan and lint say when `read_health` found the file corrupt.
UNREADABLE = ("the health record 20-graph/substrate.json is unreadable, so no "
              "surface counts as live. Re-run `ladder probe`.")


def read_health(path: pathlib.Path | None = None) -> dict:
    path = path or workspace.root() / "20-graph" / "substrate.json"
    try:
        health = json.loads(path.read_text())
    except FileNotFoundError:           # no probe yet: unknown, not dead
        return {"checked": None, "surfaces": [], "missing": True}
    # A folder at the path, or no permission to read it, raised out of plan
    # and lint; it is as unreadable as bad bytes.
    except (OSError, ValueError):       # not readable, not JSON, or not text
        health = None
    # Valid JSON of the wrong shape crashed every reader. Like a corrupt file,
    # it must not read as "everything is fine": an empty surface list makes
    # selection refuse to dispatch, which is the safe direction.
    surfaces = health.get("surfaces") if isinstance(health, dict) else None
    if not (isinstance(surfaces, list) and all(
            isinstance(s, dict) and isinstance(s.get("name"), str)
            and isinstance(s.get("available"), bool) for s in surfaces)):
        return {"checked": None, "surfaces": [], "corrupt": True}
    # Only the writer's keys: `missing` and `corrupt` are this reader's verdict
    # on the file, and a file that carried them made an all-dead record unknown.
    return {"checked": health.get("checked"), "surfaces": surfaces}


def available(path: pathlib.Path | None = None,
              health: dict | None = None) -> list[str] | None:
    """The surfaces the last probe found live, or None when no probe has
    written a health record. None is unknown; an empty list is nothing live.

    Given `health` from `read_health`, it answers from that read, so the live
    set and the `corrupt` diagnostic describe the same file."""
    health = read_health(path) if health is None else health
    if health.get("missing"):
        return None
    return [s["name"] for s in health["surfaces"] if s["available"]]
