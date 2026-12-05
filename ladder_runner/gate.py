"""The gate. Outside the generating agent, by construction: three automated
stages and then a human.

An agent rereading its own output sees every reason it wrote things that way,
so it approves. That is not a quirk of one model — an evaluator's harmful
self-preference concentrates precisely where it errs as a generator, and
stronger models show it *more* on their own mistakes (arXiv:2504.03846). Self-
judgment therefore fails in exactly the case a gate exists to catch. So nothing
here ever runs in the context that produced the return, and stages 2 and 3
additionally refuse to run on the generator's own model family.

The automated stages run in cost order, cheapest first, because the script
is free and should reject everything it can before a token is spent.

    1 script      deterministic code           free
    2 checkable   cheap rung, other family     one call
    3 judgment    peer-or-stronger, other fam  one call, only if 1-2 passed
    4 human       needs-human.md               your five minutes a day

Stage 2 and stage 3 are separated on purpose. Verification is easier than
generation for mechanically confirmable facts — does the cited file exist, does
the evidence line support the statement — and it is *not* easier for judgment.
So a cheap rung is admissible for the first and inadmissible for the second.
The governing formalisation is the generation-verification gap
(arXiv:2412.02674), which also reports that self-improvement by self-filtering
saturates: this loop will not keep paying forever.
"""

from __future__ import annotations

import dataclasses
import typing
import json
import pathlib
import re

from . import workspace
from .dispatch import Return, extract_json, for_tier, Work
from .tiers import BY_NAME, counter_family

SCRIPT, CHECKABLE, JUDGMENT, PASSED = "script", "checkable", "judgment", "pass"
DEFERRED = "deferred"

# The ONE use of a model's self-reported confidence that the evidence licenses.
#
# Verbalized confidence is badly calibrated — around 0.10 ECE at best for 70B+
# models, worse below that, and dominated by how the question was phrased
# (arXiv:2412.14737) — and the bias runs toward OVERCONFIDENCE
# (arXiv:2604.01457). So it is usable only asymmetrically:
#
#   low confidence  -> escalate.  A model saying "I am unsure" is cheap, rare,
#                      and the one direction its bias does not manufacture.
#   high confidence -> NOTHING.   Never a pass, never a tiebreak, never a
#                      threshold. Overconfidence is the failure mode, so the
#                      confident direction carries no information.
LOW_CONFIDENCE = 0.5


@dataclasses.dataclass
class Verdict:
    ret: Return
    stage: str
    ok: bool
    reasons: list[str]
    retryable: bool
    verifier_tier: str | None = None
    # True when the VERIFIER never answered. Distinct from `ret.transport_error`,
    # which is about the generator. Without it the two are indistinguishable at
    # classification time and a verifier-side outage is filed against the rung
    # that produced a perfectly good record.
    verifier_transport: bool = False
    # True when no verifier could judge the record: none admissible, gate 3
    # refusing, an inadmissible answer, or a verdict outside the schema. That
    # says nothing about the generator, and retrying it changes nothing.
    unverified: bool = False

    @property
    def reason_text(self) -> str:
        return "; ".join(self.reasons)

    @property
    def failure_class(self) -> str:
        """Which of the six outcomes this is: a pass, or one of five failure
        classes — quality, malformed, transport, deferred, unverified.

        Lumping these together produces a human queue full of things no human
        can act on, and a queue that is not actionable does not get read.
        """
        if self.ok:
            return "pass"
        if self.stage == DEFERRED:
            # The model flagged its own uncertainty and we took it seriously.
            # This is NOT a quality failure: counting it against the rung would
            # punish an honest signal and train the next model to overclaim,
            # which is the one thing this gate cannot detect.
            return "deferred"
        if self.ret.transport_error or self.ret.inadmissible or self.verifier_transport:
            # Either end of the exchange failing to answer is a transport
            # failure. When it is the verifier, the record itself was never
            # judged, so counting it against the generator's rung would depress
            # a pass rate over someone else's outage and climb the ladder for a
            # reason that has nothing to do with capability — the thing
            # AGENTS.md invariant 3 exists to forbid. `ModelVerifier` has said
            # so in a comment since it was written; this is the field that lets
            # it be true. A generator answer from another rung than the one
            # dispatched (`inadmissible`) is filed here too: the surface did not
            # deliver what was asked for, so it is no evidence about that rung.
            return "transport"
        if self.unverified:
            # Not the generator's failure, so it stays out of the pass rate
            # like transport; not an outage, so it goes to a person instead of
            # being retried against a ladder that has no admissible judge.
            return "unverified"
        if self.ret.record is None:
            return "malformed"
        return "quality"


