"""ladder — run capabilities across model tiers, cheapest rung that holds up.

Every command that can spend money says so before it does, and the default
dispatcher is the mock, which spends nothing. Run `ladder run --dispatch mock`
before any real run: a broken launch caught by fake agents costs nothing and a
broken launch caught by real ones costs whatever real ones cost.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import random
import sys

from . import VERSION
from . import policy as policy_mod
from . import substrate as substrate_mod
from . import tiers as tiers_mod
from . import workspace as workspace_mod
from .gate import CHECKABLE, JUDGMENT, ModelVerifier
from .launch import LaunchError, load_launch, list_launches
from .lint import lint, lint_all
from .run import RUN_ID, Stop, execute

# Commands that need no workspace. Every other one refuses to run outside one
# rather than create its folders in whatever folder it was started from.
NO_WORKSPACE = ("init", "tiers")

GREEN, RED, DIM, BOLD, OFF = "\033[32m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"


def _c(text: str, colour: str) -> str:
    return f"{colour}{text}{OFF}" if sys.stdout.isatty() else text


# --- init -----------------------------------------------------------------

def cmd_init(args) -> int:
    """Create a workspace from the starter files. Never overwrites a file."""
    try:
        created, skipped = workspace_mod.init(args.dir)
    except OSError as exc:
        print(f"ladder init: {exc}", file=sys.stderr)
        return 2
    for name in created:
        print(f"created {name}")
    for name in skipped:
        print(f"skipped {name} (already there)")
    where = pathlib.Path(args.dir).expanduser().resolve()
    print(f"\nworkspace: {where}. cd into it, or pass --root to any command.")
    return 0


# --- probe ----------------------------------------------------------------

def cmd_probe(args) -> int:
    """Measure what is reachable. A catalog is a claim; this is the capability.

    It spends: every probe makes a real model call on its surface.
    """
    # The writer checks too, but only after every probe has spent: a linked
    # health file has to be refused before the first one.
    workspace_mod.ensure_file_inside(
        workspace_mod.root() / "20-graph" / "substrate.json")
    surfaces = substrate_mod.probe_all(include_dead=not args.fast)
    substrate_mod.write_health(surfaces)

    print(f"{BOLD}surface        lane   status     latency  detail{OFF}"
          if sys.stdout.isatty() else
          "surface        lane   status     latency  detail")
    for surface in surfaces:
        mark = _c("live", GREEN) if surface.available else _c("dead", RED)
        latency = f"{surface.latency_ms}ms" if surface.latency_ms else "-"
        print(f"{surface.name:<14} {surface.lane:<6} {mark:<18} {latency:>7}  "
              f"{surface.detail}")

    alive = [s for s in surfaces if s.available]
    print()
    if not alive:
        print(_c("nothing is reachable. No run can be dispatched.", RED))
        return 1
    print(f"{len(alive)}/{len(surfaces)} surfaces live. "
          f"Health written to 20-graph/substrate.json")
    return 0


# --- ladder ---------------------------------------------------------------

def cmd_tiers(args) -> int:
    """Print the ladder as the policy sees it, under the weights you pass."""
    weights = _weights(args)
    live = substrate_mod.available()
    for lane in ("thin", "thick"):
        print(f"\n{BOLD}{lane} lane{OFF}" if sys.stdout.isatty() else f"\n{lane} lane")
        print(f"  {'rung':<20} {'family':<8} {'rank':<5} {'usd':>8} "
              f"{'tok_in':>8} {'sec':>6}  {'billing':<12} surface")
        # climb_order() is the ROUTABLE ladder and excludes verifier-only rungs.
        # They are printed after it rather than hidden: a rung the gate depends
        # on, whose surface the probe reports live, must not be invisible to the
        # operator reading the ladder to work out what the gate will do.
        routable = tiers_mod.climb_order(lane, weights=weights)
        held_back = [t for t in tiers_mod.in_lane(lane) if t.verifier_only]
        for tier in routable + held_back:
            # No health record is unknown; a recorded empty set is nothing live.
            state = "" if live is None or tier.surface in live else _c("  (surface dead)", RED)
            if tier.verifier_only:
                state += _c("  (verifier only — never routed work)", DIM)
            print(f"  {tier.name:<20} {tier.family:<8} {tier.rank:<5} "
                  f"{tier.cost.usd:>8.4f} {tier.cost.tokens_in:>8,} "
                  f"{tier.cost.seconds:>6.2f}  {tier.billing:<12} "
                  f"{tier.surface}{state}")
    print(f"\n{DIM}cheapest first under the weights given. "
          f"Escalation climbs strictly in capability.{OFF}"
          if sys.stdout.isatty() else "")
    return 0


# --- policy ---------------------------------------------------------------

def cmd_policy(args) -> int:
    """What the system currently believes about each capability, and apart
    from it, what mock runs recorded."""
    rows = policy_mod.report()
    if not rows:
        print("no outcomes recorded yet. Run something first.")
        return 0
    for row in rows:
        print(f"\n{BOLD}{row['capability']}{OFF}" if sys.stdout.isatty()
              else f"\n{row['capability']}")
        for heading, cells in (
                (None, row["tiers"]),
                ("  simulated by mock runs; routing never reads these:",
                 row["simulated"])):
            if heading and cells:
                print(heading)
            for cell in cells:
                bar = "decided" if cell["decided"] else \
                      f"{cell['trials']}/{policy_mod.MIN_SAMPLES}"
                verdict = ""
                if cell["decided"]:
                    verdict = (_c("above bar", GREEN)
                               if cell["rate"] >= policy_mod.PROMOTE_AT
                               else _c("below bar", RED))
                excluded = ", ".join(f"{cell[kind]} {kind}"
                                     for kind in ("transport", "deferred", "unverified")
                                     if cell[kind])
                excluded = f"  ({excluded}, excluded)" if excluded else ""
                print(f"  {cell['tier']:<16} {cell['rate']:>6.0%} over "
                      f"{cell['trials']:>3} trials  {bar:<9} {verdict}{excluded}")
        if row["split"]:
            print(_c(f"  ! {row['split']['finding']}", RED))
    return 0


# --- launches -------------------------------------------------------------

def cmd_launches(args) -> int:
    launches = list_launches()
    if not launches:
        print('no launches in 00-launches/. See "Writing a launch" in README.md')
        return 0
    for launch in launches:
        print(f"{launch.name:<24} {launch.capability:<22} "
              f"lane={launch.lane:<6} floor={launch.floor_tier:<14} "
              f"{len(launch.instances)} instances")
    return 0


def cmd_lint(args) -> int:
    """Check launches against the gate that will actually judge their output.

    The cheapest check here. Run it after editing any launch: a launch that
    asks for evidence its own gate rejects costs a whole run to discover.
    """
    # Unvalidated: a launch that parses but would not run is what lint reports.
    results = ({args.launch: lint(load_launch(args.launch, validate=False))}
               if args.launch else lint_all())
    if not results:
        print("no launches to lint.")
        return 0
    bad = 0
    for name, findings in results.items():
        if not findings:
            print(f"{_c('ok  ', GREEN)} {name}")
            continue
        bad += 1
        print(f"{_c('warn', RED)} {name}")
        for finding in findings:
            print(f"       - {finding}")
    return 1 if bad else 0


def cmd_plan(args) -> int:
    """What a run would dispatch, without dispatching it. Spends nothing."""
    launch = load_launch(args.launch)
    health = substrate_mod.read_health()
    live = substrate_mod.available(health=health)
    live = None if live is None else set(live)
    outcomes = policy_mod.load()
    rng = random.Random(0)
    print(f"{launch.name}: {launch.capability} · {len(launch.instances)} instances")
    print(f"lane={launch.lane} floor={launch.floor_tier} "
          f"risk={launch.risk_class} gate={launch.gate}")
    if launch.risk_class == "irreversible":
        print(_c("exploration disabled: irreversible work never trials a cheaper rung.",
                 DIM if sys.stdout.isatty() else ""))
    if health.get("corrupt"):
        print(substrate_mod.UNREADABLE)
    decision = policy_mod.choose(
        launch.capability, lane=launch.lane, floor_tier=launch.floor_tier,
        outcomes=outcomes, weights=launch.weights, rng=rng, available=live,
        explore=launch.risk_class != "irreversible")
    if decision.tier is None:
        print(f"\nwould dispatch nothing: {decision.why}")
        return 1
    print(f"\nwould dispatch at: {BOLD}{decision.tier}{OFF} — {decision.why}"
          if sys.stdout.isatty() else
          f"\nwould dispatch at: {decision.tier} — {decision.why}")
    upward = tiers_mod.escalation_path(decision.tier, weights=launch.weights,
                                       available=live)
    if upward:
        path = " -> ".join(t.name for t in upward)
    elif tiers_mod.escalation_path(decision.tier):
        # Every stronger rung is on a dead surface, so a run's retry stays put.
        path = f"(no live rung above it; a retry re-runs {decision.tier})"
    else:
        path = "(top of ladder)"
    print(f"escalation path:   {path}")
    if launch.gate in ("checkable", "full"):
        print(f"gate 2 verifier:   {ModelVerifier(CHECKABLE, available=live).pick(decision.tier)}")
        if launch.gate == "full":
            print(f"gate 3 verifier:   {ModelVerifier(JUDGMENT, available=live).pick(decision.tier)}")
    return 0


def cmd_run(args) -> int:
    launch = load_launch(args.launch)
    gate = args.gate or launch.gate
    if launch.risk_class == "irreversible" and gate != "full":
        # The launch file is validated to declare gate: full; --gate is the
        # only way below it, and irreversible work never gets the cheap half.
        print(f"ladder run: {launch.name} is irreversible and runs only at "
              f"gate full, not --gate {gate}", file=sys.stderr)
        return 2
    dispatcher = args.dispatch
    if dispatcher != "mock":
        live = set(substrate_mod.available() or ())
        if not live:
            print(_c("no live surface at all. Run `ladder probe` first.", RED))
            return 1
        # A live surface somewhere is not the same as a live surface in THIS
        # launch's lane. Checking only the former dispatches a thin-lane launch
        # into a dead proxy and files every 502 as a transport failure — a
        # whole sweep spent discovering something the probe already knew.
        in_lane = [t for t in tiers_mod.in_lane(launch.lane) if t.surface in live]
        if not in_lane:
            dead = sorted({t.surface for t in tiers_mod.in_lane(launch.lane)})
            print(_c(f"no live surface in the {launch.lane!r} lane "
                     f"(needs one of: {', '.join(dead)}).", RED))
            print("Run `ladder probe` to recheck, or `--dispatch mock` to "
                  "exercise the pipeline for free.")
            return 1
    kwargs = {}
    if dispatcher == "mock":
        kwargs = {"seed": args.seed or 0, "defect_rate": 0.25}
    result = execute(
        name=launch.name, capability=launch.capability, lane=launch.lane,
        floor_tier=launch.floor_tier,
        # All of them, even under --cap, so the run reports what it never
        # reached as unfinished rather than "work list exhausted".
        instances=launch.instances,
        prompt_for=launch.prompt_for,
        skill=_read("SKILL.md"), constraints=_read("CONSTRAINTS.md"),
        schema_block=launch.return_schema,
        stop=Stop(max_dispatches=(launch.max_dispatches if args.cap is None
                                  else args.cap),
                  max_seconds=launch.max_seconds,
                  max_attempts=launch.max_attempts),
        dispatcher_name=None if dispatcher == "auto" else dispatcher,
        gate_level=gate,
        weights=launch.weights, seed=args.seed,
        dispatcher_kwargs=kwargs,
        risk_class=launch.risk_class,
    )
    print(f"\n{result.run_id}")
    print(f"  dispatched {result.dispatched} · passed {result.passed} · "
          f"quality-failed {result.quality_failed} · malformed {result.malformed} · "
          f"transport {result.transport_failed} · unverified {result.unverified}")
    print(f"  explored cheaper {result.explored} · escalated to human {result.escalated}")
    print(f"  charged ${result.cost_usd:.4f} · subscription quota "
          f"${result.quota_usd:.4f} at API-equivalent price · "
          f"{result.tokens_in:,} input tokens · {result.seconds:.1f}s")
    print(f"  stopped: {result.stopped_because}")
    for note in result.notes:
        print(f"  note: {note}")
    # A path that opens from the current folder, wherever --root or
    # LADDER_HOME put the workspace: relative inside it, absolute outside.
    record = workspace_mod.root() / "40-runs" / f"{result.run_id}.md"
    here = pathlib.Path.cwd()
    print(f"  record: {record.relative_to(here) if record.is_relative_to(here) else record}")
    return 0


def cmd_clean(args) -> int:
    """Delete generated run artifacts, keeping every README.

    The logic lives in `workspace.py`; this prints the result.
    """
    removed = workspace_mod.clean()
    if not removed:
        print("nothing to clean.")
        return 0
    for item in removed:
        print(f"removed {item}")
    print(f"\n{len(removed)} generated artifacts removed. "
          f"Outcome history is now empty — the policy has forgotten everything.")
    return 0


def cmd_review(args) -> int:
    """Assemble the weekly meta-review prompt. It proposes a diff; you apply it."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.days)
    # Run records only: the glob also caught 40-runs/README.md and this
    # command's own previous output, which it then fed back in.
    runs = workspace_mod.root() / "40-runs"
    records = sorted(path for path in runs.glob("*.md")
                     if RUN_ID.fullmatch(path.stem))
    recent = [p for p in records
              if dt.datetime.fromtimestamp(p.stat().st_mtime, dt.timezone.utc) >= cutoff]
    template = _read("templates/meta-review.md")
    body = [template, "\n---\n\n# RUN RECORDS\n"]
    for path in recent:
        body.append(f"\n## {path.name}\n\n```\n{path.read_text()}\n```\n")
    body.append("\n# CURRENT POLICY STATE\n\n```json\n"
                + json.dumps(policy_mod.report(), indent=2) + "\n```\n")
    out = pathlib.Path(args.out) if args.out else runs / "meta-review-prompt.md"
    if not args.out:
        # The default is a workspace file; an explicit --out is the user's own
        # export and goes wherever they say.
        workspace_mod.ensure_file_inside(out)
    out.write_text("".join(body))
    print(f"{len(recent)} run records over {args.days} days -> {out}")
    print("Feed it to a fresh-context agent. It returns a DIFF. You apply it.")
    return 0


