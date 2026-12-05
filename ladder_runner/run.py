"""The loop: select, dispatch, gate, escalate, record, stop.

The stop condition is written before the prompt, in counts rather than
adjectives, because a setup that knows how to start and not how to finish is a
runaway process rather than a loop.

Everything that spends a dispatch lands in the run record, including malformed
replies which are neither retried nor escalated. A run record showing a clean
stop while dispatches went unaccounted for is worse than no record at all, and
`40-runs/` is what the weekly meta-review reads, beside the policy state.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import itertools
import json
import pathlib
import random
import re
import traceback

from . import dispatch as dispatch_mod
from . import policy as policy_mod
from . import workspace
from .gate import CHECKABLE, JUDGMENT, ModelVerifier, NullVerifier, escalate, run_gate
from .policy import Outcome
from .substrate import available as live_surfaces
from .tiers import BY_NAME, escalation_path


@dataclasses.dataclass
class Stop:
    """The ending, written first."""

    max_dispatches: int = 60      # generation only; verifier calls are not counted
    max_seconds: float = 1800.0
    max_attempts: int = 2          # per instance, per the article's retry cap
    verified_target: int | None = None


@dataclasses.dataclass
class RunResult:
    run_id: str
    dispatched: int = 0
    passed: int = 0
    quality_failed: int = 0
    transport_failed: int = 0
    malformed: int = 0
    unverified: int = 0            # no verifier could judge it: to a human
    escalated: int = 0
    cost_usd: float = 0.0          # dollars actually charged
    # API-equivalent price of subscription quota spent. Kept apart from
    # `cost_usd` because adding them reports charges that never happened.
    quota_usd: float = 0.0
    tokens_in: int = 0
    seconds: float = 0.0
    stopped_because: str = ""
    unfinished: list[str] = dataclasses.field(default_factory=list)
    explored: int = 0
    deferred: int = 0
    # Anything the counts above cannot say, printed in the run record.
    notes: list[str] = dataclasses.field(default_factory=list)


def _run_id(name: str) -> str:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{name}"


def _new_run(name: str) -> tuple[str, pathlib.Path]:
    """A run id no other run has, and its returns folder, created exclusively.

    The id is stamped to the second, so two runs of one launch in the same
    second shared it, and the second's returns and run record overwrote the
    first's. Whichever run creates the folder first keeps the stamp; the next
    gets `-2`, and so on.
    """
    stamp = _run_id(name)
    returns = workspace.root() / "10-returns"
    returns.mkdir(parents=True, exist_ok=True)
    for number in itertools.count(1):
        run_id = stamp if number == 1 else f"{stamp}-{number}"
        try:
            (returns / run_id).mkdir()
        except FileExistsError:
            continue
        return run_id, returns / run_id


# What `_run_id` produces. 40-runs/ also holds its README and the meta-review
# prompt, and neither is a run record.
RUN_ID = re.compile(r"\d{8}T\d{6}Z-.+")


def execute(*, name: str, capability: str, lane: str, floor_tier: str,
            instances: list[str], prompt_for, skill: str, constraints: str,
            schema_block: str, stop: Stop | None = None,
            dispatcher_name: str | None = None, gate_level: str = "script",
            weights: dict | None = None, seed: int | None = None,
            dispatcher_kwargs: dict | None = None,
            risk_class: str = "reversible") -> RunResult:
    """Run one capability across a set of instances.

    `gate_level` is `script` (gate 1 only, no verifier calls), `checkable`
    (gates 1-2), or `full` (gates 1-3). Default is `script` so that a first
    run of anything spends only on generation, within what `stop` allows
    (retries included), and makes no verifier calls — find the broken launch
    before paying to verify its output.

    An `irreversible` `risk_class` never explores a cheaper rung: an experiment
    you cannot undo is not controlled. It runs only at gate `full`, and
    anything less is refused here, before a dispatcher is built or a file is
    written: the CLI's own check does not cover a caller of this function.
    """
    if risk_class == "irreversible" and gate_level != "full":
        raise ValueError(f"{name} is irreversible and runs only at gate full, "
                         f"not gate {gate_level}")
    # Checked before anything is dispatched, so a linked folder, outcomes log
    # or human queue cannot cost a run's spend before its first write is
    # refused.
    for folder in ("10-returns", "20-graph", "30-queries", "40-runs"):
        workspace.ensure_inside(workspace.root() / folder)
    for relative in ("20-graph/outcomes.jsonl", "30-queries/needs-human.md"):
        workspace.ensure_file_inside(workspace.root() / relative)
    stop = stop or Stop()
    weights = weights or {}
    rng = random.Random(seed)
    started = dt.datetime.now(dt.timezone.utc)
    run_id, saved_to = _new_run(name)
    result = RunResult(run_id=run_id)

    live = live_surfaces()
    surfaces = None if live is None else set(live)
    if dispatcher_name == "mock":
        surfaces = None                     # the mock has no surface to be live
    generate_on = _generation_surfaces(surfaces, dispatcher_name)

    checkable = NullVerifier(CHECKABLE)
    judgment = NullVerifier(JUDGMENT)
    if dispatcher_name == "mock":
        # A mock run spends nothing, so it may not start a paid verifier at any
        # gate level, and its record must not read as verified work.
        result.notes.append("mock dispatch: gates 2 and 3 skipped, so nothing "
                            "in this run was checked by a verifier")
    else:
        if gate_level in ("checkable", "full"):
            checkable = ModelVerifier(CHECKABLE, available=surfaces)
        if gate_level == "full":
            judgment = ModelVerifier(JUDGMENT, available=surfaces)

    outcomes = policy_mod.load()
    verdicts_for_queue = []
    numbers = itertools.count(1)      # names each file in 10-returns/<run-id>/
    pending = [(instance, 1, None, None) for instance in instances]

    try:
        while pending:
            if result.dispatched >= stop.max_dispatches:
                result.stopped_because = f"dispatch cap {stop.max_dispatches} reached"
                result.unfinished += [i for i, *_ in pending]
                break
            elapsed = (dt.datetime.now(dt.timezone.utc) - started).total_seconds()
            if elapsed >= stop.max_seconds:
                result.stopped_because = f"wall clock cap {stop.max_seconds:.0f}s reached"
                result.unfinished += [i for i, *_ in pending]
                break

            # Sized by what the cap has left, not by the cap: a full-size batch
            # of retries after a first batch ran straight past it.
            room = stop.max_dispatches - result.dispatched
            batch, pending = pending[:room], pending[room:]
            works = []
            for instance, attempt, forced_tier, reason in batch:
                refusal = None
                if forced_tier:
                    tier, exploring = forced_tier, False
                else:
                    decision = policy_mod.choose(
                        capability, lane=lane, floor_tier=floor_tier,
                        outcomes=outcomes, weights=weights, rng=rng,
                        available=generate_on,
                        explore=risk_class != "irreversible")
                    tier, exploring = decision.tier, decision.exploring
                    refusal = None if tier else decision.why
                if tier and dispatcher_name not in (None, "mock") \
                        and BY_NAME[tier].surface != dispatcher_name:
                    # An escalation can climb onto another surface's rung. The
                    # override's dispatcher would be handed that rung's model id,
                    # so the climb is refused rather than sent somewhere wrong.
                    refusal = (f"{tier} runs on {BY_NAME[tier].surface}, not on "
                               f"the --dispatch override {dispatcher_name}")
                if refusal:
                    result.unfinished.append(instance)
                    _note(result, f"not dispatched: {refusal}")
                    continue
                work = dispatch_mod.Work(
                    capability=capability, instance=instance, tier=tier,
                    prompt=prompt_for(instance), attempt=attempt,
                    failure_reason=reason, exploring=exploring)
                works.append(work)

            # One dispatcher per surface in the batch: a batch may mix rungs
            # when exploration fires, and kirocc and claude-cli are not
            # interchangeable transports.
            by_surface: dict[str, list] = {}
            for work in works:
                surface = dispatcher_name or BY_NAME[work.tier].surface
                prompt = dispatch_mod.build_prompt(
                    work, skill=skill, constraints=constraints,
                    schema_block=schema_block, lane=lane,
                    # The mock stands in for the rung's real surface, so it
                    # gets the prompt that surface would get.
                    surface=(BY_NAME[work.tier].surface
                             if surface == "mock" else surface))
                by_surface.setdefault(surface, []).append((work, prompt))

            returns = []
            for surface, items in by_surface.items():
                dispatcher = dispatch_mod.get(surface, **(dispatcher_kwargs or {}))
                returns.extend(dispatcher.run(items))

            for ret in returns:
                _save_return(saved_to, ret, next(numbers), "generator")
                _note_caveat(result, ret)

            for ret in returns:
                result.dispatched += 1
                _charge(result, ret)
                result.tokens_in += ret.tokens_in
                if ret.work.exploring:
                    result.explored += 1

                # Verifiers see the task exactly as the generator saw it.
                verdict = run_gate(ret, checkable=checkable, judgment=judgment,
                                   constraints=constraints,
                                   task=prompt_for(ret.work.instance),
                                   source_text=ret.work.instance)
                # Verifier calls spend too (invariant 6), and with gate 3 now
                # reachable in the thick lane they can be most of a run's bill.
                for verifier in (checkable, judgment):
                    for spent in getattr(verifier, "drain", list)():
                        _charge(result, spent)
                        result.tokens_in += spent.tokens_in
                        _save_return(saved_to, spent, next(numbers),
                                     "verifier")
                        _note_caveat(result, spent)
                outcome = Outcome(
                    capability=capability, tier=ret.work.tier,
                    verdict=("pass" if verdict.ok else verdict.failure_class),
                    gate_stage=verdict.stage, reason=verdict.reason_text,
                    cost_usd=ret.cost_usd, seconds=ret.seconds,
                    run_id=run_id, instance=ret.work.instance,
                    simulated=dispatcher_name == "mock")
                policy_mod.record(outcome)
                outcomes.append(outcome)

                if verdict.ok:
                    result.passed += 1
                    continue

                klass = verdict.failure_class
                if klass == "deferred":
                    # Escalate on the agent's own uncertainty. Costs a rung,
                    # not a retry cap: the first attempt was not wrong, it was
                    # honest, and spending its retry budget on that would make
                    # honesty expensive.
                    upward = escalation_path(ret.work.tier, weights=weights,
                                             available=surfaces)
                    if upward:
                        result.deferred += 1
                        pending.append((ret.work.instance, ret.work.attempt,
                                        upward[0].name, verdict.reason_text))
                    else:
                        # Top of the ladder and still unsure: a person decides.
                        verdicts_for_queue.append(verdict)
                    continue

                if klass == "transport":
                    result.transport_failed += 1
                    if ret.work.attempt < stop.max_attempts:
                        # Retried CLEAN. There is nothing to correct, and
                        # telling an agent its last attempt timed out is noise
                        # that can only make the next answer worse.
                        pending.append((ret.work.instance, ret.work.attempt + 1,
                                        None, None))
                    else:
                        result.unfinished.append(ret.work.instance)
                    continue

                if klass == "unverified":
                    # Nothing on the ladder could judge the record. Retrying the
                    # generator changes nothing, so a person decides.
                    result.unverified += 1
                    verdicts_for_queue.append(verdict)
                    continue

                if klass == "malformed":
                    # Not retried, not escalated — but recorded, because it
                    # spent a dispatch and the meta-review must be able to see
                    # that it did.
                    result.malformed += 1
                    continue

                result.quality_failed += 1
                if ret.work.attempt < stop.max_attempts and verdict.retryable:
                    # Retried WITH the reason, one rung up. Passing the reason
                    # back is what turns a retry into a correction; climbing is
                    # what stops it being the same coin flipped twice.
                    upward = escalation_path(ret.work.tier, weights=weights,
                                             available=surfaces)
                    next_tier = upward[0].name if upward else ret.work.tier
                    pending.append((ret.work.instance, ret.work.attempt + 1,
                                    next_tier, verdict.reason_text))
                else:
                    verdicts_for_queue.append(verdict)

            if stop.verified_target and result.passed >= stop.verified_target:
                result.stopped_because = f"reached {stop.verified_target} verified"
                result.unfinished += [i for i, *_ in pending]
                break

        if not result.stopped_because:
            result.stopped_because = "work list exhausted"

    except Exception:                                        # noqa: BLE001
        # A crashed run still spent money and may already have recorded
        # outcomes. Write the record, then re-raise.
        result.stopped_because = f"crashed: {traceback.format_exc(limit=3)}"
        result.escalated = escalate(verdicts_for_queue, run_id)
        result.seconds = (dt.datetime.now(dt.timezone.utc) - started).total_seconds()
        write_record(result, capability=capability, lane=lane,
                     floor_tier=floor_tier, gate_level=gate_level)
        raise

    result.escalated = escalate(verdicts_for_queue, run_id)
    result.seconds = (dt.datetime.now(dt.timezone.utc) - started).total_seconds()
    write_record(result, capability=capability, lane=lane,
                 floor_tier=floor_tier, gate_level=gate_level)
    return result


def _generation_surfaces(surfaces: set[str] | None,
                         dispatcher_name: str | None) -> set[str] | None:
    """Where work may be GENERATED, given a `--dispatch` override.

    An override to a real surface narrows generation to that surface: with
    opencode rungs in the thick lane, `--dispatch claude-cli` would otherwise
    hand `claude -p` an opencode model id and file the refusal as transport.
    It narrows; it does not revive. An override to a surface the probe found
    dead leaves nothing to generate on, and only unknown health (None) lets
    the override stand alone. Verifiers are not narrowed — that would take
    away the cross-family check.
    """
    if dispatcher_name in (None, "mock"):
        return surfaces
    if surfaces is None:
        return {dispatcher_name}
    return surfaces & {dispatcher_name}


def _note(result: RunResult, text: str) -> None:
    """Add a note to the run record once, however many dispatches it covers."""
    if text not in result.notes:
        result.notes.append(text)


def _note_caveat(result: RunResult, ret) -> None:
    """A return that succeeded but could not report everything says so in its
    error field: spend unknown, or the answering model unknown and its family
    unchecked. That belongs in the run record, not only in 10-returns/."""
    if ret.ok and ret.error:
        _note(result, f"{ret.work.tier}: {ret.error}")


def _charge(result: RunResult, ret) -> None:
    """File a return's spend under the currency its rung is actually billed in.

    Every subscription surface reports an API-equivalent price, and summing it
    under "metered" would put dollars in the run record that no account was
    ever charged.
    """
    if BY_NAME[ret.work.tier].billing == "subscription":
        result.quota_usd += ret.cost_usd
    else:
        result.cost_usd += ret.cost_usd


def _save_return(directory: pathlib.Path, ret, number: int, role: str) -> None:
    """One file per dispatch, generator or verifier.

    Named by a counter and the tier as well as the instance: named by instance
    and attempt alone, a deferred re-dispatch (which keeps its attempt number)
    and two instances alike in their first 60 characters overwrote each other.
    """
    slug = "".join(c if c.isalnum() or c in "-_" else "-"
                   for c in ret.work.instance)[:60]
    name = f"{number:03d}-{role}-{ret.work.tier}-{slug}-a{ret.work.attempt}.json"
    path = directory / name
    workspace.ensure_file_inside(path)
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "role": role,
        "capability": ret.work.capability,
        "instance": ret.work.instance,
        "tier": ret.work.tier,
        "model": ret.model,
        "attempt": ret.work.attempt,
        "ok": ret.ok,
        "error": ret.error,
        "seconds": round(ret.seconds, 2),
        "cost_usd": ret.cost_usd,
        "tokens_in": ret.tokens_in,
        "record": ret.record,
        "raw": ret.raw[:4000],
    }, indent=2) + "\n")


def write_record(result: RunResult, *, capability: str, lane: str,
                 floor_tier: str, gate_level: str) -> pathlib.Path:
    """`40-runs/<run-id>.md` — the audit trail, and with the policy state what
    the meta-review reads."""
    runs = workspace.root() / "40-runs"
    path = runs / f"{result.run_id}.md"
    workspace.ensure_file_inside(path)
    runs.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# {result.run_id}",
        "",
        f"- capability: `{capability}`",
        f"- lane: `{lane}` · floor tier: `{floor_tier}` · gate: `{gate_level}`",
        f"- stopped because: {result.stopped_because}",
        f"- wall clock: {result.seconds:.1f}s",
        "",
        "## Dispatches",
        "",
        "| outcome | count |",
        "|---|---|",
        f"| passed | {result.passed} |",
        f"| quality failed | {result.quality_failed} |",
        f"| transport failed | {result.transport_failed} |",
        f"| malformed | {result.malformed} |",
        f"| unverified, sent to a human | {result.unverified} |",
        f"| **total dispatched** | **{result.dispatched}** |",
        f"| of which exploring one rung cheaper | {result.explored} |",
        f"| escalated on the agent's own low confidence | {result.deferred} |",
        "",
        "## Cost",
        "",
        f"- metered: ${result.cost_usd:.4f}",
        f"- subscription quota, at API-equivalent price: ${result.quota_usd:.4f}",
        f"- input tokens: {result.tokens_in:,}",
        "",
        f"## Escalated to needs-human.md: {result.escalated}",
        "",
    ]
    if result.notes:
        lines += ["## Notes", ""]
        lines += [f"- {note}" for note in result.notes]
        lines.append("")
    if result.unfinished:
        lines += ["## Unfinished", ""]
        lines += [f"- {item}" for item in result.unfinished]
        lines.append("")
    path.write_text("\n".join(lines))
    return path