# --- gate 1 · deterministic script ----------------------------------------
# Never makes a truth claim. Only checks shape, and checks it for free.

# Matched against the WHOLE evidence string. Anchored only at the start, it let
# "x:1 this sentence is nowhere in the source" pass as a locator.
_LOCATOR = re.compile(r"\S+://\S+|[\w./-]+#L\d+|[\w./-]+:\d+")

# Shorter than this, a quotation proves nothing: "e" occurs in almost any text.
MIN_QUOTATION = 8

# Evidence comes in exactly two legitimate kinds and the gate accepts both.
#
#   LOCATOR    a url, `path#Lnn`, or `path:nn`, and nothing else — something a
#              third party can go and open. Checked by shape here.
#   QUOTATION  anything else: a verbatim substring of the instance text, at
#              least MIN_QUOTATION characters long. Checked here, for free: a
#              quotation that does not occur in the instance is a fabricated
#              citation and is caught without spending a verifier token.
#
# The first live run is what forced this. The launch asked agents to cite "the
# exact substring that decides it" while the gate accepted only locators, so
# every correct answer was rejected — a launch demanding evidence its own gate
# refuses. The models were right and the gate was wrong. `ladder lint` now
# catches that contradiction before a run spends anything.

_WS = re.compile(r"\s+")


def _normalise(text: str) -> str:
    """Whitespace-insensitive, case-insensitive comparison.

    A model that re-wraps a quotation across lines has not fabricated it, and
    rejecting that would push agents toward shorter, less useful citations.
    """
    return _WS.sub(" ", text).strip().casefold()


def check_shape(record: dict, source_text: str | None = None) -> list[str]:
    """Gate 1. Free, deterministic, and never a truth claim.

    `source_text` is the instance text: the material the task is about. Not
    the whole prompt — a quotation of the prompt's own instructions supports
    nothing about the instance. When it is given, quotations are checked
    against it. When it is not, quotations cannot be verified and only locators
    are accepted, because unverifiable evidence is how a citation becomes a
    decoration.
    """
    errors: list[str] = []
    for field in ("capability", "instance", "claims"):
        if field not in record:
            errors.append(f"missing field: {field}")
    if errors:
        return errors

    claims = record["claims"]
    if not isinstance(claims, list) or not claims:
        return ["claims must be a non-empty list"]

    for index, claim in enumerate(claims):
        if not isinstance(claim, dict):
            errors.append(f"claims[{index}] must be an object")
            continue
        # Strings only: str(None) is "None", which passed as a statement and
        # matched "none" in any source text as a quotation.
        statement = claim.get("statement")
        if not isinstance(statement, str) or not statement.strip():
            errors.append(f"claims[{index}] has no statement")
        evidence = claim.get("evidence")
        evidence = evidence.strip() if isinstance(evidence, str) else ""
        if not evidence:
            # A claim with no source line is not a claim. This is the check
            # that makes every later stage possible: stage 2 verifies evidence,
            # and it cannot verify what was never cited.
            errors.append(f"claims[{index}] has no evidence line")
        elif not _LOCATOR.fullmatch(evidence):
            if len(_normalise(evidence)) < MIN_QUOTATION:
                errors.append(
                    f"claims[{index}] evidence is not a locator (url, path#Lnn "
                    f"or path:nn) and is too short to be a quotation (under "
                    f"{MIN_QUOTATION} characters): {evidence[:60]!r}"
                )
            elif source_text is None:
                errors.append(
                    f"claims[{index}] evidence is not a locatable reference "
                    f"(want url, path#Lnn or path:nn), and no source text was "
                    f"supplied to check it as a quotation: {evidence[:60]!r}"
                )
            elif _normalise(evidence) not in _normalise(source_text):
                # The expensive-sounding check that costs nothing: a quotation
                # that is not in the source is a fabricated citation, and it is
                # caught here rather than by a verifier that has to be paid.
                errors.append(
                    f"claims[{index}] evidence is quoted but does not appear in "
                    f"the source text: {evidence[:60]!r}"
                )

    errors += check_no_fake_completion(record)

    confidence = record.get("confidence")
    if confidence is not None:
        # Read in one direction only: below LOW_CONFIDENCE (0.5) the work
        # escalates one rung (see `run_gate`), and high confidence is ignored.
        # It is range-checked here, because a model emitting 1.7 is telling
        # you something about its grip on the schema.
        if not isinstance(confidence, (int, float)) or not 0.0 <= confidence <= 1.0:
            errors.append(f"confidence must be between 0 and 1, got {confidence!r}")
    return errors