def _read(relative: str) -> str:
    path = workspace_mod.root() / relative
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _positive_int(text: str) -> int:
    """`--cap`: 0 or less was read as no cap at all."""
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, not {value}")
    return value


def _weights(args) -> dict:
    return {"w_usd": args.w_usd, "w_tokens": args.w_tokens, "w_seconds": args.w_seconds}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ladder", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"ladder {VERSION}")
    parser.add_argument("--root", metavar="DIR",
                        help="the workspace (default: a clone's own folder, "
                             "else LADDER_HOME, else the current folder)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="create a workspace from the starter files "
                                    "(never overwrites one)")
    p.add_argument("dir")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("probe", help="measure which surfaces are reachable "
                                     "(SPENDS: a real model call on each surface)")
    p.add_argument("--fast", action="store_true",
                   help="skip the codex exec, pi and omp probes, whatever the "
                        "last probe found")
    p.set_defaults(fn=cmd_probe)

    p = sub.add_parser("tiers", help="print the ladder under given cost weights")
    p.add_argument("--w-usd", type=float, default=1.0)
    p.add_argument("--w-tokens", type=float, default=0.0)
    p.add_argument("--w-seconds", type=float, default=0.0)
    p.set_defaults(fn=cmd_tiers)

    sub.add_parser("policy", help="what the system believes about each capability"
                   ).set_defaults(fn=cmd_policy)
    sub.add_parser("launches", help="list launches").set_defaults(fn=cmd_launches)

    p = sub.add_parser("lint", help="check launches against the gate (cheapest check)")
    p.add_argument("launch", nargs="?")
    p.set_defaults(fn=cmd_lint)

    p = sub.add_parser("plan", help="what a run would dispatch, without dispatching")
    p.add_argument("launch")
    p.set_defaults(fn=cmd_plan)

    p = sub.add_parser("run", help="run a launch")
    p.add_argument("launch")
    p.add_argument("--dispatch", default="mock",
                   # Surfaces that may generate. copilot and agy are verifier-only.
                   choices=["mock", "auto", "kirocc", "claude-cli", "opencode"],
                   help="mock (default, free) | auto (by tier) | a specific surface")
    p.add_argument("--gate", choices=["script", "checkable", "full"],
                   help="override the launch's gate level")
    p.add_argument("--cap", type=_positive_int,
                   help="hard cap on generation dispatches (verifier calls "
                        "are not counted)")
    p.add_argument("--seed", type=int)
    p.set_defaults(fn=cmd_run)

    sub.add_parser(
        "clean",
        help="delete generated run artifacts (keeps every README and "
             "30-queries/needs-human.md)"
    ).set_defaults(fn=cmd_clean)

    p = sub.add_parser("review", help="build the weekly meta-review prompt")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--out")
    p.set_defaults(fn=cmd_review)

    args = parser.parse_args(argv)
    if args.root:
        workspace_mod.set_root(args.root)
    root = workspace_mod.root()
    if args.command not in NO_WORKSPACE and not (root / "00-launches").is_dir():
        print(f'ladder: not a ladder workspace: {root}; '
              f'run "ladder init <dir>" or pass --root', file=sys.stderr)
        return 2
    try:
        return args.fn(args)
    except (LaunchError, workspace_mod.OutsideWorkspace) as exc:
        print(f"ladder {args.command}: {exc}", file=sys.stderr)
        return 2