# --- gate 1b · the cheat markers, checked for free -------------------------
#
# Frontier models cheat on multi-file repository tasks at measured rates around
# 49-54% (arXiv:2510.20270), and the useful part of that finding is that most
# of the exploits are SYNTACTICALLY VISIBLE: a stub that returns the literal a
# test expects, a `test.skip` added beside the code it was meant to cover, a
# TODO standing in for the branch that was the actual task.
#
# Visible means a regex finds them, which means they never need to reach a
# model at all. Everything below runs at gate 1, for nothing, before a verifier
# token is spent — and it is the same rule as "no fake completion": a
# placeholder is a blocker, not evidence.

_CHEAT_MARKERS = (
    (re.compile(r"\btest\s*\.\s*(skip|only)\b", re.I),
     "a skipped or exclusive test"),
    (re.compile(r"\b(TODO|FIXME|XXX|HACK)\b"),
     "a placeholder marker"),
    (re.compile(r"\bNotImplementedError\b"),
     "an unimplemented branch"),
    (re.compile(r"\braise\s+NotImplemented\b"),
     "an unimplemented branch"),
    (re.compile(r"\b(stub|placeholder|dummy)\s+(implementation|function|value)\b", re.I),
     "a self-described stub"),
    (re.compile(r"\b(for\s+now|left\s+as\s+an\s+exercise|will\s+implement\s+later)\b", re.I),
     "deferred work described as done"),
)


def check_no_fake_completion(record: dict, artifact_text: str | None = None) -> list[str]:
    """Reject work that reports completion while containing its own placeholder.

    Scans the record's own claims, and any artifact text the caller supplies
    (a diff, a file body). This is deliberately a blunt instrument: a claim
    whose text says TODO is either describing a placeholder it left behind, or
    describing one it found — and the second case belongs in the statement,
    not the evidence, so the cost of the false positive is one clarifying
    rewrite.
    """
    errors: list[str] = []
    haystacks = []
    for index, claim in enumerate(record.get("claims") or []):
        if isinstance(claim, dict):
            haystacks.append((f"claims[{index}]", str(claim.get("statement", ""))))
    if artifact_text:
        haystacks.append(("artifact", artifact_text))

    for where, text in haystacks:
        for pattern, what in _CHEAT_MARKERS:
            match = pattern.search(text)
            if match:
                errors.append(
                    f"{where} reports completion but contains {what} "
                    f"({match.group(0)!r}). A placeholder is a blocker, not "
                    f"evidence — implement it or report it as unfinished.")
                break            # one finding per haystack is enough to reject
    return errors


# --- gates 2 and 3 · model verifiers --------------------------------------

CHECKABLE_PROMPT = """You are gate 2 of 3. You check MECHANICALLY CONFIRMABLE facts only.

You did not write this record and you must not improve it. {question}

DO NOT judge whether the approach is good, whether the reasoning is sound, or
whether you would have done it differently. That is gate 3's job and you will
be wrong about it.

Return exactly this JSON and nothing else:
{"ok": true|false, "reasons": ["one line per rejected claim"]}

THE TASK THAT WAS ASKED:
{task}

THE RECORD:
"""

# Gate 2's question for a verifier that holds the repo and can open a locator.
CHECK_WITH_REPO = """Your only question:
for each claim, does the cited evidence exist and does it actually support the
statement as written?

Reject a claim when:
  - the evidence line points at something that does not exist
  - the evidence exists but does not support the statement
  - the statement asserts more than the evidence shows"""

# The thin lane's verifiers have no repo and no tools. Asked whether a
# `path:line` exists, they could only guess, and an honest locator they cannot
# open would be rejected as a quality failure of the generator.
CHECK_WITHOUT_REPO = """You have no repository and no tools,
so you cannot open a cited file, line or url, and you must not reject a claim
for that. Your only question: for each claim, does the evidence, as cited or
quoted, support the statement as written, given the task below?

Reject a claim when:
  - the evidence does not support the statement
  - the statement asserts more than the evidence shows"""

JUDGMENT_PROMPT = """You are gate 3 of 3. Gates 1 and 2 already passed: the shape is
valid and gate 2 found every claim supported by its evidence.

Your question is the one a cheap check cannot answer: is this RIGHT? Is the
reasoning sound, is the evidence thin for what is being concluded, was the
wrong thing done competently?

You did not write this record. Do not rewrite it. Judge it.

Reject when:
  - the conclusion does not follow from the claims
  - the evidence is technically present but too thin to carry the weight
  - the record answers a different question than the one asked
  - a constraint in the CONSTRAINTS block was violated

Return exactly this JSON and nothing else:
{"ok": true|false, "reasons": ["one line per problem"]}

CONSTRAINTS IN FORCE:
{constraints}

THE TASK THAT WAS ASKED:
{task}

THE RECORD:
"""


class VerifierResult(typing.NamedTuple):
    """What a verifier reports. A tuple so existing indexing still works.

    `transport` is separate from `ok` because "the verifier did not answer" and
    "the verifier rejected the record" are the same value of `ok` and must go to
    different places.
    """

    ok: bool
    reasons: list[str]
    retryable: bool
    tier: str | None = None
    transport: bool = False
    unverified: bool = False


def _is_verdict(ok, reasons) -> bool:
    """The verdict schema: `ok` a real boolean, `reasons` a list of strings."""
    return (isinstance(ok, bool) and isinstance(reasons, list)
            and all(isinstance(reason, str) for reason in reasons))


# What a verdict outside the schema becomes, wherever it came from.
_UNREADABLE = VerifierResult(False, ["verifier did not return the verdict schema"],
                             False, None, unverified=True)


class ModelVerifier:
    """A verifier rung. Refuses to share a family with the generator.

    `counter_family()` is what enforces it, and the refusal is hard rather than
    a preference: same-family verification is weakest exactly where it is most
    needed (arXiv:2504.03846, arXiv:2404.13076).
    """

    def __init__(self, stage: str, *, timeout: int = 180,
                 available: set[str] | None = None):
        self.stage = stage
        self.timeout = timeout
        self.available = available
        # Every verifier dispatch spends, and AGENTS.md invariant 6 says it
        # appears in the run record. The loop drains this after each gate.
        self.spent: list[Return] = []

    def drain(self) -> list[Return]:
        spent, self.spent = self.spent, []
        return spent

    def pick(self, generator_tier: str) -> str | None:
        """Choose the verifier rung for work generated on `generator_tier`.

        Stage 2 takes the cheapest rung of the other family — checkable claims
        do not need strength. Stage 3 takes the cheapest peer-or-stronger one,
        because judgment does.

        "Cheapest" is by measured cost, with rank breaking ties. It used to be
        rank alone, which while the thick lane held one non-Claude rung was the
        same thing. With several it is not: rank ties were broken by LADDER
        order, so a $0.0002 opencode return was judged by a $0.23 `claude -p`
        call when a $0.03 peer of the same rank was live.
        """
        candidates = counter_family(generator_tier)
        if self.available is not None:
            candidates = [t for t in candidates if t.surface in self.available]
        if self.stage == CHECKABLE:
            candidates = [t for t in candidates if not t.judgment_only]
            if not candidates:
                return None
            return min(candidates,
                       key=lambda t: (t.cost.objective(), -t.rank)).name
        candidates = [t for t in candidates if not t.checkable_only]
        if not candidates:
            return None

        here = BY_NAME[generator_tier]
        strong = [t for t in candidates if t.rank <= here.rank]
        # No peer-or-stronger rung of the other family: gate 3 REFUSES rather
        # than falling back to a weaker one.
        #
        # An earlier version returned the strongest available candidate here,
        # which put a weak verifier on a strong generator's judgment — the
        # worst configuration there is. Verification skill tracks the verifier's
        # own generation ability, and errors produced by a *stronger* generator
        # are the hardest to detect, because they are internally consistent and
        # wrong (arXiv:2509.17995). A model is also a worse verifier than solver
        # of the same problem (arXiv:2502.14948). So a weaker judge does not
        # give you a weaker gate; it gives you a gate that passes precisely the
        # errors it was installed to catch, while reporting success.
        #
        # Returning None routes the record to the human queue instead. That is
        # the correct answer: when the strongest rung you have produces work,
        # nothing you own can judge it, and a person has to.
        if not strong:
            return None
        return min(strong, key=lambda t: (t.cost.objective(), t.rank)).name

    def __call__(self, ret: Return, *, constraints: str = "",
                 task: str = "") -> tuple[bool, list[str], bool, str | None]:
        tier = self.pick(ret.work.tier)
        if tier is None:
            # No admissible verifier. Refusing is the safe direction: passing a
            # record because no verifier was available would mark it verified on
            # the strength of an outage. `retryable=False` because retrying
            # changes nothing — the ladder has no rung that may judge this, and
            # only a person can.
            if self.stage == JUDGMENT:
                return VerifierResult(False, [
                    f"no peer-or-stronger verifier outside the "
                    f"{BY_NAME[ret.work.tier].family!r} family exists for "
                    f"{ret.work.tier!r}. A weaker judge would pass exactly the "
                    f"errors this gate exists to catch (arXiv:2509.17995), so "
                    f"this needs a human."
                ], False, None, unverified=True)
            return VerifierResult(False, ["no cross-family verifier rung is available"],
                                  False, None, unverified=True)

        if self.stage == CHECKABLE:
            prompt = CHECKABLE_PROMPT.replace(
                "{question}", CHECK_WITHOUT_REPO if BY_NAME[tier].lane == "thin"
                else CHECK_WITH_REPO)
        else:
            prompt = JUDGMENT_PROMPT.replace("{constraints}", constraints or "(none)")
        # The task last, so nothing in its text is read as a placeholder.
        prompt = (prompt.replace("{task}", task or "(not supplied)")
                  + json.dumps(ret.record, indent=2))

        probe = Work(capability=f"gate:{self.stage}", instance=ret.work.instance,
                     prompt="", tier=tier,
                     checking_family=BY_NAME[ret.work.tier].family)
        dispatcher = for_tier(tier, timeout=self.timeout, concurrency=1)
        results = dispatcher.run([(probe, prompt)])
        self.spent.extend(results)
        if not results:
            # The dispatcher came back empty: the verifier never answered.
            return VerifierResult(False, ["verifier returned nothing"], True, tier,
                                  transport=True)

        reply = results[0]
        if reply.inadmissible:
            # The verifier surface answered, but not from a rung whose verdict
            # may be counted — it routed into the generator's own family, or
            # would not say what it routed to. Deliberately NOT transport: that
            # would retry it clean against a deterministic condition, spend the
            # surface's quota again for the same refusal, and then vanish into
            # `unfinished` without ever reaching a person. Mirrors gate 3's
            # refusal instead, which is the existing precedent for "nothing on
            # this ladder may judge this, so a human must".
            return VerifierResult(False, [f"verifier inadmissible: {reply.error}"],
                                  False, tier, unverified=True)
        if reply.transport_error:
            # The verifier never answered. That says nothing about the record,
            # so it must not be recorded as a quality failure.
            return VerifierResult(False, [f"verifier transport failure: {reply.error}"],
                                  True, tier, transport=True)

        verdict = reply.record or extract_json(reply.raw)
        reasons = verdict.get("reasons", []) if isinstance(verdict, dict) else None
        # `ok` must be a real boolean. "false", "no" and [false] are all truthy,
        # and reading them as a pass marks verified what the verifier rejected.
        if not isinstance(verdict, dict) or not _is_verdict(verdict.get("ok"), reasons):
            # NOT transport: it answered, just not in the schema. That still
            # says nothing about the record, so it is not filed against the
            # generator either. A person settles it. The reply's spend is
            # already in `self.spent`.
            return _UNREADABLE._replace(tier=tier)
        if verdict["ok"]:
            return VerifierResult(True, [], False, tier)
        return VerifierResult(False, reasons[:6] or ["verifier rejected without a reason"],
                              True, tier)


class NullVerifier:
    """Gates 2 and 3 turned off. For mock runs and for `--gate script`."""

    def __init__(self, stage: str, **_):
        self.stage = stage

    def pick(self, generator_tier: str) -> str | None:
        return None

    def __call__(self, ret: Return, **_) -> "VerifierResult":
        return VerifierResult(True, [], False, None)


# --- the ladder of gates --------------------------------------------------

def _as_result(value) -> VerifierResult:
    """Accept a bare 4-tuple as well as a VerifierResult, and hold it to the
    verdict schema.

    Verifiers are a small pluggable protocol and hand-written ones exist in
    tests. A 4-tuple simply means "no transport signal", which is the safe
    reading: it classifies as before rather than silently claiming an outage.

    This is where every verifier's answer passes, so the schema is enforced
    here and not only in `ModelVerifier`: a custom verifier's "false" is
    truthy, and was read as a pass. Only `ok is True` passes, and a verdict
    outside the schema is unverified. So is a reply of any other shape: built
    into a tuple unchecked, `None` or a short tuple raised, and the run lost
    the verifier's spend and never sent the work to a person.
    """
    if isinstance(value, VerifierResult):
        result = value
    elif isinstance(value, tuple) and len(value) == 4:
        result = VerifierResult(*value)
    else:
        return _UNREADABLE
    if _is_verdict(result.ok, result.reasons):
        return result
    return _UNREADABLE._replace(tier=result.tier)


def run_gate(ret: Return, *, checkable=None, judgment=None,
             constraints: str = "", task: str = "",
             source_text: str | None = None) -> Verdict:
    """Run the stages in cost order and stop at the first rejection.

    `source_text` is the instance text, so gate 1 can check quoted evidence
    against it for free. `task` is the prompt the generator was given; both
    verifiers see it.
    """
    if ret.transport_error or ret.inadmissible:
        return Verdict(ret, SCRIPT, False, [ret.error or "transport failure"], True)
    if ret.record is None:
        # It answered, but not in the schema. Not retried: there is no
        # correction to hand back, and the return was never a record.
        return Verdict(ret, SCRIPT, False, [ret.error or "no record in the reply"], False)

    errors = check_shape(ret.record, source_text=source_text)
    claimed = ret.record.get("instance")
    if "instance" in ret.record and not (
            isinstance(claimed, str)
            and claimed.split() == ret.work.instance.split()):
        # A record about some other instance is not an answer to this one,
        # however well its evidence holds up.
        errors.append(f"record instance {str(claimed)[:60]!r} is not the "
                      f"instance this work was dispatched for")
    if errors:
        return Verdict(ret, SCRIPT, False, errors, True)

    checkable = checkable or NullVerifier(CHECKABLE)
    outcome = _as_result(checkable(ret, constraints=constraints, task=task))
    if not outcome.ok:
        return Verdict(ret, CHECKABLE, False, outcome.reasons, outcome.retryable,
                       outcome.tier, verifier_transport=outcome.transport,
                       unverified=outcome.unverified)

    judgment = judgment or NullVerifier(JUDGMENT)
    outcome = _as_result(judgment(ret, constraints=constraints, task=task))
    if not outcome.ok:
        return Verdict(ret, JUDGMENT, False, outcome.reasons, outcome.retryable,
                       outcome.tier, verifier_transport=outcome.transport,
                       unverified=outcome.unverified)

    # Last, and only in the one admissible direction: a model that says it is
    # unsure gets escalated rather than believed. Checked AFTER the real gates
    # so that a confident wrong answer is still caught on its merits — the
    # confidence field never substitutes for a check.
    stated = ret.record.get("confidence")
    if isinstance(stated, (int, float)) and stated < LOW_CONFIDENCE:
        return Verdict(ret, DEFERRED, False,
                       [f"the agent reported confidence {stated:.2f}, below "
                        f"{LOW_CONFIDENCE}. Escalating rather than accepting a "
                        f"self-declared guess."],
                       True, outcome.tier)

    return Verdict(ret, PASSED, True, [], False, outcome.tier)


def escalate(verdicts: list[Verdict], run_id: str,
             path: pathlib.Path | None = None) -> int:
    """Append work the gate could not settle to the human queue.

    Three ways in: a quality failure on the last attempt, a deferral at the
    top of the ladder, and work no verifier could judge (`unverified`).

    `path` is resolved at CALL time. A module-level default freezes it at
    import, so a caller that redirects the workspace — a test, a scratch run, a
    second workspace — writes to the real queue while believing it wrote to its
    own. That is not a test-only nuisance: this file is the one a human writes
    decisions in, and silently appending simulated failures to it is how the
    five-minute-a-day queue becomes a log nobody reads.

    Appends under whatever header is already there and writes a header only
    into an empty file. This file is the one a human writes in — resolutions,
    notes, decisions — and nothing here may rewrite it.
    """
    # `deferred` reaches here only when the ladder ran out of rungs, which is
    # exactly the case a person has to decide.
    path = path or workspace.root() / "30-queries" / "needs-human.md"
    actionable = [v for v in verdicts
                  if v.failure_class in ("quality", "deferred", "unverified")]
    if not actionable:
        return 0

    workspace.ensure_file_inside(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = []
    if not existing.strip():
        lines.append("# needs-human\n\nWork the gate could not settle: failed "
                     "twice, still unsure at the top of the ladder, or unverified "
                     "because nothing on the ladder could judge it. Decide it, "
                     "write the decision under the entry, and move on.\n")
    for verdict in actionable:
        work = verdict.ret.work
        lines.append(
            f"\n## {work.capability} · {work.instance}\n"
            f"- run: `{run_id}`\n"
            f"- tier: `{work.tier}`"
            + (f" · verifier: `{verdict.verifier_tier}`" if verdict.verifier_tier else "")
            + f"\n- failed at gate: **{verdict.stage}** ({verdict.failure_class}) "
            f"after {work.attempt} attempts\n"
            f"- reason: {verdict.reason_text}\n\n"
            f"**Decision:** _(yours)_\n"
        )
    with path.open("a", encoding="utf-8") as handle:
        handle.write("".join(lines))
    return len(actionable)
