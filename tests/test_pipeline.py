"""Tests. Every one of these is a defect that was possible before it was a rule.

Run with: python3 -m unittest discover -s tests -t . -v

They spend nothing: the mock dispatcher's `tier_skill` makes a cheap rung
genuinely worse than an expensive one, which is the only way to exercise the
promote/demote logic without a month of real runs.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import io
import json
import os
import pathlib
import random
import re
import subprocess
import sys
import tempfile
import types
import unittest
import unittest.mock
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from ladder_runner import VERSION                            # noqa: E402
from ladder_runner import cli as cli_mod                     # noqa: E402
from ladder_runner import dispatch as dispatch_mod           # noqa: E402
from ladder_runner import gate as gate_mod                   # noqa: E402
from ladder_runner import launch as launch_mod               # noqa: E402
from ladder_runner import policy as policy_mod               # noqa: E402
from ladder_runner import run as run_mod                     # noqa: E402
from ladder_runner import substrate as substrate_mod         # noqa: E402
from ladder_runner import tiers                              # noqa: E402
from ladder_runner.gate import (CHECKABLE, JUDGMENT, ModelVerifier,  # noqa: E402
                                check_shape, run_gate)
from ladder_runner.dispatch import Return, Work              # noqa: E402
from ladder_runner.launch import parse                       # noqa: E402
from ladder_runner.lint import lint, lint_all                # noqa: E402
from ladder_runner.policy import Outcome, choose, tally      # noqa: E402
from ladder_runner.run import Stop, execute                  # noqa: E402
from ladder_runner import workspace as workspace_mod         # noqa: E402
from ladder_runner.workspace import clean                    # noqa: E402


def setUpModule():
    """Pin the workspace to an empty scratch folder for the whole suite.

    Unpinned, a test that forgot to redirect would read and write LADDER_HOME
    or the folder the suite was started from, either of which may be a real
    workspace.
    """
    scratch = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(scratch.cleanup)
    unittest.addModuleCleanup(workspace_mod.set_root, None)
    workspace_mod.set_root(scratch.name)


class _Replies:
    """Stands in for every real dispatcher, so nothing here spends anything.

    Patched over `dispatch.get` and `gate.for_tier`: called as either factory
    it returns itself, answers each item with `reply(work)`, and records what it
    was asked to run.
    """

    def __init__(self, reply):
        self.reply = reply
        self.calls: list[tuple[Work, str]] = []

    def __call__(self, *_, **__):
        return self

    def run(self, items):
        self.calls.extend(items)
        return [self.reply(work) for work, _ in items]


@contextlib.contextmanager
def _scratch_workspace(live=()):
    """Run `execute()` in a throwaway workspace, with `live` as the probe result.

    The workspace root points at it, so every file a run writes lands there,
    and a real CLI or HTTP call fails the test rather than spending anything.
    """
    patch = unittest.mock.patch
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        with patch.object(workspace_mod, "_pinned", root), \
             patch.object(run_mod, "live_surfaces", return_value=sorted(live)), \
             patch("subprocess.run", side_effect=AssertionError("a real CLI ran")), \
             patch("urllib.request.urlopen",
                   side_effect=AssertionError("a real HTTP call was made")):
            yield root


def _passing(work):
    """A generator return that clears gate 1."""
    return Return(work, {"capability": work.capability, "instance": work.instance,
                         "claims": [{"statement": "s", "evidence": "src/a.py:1"}]},
                  "", True)


def _cli(*argv, launches=None, health=None, root=None):
    """Run the `ladder` CLI in-process: (exit code, stdout, stderr).

    The workspace is a scratch one with `launches` (launch name to text) in its
    00-launches/ and `health` ({surface: live}) as its probe result, so
    outcomes start empty and anything a run writes lands in scratch. `root`,
    when given, is the workspace instead, as it stands. A real CLI or HTTP call
    fails the test rather than spending anything.
    """
    out, err = io.StringIO(), io.StringIO()
    patch = unittest.mock.patch
    with tempfile.TemporaryDirectory() as tmp:
        if root is None:
            root = pathlib.Path(tmp)
            (root / "00-launches").mkdir()
            for name, text in (launches or {}).items():
                (root / "00-launches" / f"{name}.md").write_text(text)
            (root / "20-graph").mkdir()
            (root / "20-graph" / "substrate.json").write_text(json.dumps({
                "surfaces": [{"name": name, "available": live}
                             for name, live in (health or {}).items()]}))
        with patch.object(workspace_mod, "_pinned", root), \
             patch("subprocess.run", side_effect=AssertionError("a real CLI ran")), \
             patch("urllib.request.urlopen",
                   side_effect=AssertionError("a real HTTP call was made")), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli_mod.main(list(argv))
            except SystemExit as exc:
                code = exc.code
    return code, out.getvalue(), err.getvalue()


def _execute(**overrides):
    """`execute()` with defaults that dispatch one instance on the thin lane."""
    kwargs = dict(name="t", capability="c", lane="thin", floor_tier="sonnet-5",
                  instances=["alpha"], prompt_for=lambda i: f"do {i}",
                  skill="s", constraints="c", schema_block="{}", seed=0)
    return execute(**{**kwargs, **overrides})


class TestLadderInvariants(unittest.TestCase):

    def test_escalation_is_monotone_in_capability(self):
        """A failed rung may never escalate sideways to an equal rank.

        Otherwise the retry is a re-roll wearing a correction's clothes, and
        the run record shows two failures where there was one coin flipped
        twice.
        """
        for tier in tiers.LADDER:
            for target in tiers.escalation_path(tier.name):
                self.assertLess(
                    target.rank, tier.rank,
                    f"{tier.name} (rank {tier.rank}) escalates to {target.name} "
                    f"(rank {target.rank}) — not strictly stronger")

    def test_strongest_rung_has_nowhere_to_climb(self):
        self.assertEqual(tiers.escalation_path("opus-5"), [])

    def test_verifier_never_shares_family_with_generator(self):
        """The hard constraint. Same-family verification is weakest exactly
        where it is needed (arXiv:2504.03846)."""
        for tier in tiers.LADDER:
            for verifier in tiers.counter_family(tier.name):
                self.assertNotEqual(verifier.family, tier.family)
                self.assertEqual(verifier.lane, tier.lane)

    def test_a_tier_is_a_surface_model_pair_not_a_model(self):
        """The same model through two surfaces must be two rungs with
        materially different fixed cost, or the ladder hides the real term."""
        thin = tiers.BY_NAME["haiku-4.5"]
        thick = tiers.BY_NAME["cli-haiku-4.5"]
        self.assertNotEqual(thin.surface, thick.surface)
        self.assertGreater(thick.cost.tokens_in, thin.cost.tokens_in * 100)

    def test_cost_weights_change_the_order(self):
        """kirocc meters no dollars. Weighting dollars only there makes every
        rung score zero and the ladder meaningless — this is the guard."""
        by_dollars = [t.name for t in tiers.climb_order("thin", weights={"w_usd": 1})]
        by_seconds = [t.name for t in tiers.climb_order(
            "thin", weights={"w_usd": 0, "w_seconds": 1})]
        self.assertNotEqual(by_dollars, by_seconds)
        self.assertEqual(by_seconds[0], "haiku-4.5")


class TestGate(unittest.TestCase):

    GOOD = {"capability": "c", "instance": "i",
            "claims": [{"statement": "s", "evidence": "https://a.example/p"}],
            "confidence": 0.8}

    def test_a_claim_without_an_evidence_line_is_not_a_claim(self):
        bad = {**self.GOOD, "claims": [{"statement": "s"}]}
        self.assertIn("claims[0] has no evidence line", check_shape(bad))

    def test_a_null_or_non_string_claim_is_not_a_claim(self):
        """`str(None)` is "None": a null statement passed as text, and a null
        evidence line passed as a quotation of any source containing "none"."""
        source = "worse than none at all"
        for value in (None, 42, ["https://a.example/p"]):
            for field in ("statement", "evidence"):
                claim = {"statement": "s", "evidence": "https://a.example/p",
                         field: value}
                record = {**self.GOOD, "claims": [claim]}
                self.assertTrue(check_shape(record, source_text=source),
                                f"{field}={value!r}")

    def test_unlocatable_evidence_is_rejected_at_the_free_gate(self):
        """Stage 2 verifies evidence and cannot verify what was never cited.
        'trust me' must not survive to cost a verifier call."""
        bad = {**self.GOOD, "claims": [{"statement": "s", "evidence": "trust me"}]}
        self.assertTrue(check_shape(bad))

    def test_locatable_forms_are_accepted(self):
        for evidence in ("https://a.example/x", "runner/gate.py#L42", "src/a.py:17"):
            record = {**self.GOOD, "claims": [{"statement": "s", "evidence": evidence}]}
            self.assertEqual(check_shape(record), [], evidence)

    def test_three_failure_classes_are_distinguished(self):
        """Lumping them together fills the human queue with things no human
        can act on, and a queue that is not actionable does not get read."""
        work = Work("c", "i", "p", "haiku-4.5")
        transport = run_gate(Return(work, None, "", False, "timeout", transport_error=True))
        malformed = run_gate(Return(work, None, "an apology", False, "no json"))
        quality = run_gate(Return(work, {"capability": "c", "instance": "i",
                                         "claims": []}, "", True))
        self.assertEqual(transport.failure_class, "transport")
        self.assertEqual(malformed.failure_class, "malformed")
        self.assertEqual(quality.failure_class, "quality")

    def test_malformed_is_not_retryable(self):
        """There is no correction to hand back: the return was never a record."""
        work = Work("c", "i", "p", "haiku-4.5")
        verdict = run_gate(Return(work, None, "an apology", False, "no json"))
        self.assertFalse(verdict.retryable)

    def test_checkable_gate_takes_a_cheap_rung_judgment_takes_a_strong_one(self):
        cheap = ModelVerifier(CHECKABLE).pick("haiku-4.5")
        strong = ModelVerifier(JUDGMENT).pick("haiku-4.5")
        self.assertEqual(tiers.BY_NAME[cheap].family, "gpt")
        self.assertEqual(tiers.BY_NAME[strong].family, "gpt")
        self.assertLessEqual(tiers.BY_NAME[strong].rank, tiers.BY_NAME[cheap].rank)

    def test_a_verifier_outage_is_not_charged_to_the_generator(self):
        """AGENTS.md invariant 3. The generator returned a clean record; the
        VERIFIER never answered. Filing that as a quality failure depresses the
        generator rung's pass rate over someone else's outage and climbs the
        ladder for a reason that has nothing to do with capability — for as
        long as the outage lasts.

        `ModelVerifier` has carried a comment saying this must not be recorded
        as a quality failure since it was written; before `verifier_transport`
        existed there was no way for that to be true.
        """
        from ladder_runner.gate import VerifierResult

        class Outage:
            stage = CHECKABLE

            def __call__(self, ret, **_):
                return VerifierResult(False, ["verifier transport failure: 502"],
                                      True, "copilot-auto", transport=True)

        generator = Return(Work("c", "i", "p", "cli-opus-4.5"), self.GOOD, "", True)
        self.assertFalse(generator.transport_error)
        verdict = run_gate(generator, checkable=Outage())
        self.assertEqual(verdict.failure_class, "transport")

    def test_a_verifier_rejection_on_the_merits_is_still_a_quality_failure(self):
        """The other side of it: a verifier that ANSWERED and said no must keep
        counting, or the fix above would hide every real rejection."""
        from ladder_runner.gate import VerifierResult

        class Rejects:
            stage = CHECKABLE

            def __call__(self, ret, **_):
                return VerifierResult(False, ["evidence does not support it"],
                                      True, "copilot-auto")

        generator = Return(Work("c", "i", "p", "cli-opus-4.5"), self.GOOD, "", True)
        self.assertEqual(run_gate(generator, checkable=Rejects()).failure_class,
                         "quality")

    def test_a_verdict_whose_ok_is_not_a_boolean_is_not_a_pass(self):
        """`if verdict.get("ok")` passed `{"ok": "false"}`: the string is
        truthy, so a record the verifier rejected was marked verified."""
        generator = Return(Work("c", "i", "p", "haiku-4.5"), self.GOOD, "", True)
        for value in ("false", "no", [False], 1, None):
            replies = _Replies(lambda work: Return(work, {"ok": value}, "", True))
            with unittest.mock.patch.object(gate_mod, "for_tier", replies):
                self.assertFalse(ModelVerifier(CHECKABLE)(generator).ok, value)

    def test_no_verifier_available_fails_closed(self):
        """Passing a record because no verifier was reachable would mark it
        verified on the strength of an outage. Nor is it the generator's
        failure: it is unverified, and retrying the generator changes nothing."""
        verdict = run_gate(
            Return(Work("c", "i", "p", "haiku-4.5"), self.GOOD, "", True),
            checkable=ModelVerifier(CHECKABLE, available=set()))
        self.assertFalse(verdict.ok)
        self.assertIsNone(verdict.verifier_tier)
        self.assertFalse(verdict.retryable)
        self.assertEqual(verdict.failure_class, "unverified")

    def test_every_way_a_verifier_cannot_judge_is_unverified(self):
        """No admissible gate 2 verifier, gate 3 refusing, an inadmissible
        verifier, and a verdict outside the schema were all filed as quality
        failures against the generator, whose record nobody had judged."""
        good = Return(Work("c", "i", "p", "haiku-4.5"), self.GOOD, "", True)
        top = Return(Work("c", "i", "p", "opus-5"), self.GOOD, "", True)
        verdicts = {
            "no gate 2 verifier": run_gate(
                good, checkable=ModelVerifier(CHECKABLE, available=set())),
            "gate 3 refuses": run_gate(top, judgment=ModelVerifier(JUDGMENT)),
        }
        for name, reply in (
                ("inadmissible", lambda w: Return(w, None, "", False, "claude",
                                                  inadmissible=True)),
                ("malformed verdict", lambda w: Return(w, {"ok": "yes"}, "", True))):
            with unittest.mock.patch.object(gate_mod, "for_tier", _Replies(reply)):
                verdicts[name] = run_gate(good, checkable=ModelVerifier(CHECKABLE))
        for name, verdict in verdicts.items():
            self.assertEqual(verdict.failure_class, "unverified", name)
            self.assertFalse(verdict.retryable, name)

    def test_any_verifier_passes_only_on_a_real_true(self):
        """Only ModelVerifier checked that `ok` was a boolean. A custom
        verifier's "false" is truthy, and the gate read it as a pass."""
        good = Return(Work("c", "i", "p", "haiku-4.5"), self.GOOD, "", True)
        answers = [(ok, [], False, None) for ok in ("false", "yes", 1, None, [False])]
        answers += [(False, 7, True, None), (False, ["fine", 3], True, None),
                    gate_mod.VerifierResult(True, "no reasons list", False)]
        for answer in answers:
            for stage in ("checkable", "judgment"):
                verdict = run_gate(good, **{stage: lambda ret, **_: answer})
                self.assertFalse(verdict.ok, (stage, answer))
                self.assertEqual(verdict.failure_class, "unverified", (stage, answer))

    def test_a_custom_reply_of_the_wrong_shape_is_unverified(self):
        """A custom verifier's reply was built into a tuple before anything
        checked it, so `None` or a short tuple raised inside the gate."""
        good = Return(Work("c", "i", "p", "haiku-4.5"), self.GOOD, "", True)
        answers = (None, (True, []), True, "ok", [True, [], False, None],
                   (True, [], False, None, False, False, "extra"))
        for answer in answers:
            for stage in ("checkable", "judgment"):
                verdict = run_gate(good, **{stage: lambda ret, **_: answer})
                self.assertFalse(verdict.ok, (stage, answer))
                self.assertEqual(verdict.failure_class, "unverified", (stage, answer))

    def test_a_custom_reply_of_the_wrong_shape_reaches_a_human_with_its_spend(self):
        """Raised inside the gate, it crashed the run: the verifier call's
        spend never reached the run record and the work never reached a
        person."""
        class Custom:
            def __init__(self, answer):
                self.answer, self.spent = answer, []

            def __call__(self, ret, **_):
                self.spent.append(Return(ret.work, None, "", True, cost_usd=0.25))
                return self.answer

            def drain(self):
                spent, self.spent = self.spent, []
                return spent

        for answer in (None, (True, [])):
            with _scratch_workspace(live={"kirocc"}) as root, \
                 unittest.mock.patch.object(dispatch_mod, "get", _Replies(_passing)), \
                 unittest.mock.patch.object(run_mod, "ModelVerifier",
                                            lambda stage, **_: Custom(answer)):
                result = _execute(gate_level="checkable")
                queue = (root / "30-queries" / "needs-human.md").read_text()
            self.assertEqual((result.unverified, result.escalated), (1, 1), answer)
            self.assertAlmostEqual(result.cost_usd + result.quota_usd, 0.25)
            self.assertIn("(unverified)", queue)

    def test_malformed_reasons_are_unverified_and_keep_their_spend(self):
        """`{"ok": false, "reasons": 7}` raised a TypeError inside the gate,
        so the run crashed instead of sending the work to a person, and the
        verifier call's spend never reached the run record."""
        generator = _Replies(_passing)
        verifier = _Replies(lambda work: Return(
            work, {"ok": False, "reasons": 7}, "", True, cost_usd=0.25))
        with _scratch_workspace(live={"kirocc"}) as root, \
             unittest.mock.patch.object(dispatch_mod, "get", generator), \
             unittest.mock.patch.object(gate_mod, "for_tier", verifier):
            result = _execute(gate_level="checkable")
            saved = [p.name for p in (root / "10-returns").rglob("*.json")]
        self.assertEqual((result.unverified, result.escalated), (1, 1))
        self.assertAlmostEqual(result.cost_usd + result.quota_usd, 0.25)
        self.assertEqual(sum("-verifier-" in name for name in saved), 1, saved)


class TestCopilotSurface(unittest.TestCase):
    """The thick lane's non-Claude rung, and the two ways adding it could go wrong."""

    def _events(self, *, model="gpt-5.6-luna", content="{}", exit_code=0,
                premium=1):
        import json
        rows = [
            {"type": "session.auto_mode_resolved",
             "data": {"chosenModel": model, "availableModels": [model],
                      "fallback": False}},
            {"type": "assistant.message",
             "data": {"model": model, "content": content,
                      "phase": "final_answer"}},
            {"type": "result", "exitCode": exit_code,
             "usage": {"premiumRequests": premium}},
        ]
        return "\n".join(json.dumps(r) for r in rows)

    def _run(self, stdout, tier="copilot-auto"):
        import types
        from unittest import mock
        work = Work("c", "i", "p", tier)
        dispatcher = dispatch_mod.CopilotDispatcher()
        proc = types.SimpleNamespace(stdout=stdout, stderr="", returncode=0)
        with mock.patch.object(dispatch_mod.shutil, "which", return_value="/usr/bin/copilot"), \
             mock.patch.object(dispatch_mod.subprocess, "run", return_value=proc):
            return dispatcher._one(work, "p")

    def test_thick_lane_has_a_cross_family_verifier(self):
        """Before this rung, counter_family() was [] for every thick tier, so
        gate 2 failed closed and gate 3 refused. `gate: full` was unreachable
        in the lane where the expensive work happens."""
        for generator in ("cli-opus-4.5", "cli-sonnet-4.5", "cli-haiku-4.5"):
            picked = ModelVerifier(CHECKABLE).pick(generator)
            self.assertIsNotNone(picked, f"gate 2 has no verifier for {generator}")
            self.assertNotEqual(tiers.BY_NAME[picked].family,
                                tiers.BY_NAME[generator].family)
            self.assertEqual(tiers.BY_NAME[picked].lane,
                             tiers.BY_NAME[generator].lane)

    def test_a_thick_rung_does_not_move_the_thin_lane_verifiers(self):
        """A surface added to one lane must not silently repoint the gate in the
        other. A previous rung added with an all-zero cost became the cheapest
        counter-family candidate everywhere and captured gate 2 for the whole
        ladder."""
        for generator in ("haiku-4.5", "sonnet-5", "opus-4.5"):
            picked = ModelVerifier(CHECKABLE).pick(generator)
            self.assertEqual(tiers.BY_NAME[picked].family, "gpt")
            self.assertEqual(tiers.BY_NAME[picked].lane, "thin")

    def test_no_thick_rung_prices_itself_at_zero(self):
        """A rung that costs nothing under every weighting wins every
        comparison, and the ladder stops meaning anything."""
        for tier in tiers.in_lane("thick"):
            self.assertGreater(tier.cost.objective(w_usd=1.0), 0.0, tier.name)

    def test_a_rung_whose_model_is_chosen_per_dispatch_never_generates(self):
        """Price is not a lever for this and must not be used as one.

        copilot-auto is CHEAPER than cli-haiku-4.5 ($0.0400 vs $0.0468) and
        lighter than every claude-cli rung (15,510 tokens vs 22,800+), so it
        sorts first under both the usd and the tokens weighting and the explore
        step routed real work onto it — 52 of 300 dispatches from a
        cli-opus-4.5 floor, each filed under a rung name while some model
        GitHub's router chose did the work. `verifier_only` is what prevents
        that; the price never did.
        """
        import random
        from ladder_runner.policy import choose
        for weights in ({"w_usd": 1.0}, {"w_tokens": 1.0}, {"w_seconds": 1.0}):
            names = [t.name for t in tiers.climb_order("thick", weights=weights)]
            self.assertNotIn("copilot-auto", names, weights)
        picked = {choose("newcap", lane="thick", floor_tier="cli-opus-4.5",
                         outcomes=[], rng=random.Random(seed)).tier
                  for seed in range(300)}
        self.assertNotIn("copilot-auto", picked)

    def test_a_verifier_only_rung_is_still_admissible_as_a_verifier(self):
        """The flag must keep it out of generation WITHOUT taking away the one
        thing it was added for. Gate 2 prefers the cheaper opencode rungs when
        they are live; with them down, copilot is the repo-holding verifier."""
        self.assertEqual(
            ModelVerifier(CHECKABLE, available={"claude-cli", "copilot", "agy"})
            .pick("cli-opus-4.5"), "copilot-auto")

    def test_no_escalation_path_climbs_onto_a_verifier_only_rung(self):
        """Escalation is the other door into generation."""
        for tier in tiers.LADDER:
            for target in tiers.escalation_path(tier.name):
                self.assertFalse(target.verifier_only,
                                 f"{tier.name} escalates to {target.name}")

    def test_the_recorded_session_parses(self):
        """Pinned against a REAL copilot stream, not a hand-built one.

        Every other test here builds its own events, which means they all agree
        with whatever this adapter assumed about copilot's schema. This one
        disagrees with it if the assumption was wrong.
        """
        import pathlib as _pathlib
        raw = (_pathlib.Path(__file__).parent / "fixtures"
               / "copilot-session.jsonl").read_text()
        events = dispatch_mod._jsonl(raw)
        self.assertEqual(dispatch_mod._answer_text(events), "OK")
        self.assertEqual(dispatch_mod._answer_model(events), "gpt-5.6-luna")
        self.assertEqual(dispatch_mod._event(events, "result")["exitCode"], 0)
        self.assertEqual(
            dispatch_mod._event(events, "result")["usage"]["premiumRequests"], 1)

    def test_an_untagged_assistant_message_is_still_the_answer(self):
        """`phase` is optional in copilot's schema — only phased-output models
        populate it. Requiring the tag would return "" for every other model,
        and "" is filed `malformed`, which counts against the rung and is never
        retried. The surface would be learned worthless in silence."""
        import json
        rows = [
            {"type": "assistant.message",
             "data": {"model": "gpt-5.6-luna", "content": '{"a": 1}'}},
            {"type": "result", "exitCode": 0, "usage": {"premiumRequests": 1}},
        ]
        ret = self._run("\n".join(json.dumps(r) for r in rows))
        self.assertTrue(ret.ok, ret.error)
        self.assertEqual(ret.record, {"a": 1})

    def test_narration_before_the_answer_is_not_mistaken_for_it(self):
        """The fallback takes the LAST assistant message with content, so a
        JSON-shaped aside on the way to the answer does not become the record."""
        import json
        rows = [
            {"type": "assistant.message",
             "data": {"model": "gpt-5.6-luna",
                      "content": 'let me check {"wrong": true}'}},
            {"type": "assistant.message",
             "data": {"model": "gpt-5.6-luna", "content": '{"right": true}'}},
            {"type": "result", "exitCode": 0, "usage": {"premiumRequests": 1}},
        ]
        ret = self._run("\n".join(json.dumps(r) for r in rows))
        self.assertEqual(ret.record, {"right": True})

    def test_an_answer_about_rate_limits_is_not_filed_as_transport(self):
        """The adapter reads copilot's event stream rather than grepping its
        stdout. Copilot writes the answer, the MCP instructions and its errors
        to the same stream, so a substring search for "429" classifies a correct
        answer ABOUT rate limits as an outage — and transport failures are
        excluded from the pass rate, so the loss is silent."""
        answer = ('{"capability":"triage-failures",'
                  '"instance":"HTTP 429: Too Many Requests",'
                  '"claims":[{"statement":"class: substrate",'
                  '"evidence":"ladder/40-runs/x.md:12"}],"confidence":0.9}')
        ret = self._run(self._events(content=answer))
        self.assertFalse(ret.transport_error, ret.error)
        self.assertTrue(ret.ok, ret.error)
        self.assertEqual(ret.record["instance"], "HTTP 429: Too Many Requests")

    def test_a_claude_answer_is_refused_rather_than_counted_as_cross_family(self):
        """This rung is admissible as a thick-lane verifier only because it is
        not Claude family. Copilot's router picks per task and can reach Claude
        models, so a return that came back from one would be same-family
        verification wearing a cross-family rung's name — failing silently and
        reporting success, which is the exact failure counter_family() exists
        to make impossible."""
        ret = self._run(self._events(model="claude-sonnet-4.5"))
        self.assertFalse(ret.ok)
        self.assertIn("claude-sonnet-4.5", ret.error)
        # NOT transport: the dispatch answered and spent a premium request.
        # Transport would be retried clean against a deterministic condition,
        # spend the quota again for the same refusal, and never reach a person.
        self.assertFalse(ret.transport_error)
        self.assertTrue(ret.inadmissible)

    def test_an_unreportable_model_is_refused_too(self):
        """The guard fails closed. `if answered and is_claude(answered)` would
        no-op the moment copilot omitted the field, and the one check holding up
        this rung's admissibility would silently pass everything."""
        import json
        rows = [{"type": "assistant.message", "data": {"content": '{"a":1}'}},
                {"type": "result", "exitCode": 0, "usage": {"premiumRequests": 1}}]
        ret = self._run("\n".join(json.dumps(r) for r in rows))
        self.assertFalse(ret.ok)
        self.assertTrue(ret.inadmissible)
        self.assertIn("did not report which model", ret.error)

    def test_an_inadmissible_verifier_reaches_a_human_and_is_not_retried(self):
        """Mirrors gate 3's refusal. If GitHub adds a Claude model to the auto
        router, thick-lane gate 2 stops verifying — that must surface, not be
        retried clean and filed as transport noise where nothing reads it."""
        generator = _Replies(_passing)
        inadmissible = _Replies(lambda work: Return(
            work, None, "", False,
            "copilot routed to 'claude-sonnet-4.5', which is Claude family",
            inadmissible=True))
        with _scratch_workspace(live={"claude-cli", "copilot"}) as root, \
             unittest.mock.patch.object(dispatch_mod, "get", generator), \
             unittest.mock.patch.object(gate_mod, "for_tier", inadmissible):
            result = _execute(lane="thick", floor_tier="cli-opus-4.5",
                              gate_level="checkable")
            queue = (root / "30-queries" / "needs-human.md").read_text()
        self.assertEqual(len(generator.calls), 1, "the generator was retried")
        self.assertEqual((result.unverified, result.escalated), (1, 1))
        self.assertIn("claude-sonnet-4.5", queue)

    def test_input_tokens_cover_the_whole_dispatch_not_the_last_call(self):
        """`lastCallInputTokens` is the tail of a multi-turn dispatch, and the
        meta-review reads the run record."""
        summed = dispatch_mod._session_input_tokens({
            "lastCallInputTokens": 400,
            "modelMetrics": {"a": {"usage": {"inputTokens": 15_000}},
                             "b": {"usage": {"inputTokens": 2_000}}}})
        self.assertEqual(summed, 17_000)
        self.assertEqual(
            dispatch_mod._session_input_tokens({"lastCallInputTokens": 400}), 400)

    def test_a_model_whose_family_cannot_be_read_is_refused(self):
        """The router names models this ladder does not list — the first live
        dispatch came back from 'mai-code-1.1-flash'. Such an id was accepted
        as "not Claude", but nothing shows it is not the family being checked,
        so the verdict is inadmissible and the work goes to a person. A model
        whose family is on file is still accepted."""
        ret = self._run(self._events(model="mai-code-1.1-flash"))
        self.assertFalse(ret.ok)
        self.assertTrue(ret.inadmissible)
        self.assertIn("mai-code-1.1-flash", ret.error)
        self.assertTrue(self._run(self._events(model="gpt-5.6-luna")).ok)

    def test_the_copilot_rung_can_never_serve_gate_3(self):
        """Its model is decided per dispatch by someone else's router. Gate 3
        refuses rather than seating a judge you cannot name in advance. Only
        price kept it out: with the opencode judges down, copilot was a
        rank-5 peer of a rank-5 flash rung and cheaper than cli-haiku-4.5, so
        gate 3 picked it. Lint has to ask the same question."""
        for live in (None, {"claude-cli", "copilot"}, {"copilot"}):
            for tier in tiers.in_lane("thick"):
                self.assertNotEqual(
                    ModelVerifier(JUDGMENT, available=live).pick(tier.name),
                    "copilot-auto", (tier.name, live))
        self.assertEqual(ModelVerifier(JUDGMENT, available={"claude-cli", "copilot"})
                         .pick("oc-qwen3.8-flash"), "cli-haiku-4.5")
        text = TestLint.HEAD.format(
            lane="thick", floor="oc-qwen3.8-flash", gate="full", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        with TestLint()._health({"copilot": True, "opencode": False,
                                 "claude-cli": False, "agy": False}):
            findings = lint(parse(text, "probe"))
        self.assertTrue(any("gate 3 refuses" in f for f in findings), findings)

    def test_the_copilot_probe_carries_the_dispatchers_safety_flags(self):
        """The probe ran copilot with --allow-all-tools and none of the
        dispatcher's denies, in the current folder with stdin inherited: the
        least guarded copilot call in the workspace was the health check."""
        seen = {}

        def fake_run(argv, **kwargs):
            cwd = kwargs.get("cwd")
            seen.update(kwargs, argv=argv, listing=os.listdir(cwd) if cwd else None)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with unittest.mock.patch("shutil.which", return_value="/x/copilot"), \
             unittest.mock.patch("subprocess.run", side_effect=fake_run):
            substrate_mod.probe_copilot()
        dispatched = dispatch_mod.CopilotDispatcher()._command("p", "usage.json")
        for flag in ("--allow-all-tools", "--no-remote-export", "--no-remote",
                     "--no-ask-user", "--no-custom-instructions"):
            self.assertIn(flag, dispatched)
            self.assertIn(flag, seen["argv"])
        for tool in ("shell", "write"):
            self.assertIn(["--deny-tool", tool], [seen["argv"][i:i + 2]
                                                  for i in range(len(seen["argv"]))])
        self.assertEqual(seen["listing"], [])
        self.assertNotEqual(os.path.realpath(seen["cwd"]),
                            os.path.realpath(os.getcwd()))
        self.assertEqual(seen.get("stdin"), subprocess.DEVNULL)

    def test_the_claude_probe_carries_the_dispatchers_safety_flags(self):
        """The probe ran claude -p in the current folder with two of the
        dispatcher's flags: no fixed tool set, MCP servers and the project's
        own settings and hooks loaded. The health check must run as work runs."""
        seen = {}

        def fake_run(argv, **kwargs):
            cwd = kwargs.get("cwd")
            seen.update(kwargs, argv=argv, listing=os.listdir(cwd) if cwd else None)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with unittest.mock.patch("shutil.which", return_value="/x/claude"), \
             unittest.mock.patch("subprocess.run", side_effect=fake_run):
            substrate_mod.probe_claude_cli()
        dispatched = dispatch_mod.ClaudeCliDispatcher()._command("p", "m")
        for argv in (dispatched, seen["argv"]):
            joined = " ".join(argv)
            self.assertIn(" ".join(substrate_mod.CLAUDE_CLI_SAFETY_FLAGS), joined)
            for flag in ("--tools", "--strict-mcp-config", "--setting-sources",
                         "--permission-prompts"):
                self.assertIn(flag, argv)
        self.assertEqual(seen["listing"], [])
        self.assertNotEqual(os.path.realpath(seen["cwd"]),
                            os.path.realpath(os.getcwd()))
        self.assertEqual(seen.get("stdin"), subprocess.DEVNULL)

    def test_the_premium_request_is_priced_not_discarded(self):
        """Copilot meters premium requests, not dollars. Recording zero would
        make every thick dispatch look free to the policy."""
        ret = self._run(self._events(premium=3))
        self.assertAlmostEqual(
            ret.cost_usd, 3 * dispatch_mod.COPILOT_USD_PER_PREMIUM_REQUEST)


class TestPolicy(unittest.TestCase):

    def test_transport_failures_stay_out_of_the_pass_rate(self):
        """A rate-limit outage that depressed a pass rate would push the policy
        UP the ladder, for a billing reason, for as long as the outage lasted."""
        rows = ([Outcome("c", "haiku-4.5", "transport", "script")] * 30
                + [Outcome("c", "haiku-4.5", "pass", "pass")] * 12)
        cell = tally(rows)[("c", "haiku-4.5")]
        self.assertEqual(cell.trials, 12)
        self.assertEqual(cell.transport, 30)
        self.assertEqual(cell.rate, 1.0)

    def test_malformed_counts_against_the_rung(self):
        """A model that cannot hold the return schema is unfit for the rung."""
        rows = ([Outcome("c", "haiku-4.5", "malformed", "script")] * 6
                + [Outcome("c", "haiku-4.5", "pass", "pass")] * 6)
        self.assertEqual(tally(rows)[("c", "haiku-4.5")].rate, 0.5)

    def test_an_unproven_capability_runs_at_the_declared_floor(self):
        """Never at the cheapest rung: a new capability failing there teaches
        you about the rung, not the capability."""
        decision = choose("brand-new", lane="thin", floor_tier="sonnet-5",
                          outcomes=[], rng=random.Random(0))
        self.assertEqual(decision.tier, "sonnet-5")
        self.assertFalse(decision.exploring)

    def test_no_live_history_names_the_rung_it_is_about(self):
        """With a real pass at haiku-4.5 and none at the sonnet-5 floor, the
        plan said "no live history", as if the capability had never run for
        real. The lookup is for the selected rung, so the reason names it."""
        decision = choose("c", lane="thin", floor_tier="sonnet-5",
                          outcomes=[Outcome("c", "haiku-4.5", "pass", "script")],
                          rng=random.Random(0), explore=False)
        self.assertEqual(decision.tier, "sonnet-5")
        self.assertEqual(decision.why, "no live history at sonnet-5; running "
                                       "at the declared floor tier")

    def test_evidence_promotes_a_cheaper_rung(self):
        rows = [Outcome("c", "haiku-4.5", "pass", "pass")] * 20
        decision = choose("c", lane="thin", floor_tier="opus-5", outcomes=rows,
                          rng=random.Random(0), weights={"w_usd": 0, "w_seconds": 1})
        self.assertEqual(decision.tier, "haiku-4.5")

    def test_a_failing_cheap_rung_is_not_promoted(self):
        rows = ([Outcome("c", "haiku-4.5", "fail", "checkable")] * 20
                + [Outcome("c", "opus-5", "pass", "pass")] * 20)
        decision = choose("c", lane="thin", floor_tier="opus-5", outcomes=rows,
                          rng=random.Random(0), weights={"w_usd": 0, "w_seconds": 1})
        self.assertNotEqual(decision.tier, "haiku-4.5")

    def test_promotion_and_demotion_both_wait_for_a_sample_size(self):
        """Neither moves a capability on a handful of trials. The docs said
        demotion needed no sample size; it needs MIN_SAMPLES, like promotion."""
        few_good = [Outcome("c", "haiku-4.5", "pass", "pass")] * (policy_mod.MIN_SAMPLES - 1)
        decision = choose("c", lane="thin", floor_tier="opus-5", outcomes=few_good,
                          rng=random.Random(99), weights={"w_usd": 0, "w_seconds": 1})
        self.assertEqual(decision.tier, "opus-5", "promoted without a sample size")

        settled = [Outcome("c", "haiku-4.5", "pass", "pass")] * 20
        failing = settled + [Outcome("c", "haiku-4.5", "fail", "checkable")] * 40
        decision = choose("c", lane="thin", floor_tier="opus-5", outcomes=failing,
                          rng=random.Random(99), weights={"w_usd": 0, "w_seconds": 1})
        self.assertNotEqual(decision.tier, "haiku-4.5", "stayed on a failing rung")

        for failures, held in ((3, True), (policy_mod.MIN_SAMPLES, False)):
            rows = [Outcome("c", "sonnet-5", "quality", "script")] * failures
            decision = choose("c", lane="thin", floor_tier="sonnet-5",
                              outcomes=rows, rng=random.Random(99))
            self.assertEqual(decision.tier == "sonnet-5", held, failures)

    def test_a_dead_surface_is_never_dispatched_to(self):
        """With the floor's surface dead, `choose()` fell back to the floor
        anyway and the run dispatched into the surface the probe said was
        dead. claude-cli is dead here; only opencode is live."""
        replies = _Replies(_passing)
        with _scratch_workspace(live={"opencode"}), \
             unittest.mock.patch.object(dispatch_mod, "get", replies):
            result = _execute(lane="thick", floor_tier="cli-haiku-4.5")
        self.assertEqual([work.tier for work, _ in replies.calls], [])
        self.assertEqual(result.unfinished, ["alpha"])
        self.assertIsNone(choose("c", lane="thick", floor_tier="cli-opus-4.5",
                                 outcomes=[], rng=random.Random(0),
                                 available=set()).tier)

    def test_needs_split_reports_a_capability_defined_too_broadly(self):
        """The policy's unit is the capability. That only works if its
        instances are alike."""
        rows = []
        for instance, passes in (("a", True), ("b", True), ("c", False)):
            for _ in range(4):
                rows.append(Outcome("broad", "haiku-4.5",
                                    "pass" if passes else "fail",
                                    "checkable", instance=instance))
        finding = policy_mod.needs_split("broad", rows)
        self.assertIsNotNone(finding)
        self.assertGreaterEqual(finding["spread"], policy_mod.SPLIT_SPREAD)

    def test_exploration_is_the_only_source_of_evidence_for_a_cheaper_rung(self):
        """With exploration off, a rung the policy does not use can never
        acquire the evidence it would need to be used."""
        original = policy_mod.EXPLORE_RATE
        try:
            policy_mod.EXPLORE_RATE = 0.0
            seen = {choose("c", lane="thin", floor_tier="sonnet-5", outcomes=[],
                           rng=random.Random(i),
                           weights={"w_usd": 0, "w_seconds": 1}).tier
                    for i in range(50)}
            self.assertEqual(seen, {"sonnet-5"})
        finally:
            policy_mod.EXPLORE_RATE = original


class TestLearningAcrossRuns(unittest.TestCase):
    """The claim the whole workspace rests on: it gets cheaper as it learns.

    Simulated with a mock whose cheap rung is genuinely good at one capability
    and genuinely bad at another. If the policy cannot tell those apart from
    gate verdicts alone, nothing else here matters.

    The mock stands in for the live kirocc surface rather than running as
    `--dispatch mock`: a mock run's outcomes are simulated and never teach the
    policy, so these verdicts have to arrive the way real ones do.
    """

    def _simulate(self, tier_skill: dict[str, float], runs: int = 14) -> list[str]:
        chosen: list[str] = []

        def stand_in(_surface, **kwargs):
            return dispatch_mod.MockDispatcher(**kwargs)

        with _scratch_workspace(live={"kirocc"}) as root, \
             unittest.mock.patch.object(dispatch_mod, "get", stand_in):
            outcomes_path = root / "20-graph" / "outcomes.jsonl"
            for index in range(runs):
                execute(
                    name=f"sim{index}", capability="task", lane="thin",
                    floor_tier="sonnet-5",
                    instances=[f"i{index}-{n}" for n in range(8)],
                    prompt_for=lambda i: f"do {i}",
                    skill="steps", constraints="none",
                    schema_block="{}", stop=Stop(max_dispatches=40),
                    dispatcher_name=None, gate_level="script",
                    seed=index,
                    weights={"w_usd": 0, "w_seconds": 1},
                    dispatcher_kwargs={"seed": index, "tier_skill": tier_skill},
                )
                decision = policy_mod.choose(
                    "task", lane="thin", floor_tier="sonnet-5",
                    outcomes=policy_mod.load(outcomes_path),
                    rng=random.Random(0),
                    weights={"w_usd": 0, "w_seconds": 1})
                chosen.append(decision.tier)
        return chosen

    def test_it_settles_cheap_when_the_cheap_rung_is_good_enough(self):
        chosen = self._simulate({"haiku-4.5": 0.99, "gpt-5.6-sol": 0.99,
                                 "gpt-5.6-luna": 0.99, "gpt-5.6-terra": 0.99,
                                 "sonnet-5": 0.99, "opus-5": 0.99, "opus-4.5": 0.99})
        self.assertNotEqual(chosen[-1], "sonnet-5",
                            f"never left the floor tier: {chosen}")
        self.assertLess(tiers.BY_NAME[chosen[-1]].cost.seconds,
                        tiers.BY_NAME["sonnet-5"].cost.seconds,
                        f"settled on something slower than the floor: {chosen}")

    def test_it_refuses_to_go_cheap_when_the_cheap_rung_is_bad(self):
        chosen = self._simulate({"haiku-4.5": 0.20, "gpt-5.6-luna": 0.20,
                                 "gpt-5.6-terra": 0.25, "gpt-5.6-sol": 0.30,
                                 "sonnet-5": 0.98, "opus-5": 0.99, "opus-4.5": 0.99})
        self.assertNotEqual(chosen[-1], "haiku-4.5",
                            f"settled on a rung that fails 80% of the time: {chosen}")


class TestEvidenceKinds(unittest.TestCase):
    """Evidence is a locator or a verifiable quotation. Nothing else."""

    SOURCE = "A dispatch failed. The reason was: HTTP 429: Too Many Requests."

    def _record(self, evidence):
        return {"capability": "c", "instance": "i",
                "claims": [{"statement": "s", "evidence": evidence}]}

    def test_a_real_quotation_is_accepted(self):
        self.assertEqual(
            check_shape(self._record("HTTP 429: Too Many Requests"),
                        source_text=self.SOURCE), [])

    def test_a_fabricated_quotation_is_rejected_for_free(self):
        """The check that would cost a verifier call, done by a regex."""
        errors = check_shape(self._record("HTTP 503 Service Unavailable"),
                             source_text=self.SOURCE)
        self.assertTrue(any("does not appear in the source" in e for e in errors))

    def test_a_rewrapped_quotation_is_still_a_quotation(self):
        """Rejecting reflowed whitespace would push agents toward shorter,
        less useful citations."""
        self.assertEqual(
            check_shape(self._record("HTTP 429:\n   Too Many    Requests"),
                        source_text=self.SOURCE), [])

    def test_evidence_that_passes_only_by_luck_is_rejected(self):
        """The locator pattern was anchored only at its start, and a quotation
        had no minimum length, so "e" passed as a quotation of almost any text
        and "x:1 <anything>" passed as a locator."""
        for evidence in ("e", "Too", "x:1 this sentence is nowhere in the source",
                         "src/a.py:17 and then some", "https://a.example/x y"):
            self.assertTrue(check_shape(self._record(evidence),
                                        source_text=self.SOURCE), evidence)

    def test_a_quotation_must_come_from_the_instance_not_the_prompt(self):
        """Quotations were matched against the whole prompt, so quoting the
        launch's own instructions back passed as evidence about the instance."""
        quoting_the_prompt = _Replies(lambda work: Return(work, {
            "capability": "c", "instance": work.instance,
            "claims": [{"statement": "s", "evidence": "Classify the failure"}]},
            "", True))
        with _scratch_workspace(live={"kirocc"}), \
             unittest.mock.patch.object(dispatch_mod, "get", quoting_the_prompt):
            result = _execute(prompt_for=lambda i: f"Classify the failure: {i}",
                              instances=["HTTP 429: Too Many Requests"])
        self.assertEqual(result.passed, 0)
        self.assertGreater(result.quality_failed, 0)

    def test_a_quotation_with_no_source_cannot_be_verified_so_is_refused(self):
        """Unverifiable evidence is how a citation becomes a decoration."""
        self.assertTrue(check_shape(self._record("HTTP 429: Too Many Requests")))

    def test_a_locator_needs_no_source(self):
        for evidence in ("https://a.example/x", "runner/gate.py#L42", "src/a.py:17"):
            self.assertEqual(check_shape(self._record(evidence)), [], evidence)


class TestLint(unittest.TestCase):
    """Each of these is a defect that reached a live run before it was a rule."""

    def _launch(self, text):
        from ladder_runner.launch import parse
        return parse(text, "probe")

    HEAD = ("---\ncapability: probe\nquestion: q\nlane: {lane}\n"
            "floor_tier: {floor}\ngate: {gate}\nmax_attempts: {attempts}\n"
            "max_dispatches: 20\n---\n\n## prompt\n\nDo {{instance}}.\n\n"
            "## return\n\n{ret}\n\n## instances\n\n- alpha\n")

    def _health(self, surfaces):
        """Point the linter at a health file that says exactly `surfaces`.

        None means no file at all, which the linter reads as "nothing probed,
        assume everything" — the state of a fresh clone. Without this the
        result of a lint test depends on whatever the last real `ladder probe`
        on this machine happened to find.
        """
        @contextlib.contextmanager
        def patched():
            with tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                if surfaces is not None:
                    (root / "20-graph").mkdir()
                    (root / "20-graph" / "substrate.json").write_text(json.dumps({
                        "checked": "now", "surfaces": [
                            {"name": name, "available": live}
                            for name, live in surfaces.items()]}))
                with unittest.mock.patch.object(workspace_mod, "_pinned", root):
                    yield
        return patched()

    def test_a_launch_whose_own_example_fails_gate_1_is_caught(self):
        """The defect that cost the first live run: a launch asking for
        evidence its own gate rejects."""
        from ladder_runner.lint import lint
        text = self.HEAD.format(
            lane="thin", floor="sonnet-5", gate="script", attempts=2,
            ret='{"capability":"probe","instance":"x","claims":[{"statement":"s"}]}')
        findings = lint(self._launch(text))
        self.assertTrue(any("own example return fails gate 1" in f for f in findings))

    def test_a_retry_with_nowhere_to_climb_is_caught(self):
        """Escalating from the top rung re-runs the same rung: a re-roll, not
        a correction."""
        from ladder_runner.lint import lint
        text = self.HEAD.format(
            lane="thin", floor="opus-5", gate="script", attempts=2,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"https://a.example/x"}]}')
        findings = lint(self._launch(text))
        self.assertTrue(any("nowhere to climb" in f for f in findings))

    def test_gate_3_with_no_peer_or_stronger_judge_is_caught(self):
        """`gate: full` at a floor with no peer-or-stronger rung of another
        family sends every return to a human. opus-4.5 (rank 1) in the thin
        lane has gpt rungs at rank 2 and 3 only: a gate 2 verifier and no gate 3
        judge — and a check that only asked whether ANY counter-family rung
        exists would report this launch clean.

        It used to be exercised at a thick floor. That stopped being possible
        when agy-gemini-3.1-pro gave the thick lane a rank-0 judge, which is
        the point of that rung, so the rule is now pinned where it still
        bites. The assertion names the gate 3 message specifically rather than
        the substring both messages share."""
        from ladder_runner.lint import lint
        text = self.HEAD.format(
            lane="thin", floor="opus-4.5", gate="full", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        with self._health(None):
            findings = lint(self._launch(text))
        self.assertTrue(any("gate 3 refuses" in f for f in findings), findings)
        self.assertFalse(any("fail closed at gate 2" in f for f in findings),
                         findings)

    def test_gate_3_is_checked_at_the_rungs_a_retry_escalates_to(self):
        """A launch is not run only at its floor. haiku-4.5 (rank 4) has gpt
        judges above it, so the floor lints clean — but with max_attempts 2 the
        first quality retry climbs to rank 0/1 where gate 3 refuses and every
        record goes to a human. Checking the floor alone reports clean and
        discovers it one retry later, at full price."""
        from ladder_runner.lint import lint
        text = self.HEAD.format(
            lane="thin", floor="haiku-4.5", gate="full", attempts=2,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        findings = lint(self._launch(text))
        self.assertTrue(any("escalation" in f and "gate 3 refuses" in f
                            for f in findings), findings)

    def test_a_verifier_on_a_dead_surface_is_not_a_verifier(self):
        """`ModelVerifier.pick` filters candidates by the surfaces the probe
        found live; a linter that does not is answering a different question
        from the one the run will ask. The thick lane's entire gate hangs on one
        optional third-party binary, and the cheapest check in the workspace has
        to say so before a run spends anything."""
        text = self.HEAD.format(
            lane="thick", floor="cli-sonnet-4.5", gate="checkable", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        with self._health({"claude-cli": True, "copilot": False}):
            findings = lint(self._launch(text))
        self.assertTrue(any("did not find live" in f for f in findings), findings)

    def test_a_recorded_empty_health_is_nothing_live_and_no_record_is_unknown(self):
        """Lint read a probe that found nothing live as no probe at all, so it
        passed a launch that `plan` and `run` would dispatch nothing for."""
        text = self.HEAD.format(
            lane="thick", floor="cli-haiku-4.5", gate="full", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        with self._health({}):
            nothing_live = lint(self._launch(text))
        with self._health(None):
            unknown = lint(self._launch(text))
        self.assertTrue([f for f in nothing_live if "did not find live" in f],
                        nothing_live)
        self.assertEqual(unknown, [])

    def test_lint_refuses_a_launch_that_plan_would_dispatch_nothing_for(self):
        """Lint checked only the verifiers against the live set. A gate-script
        launch with every surface recorded dead linted clean while `plan`
        refused it."""
        text = self.HEAD.format(
            lane="thick", floor="cli-haiku-4.5", gate="script", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        with self._health({}):
            nothing_live = lint(self._launch(text))
        with self._health(None):
            unknown = lint(self._launch(text))
        self.assertTrue([f for f in nothing_live if "nothing would generate" in f],
                        nothing_live)
        self.assertEqual(unknown, [])

    def test_plan_and_lint_skip_escalation_rungs_on_dead_surfaces(self):
        """A run's retry climbs past a rung whose surface is dead, but plan
        printed the whole path and lint checked a judge for every rung on it.
        With only opencode live, an opencode floor's retry stays on its rung,
        and lint refused the launch over two Claude rungs no retry reaches."""
        text = self.HEAD.format(
            lane="thick", floor="oc-deepseek-v4-pro", gate="full", attempts=2,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        launches, health = {"probe": text}, {"opencode": True}
        code, out, _ = _cli("plan", "probe", launches=launches, health=health)
        self.assertEqual(code, 0, out)
        self.assertIn("escalation path:   (no live rung above it; a retry "
                      "re-runs oc-deepseek-v4-pro)\n", out)
        code, out, _ = _cli("lint", "probe", launches=launches, health=health)
        self.assertEqual((code, out), (0, "ok   probe\n"))

    def test_tiers_marks_every_surface_dead_when_none_was_found_live(self):
        """`ladder tiers` read a probe that found nothing live as no probe at
        all, and marked no rung dead."""
        for surfaces, dead in (({}, True), (None, False)):
            out = io.StringIO()
            with self._health(surfaces), contextlib.redirect_stdout(out):
                self.assertEqual(cli_mod.main(["tiers"]), 0)
            self.assertEqual("(surface dead)" in out.getvalue(), dead, surfaces)

    def test_gate_full_is_clean_where_a_peer_or_stronger_judge_exists(self):
        """The other half of the rule, so it does not become a blanket refusal.
        In the thin lane a haiku-4.5 floor (rank 4) has gpt rungs at rank 2
        above it, so gate 3 has an admissible judge and the launch must NOT be
        flagged."""
        from ladder_runner.lint import lint
        text = self.HEAD.format(
            lane="thin", floor="haiku-4.5", gate="full", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        findings = lint(self._launch(text))
        self.assertFalse([f for f in findings if "model family" in f], findings)

    def test_thick_gate_full_hangs_on_the_agy_judge_and_lint_says_so(self):
        """agy-gemini-3.1-pro is the thick lane's only non-Claude rung at rank
        0, so it is the only admissible gate 3 judge for cli-opus-4.5 and
        cli-sonnet-4.5. With agy live, `gate: full` there lints clean; with agy
        dead, every return would go to a human, and the cheapest check in the
        workspace has to say so before a run spends anything. copilot and the
        opencode rungs being live must not hide it — they are all weaker."""
        from ladder_runner.lint import lint
        everything_but_agy = {"claude-cli": True, "copilot": True,
                              "opencode": True, "agy": False}
        for floor in ("cli-opus-4.5", "cli-sonnet-4.5"):
            text = self.HEAD.format(
                lane="thick", floor=floor, gate="full", attempts=1,
                ret='{"capability":"probe","instance":"x","claims":'
                    '[{"statement":"s","evidence":"src/a.py:1"}]}')
            with self._health({**everything_but_agy, "agy": True}):
                clean = lint(self._launch(text))
            with self._health(everything_but_agy):
                flagged = lint(self._launch(text))
            self.assertFalse([f for f in clean if "model family" in f],
                             f"{floor}: {clean}")
            self.assertTrue([f for f in flagged if "gate 3 refuses" in f],
                            f"{floor}: {flagged}")

    def test_a_launch_that_cannot_be_parsed_is_a_finding(self):
        """`lint_all` skipped a launch it could not parse, so `ladder lint`
        reported the workspace clean while that launch could never run."""
        good = self.HEAD.format(
            lane="thin", floor="haiku-4.5", gate="script", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        with tempfile.TemporaryDirectory() as tmp:
            launches = pathlib.Path(tmp) / "00-launches"
            launches.mkdir()
            (launches / "good.md").write_text(good)
            (launches / "bad.md").write_text(
                good.replace("max_dispatches: 20", "max_dispatches: lots"))
            with unittest.mock.patch.object(workspace_mod, "_pinned", pathlib.Path(tmp)):
                results = lint_all()
        self.assertEqual(sorted(results), ["bad", "good"])
        self.assertTrue(any("cannot be parsed" in f for f in results["bad"]),
                        results["bad"])

    def test_a_bad_launch_on_the_command_line_is_one_line_not_a_traceback(self):
        """`ladder lint bad` and `ladder run bad` ended in a traceback. A
        launch that parses but would not run is a lint finding, not an error."""
        good = self.HEAD.format(
            lane="thin", floor="haiku-4.5", gate="script", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        launches = {"unparseable": good.replace("max_dispatches: 20",
                                                "max_dispatches: lots"),
                    "invalid": good.replace("lane: thin", "lane: sideways")}
        for argv in (("lint", "missing"), ("lint", "unparseable"),
                     ("run", "missing"), ("run", "unparseable"),
                     ("run", "invalid"), ("plan", "invalid")):
            code, _, err = _cli(*argv, launches=launches)
            self.assertEqual(code, 2, argv)
            self.assertEqual(len(err.strip().splitlines()), 1, (argv, err))
        code, out, err = _cli("lint", "invalid", launches=launches)
        self.assertEqual((code, err), (1, ""))
        self.assertIn("lane must be thin or thick", out)

    def test_the_shipped_launch_lints_clean(self):
        self.assertEqual(
            lint(launch_mod.load_launch("triage-failures", REPO / "00-launches")), [])


class TestLaunchValidation(unittest.TestCase):

    def test_a_floor_tier_outside_its_lane_is_rejected(self):
        """Selection would find nothing and report a clean, empty success."""
        from ladder_runner.launch import Launch
        launch = Launch(name="x", capability="x", question="q", lane="thin",
                        floor_tier="cli-opus-4.5", instances=["a"],
                        prompt_template="{instance}")
        self.assertTrue(any("lane" in e for e in launch.validate()))

    def test_an_unknown_objective_is_an_error_not_usd(self):
        """`optimise: speed` silently became usd, which on kirocc scores every
        rung at zero and makes the ladder meaningless."""
        text = TestLint.HEAD.format(
            lane="thin", floor="haiku-4.5", gate="script", attempts=1, ret="{}")
        launch = parse(text.replace("max_dispatches: 20",
                                    "max_dispatches: 20\noptimise: speed"), "x")
        self.assertTrue(any("optimise" in e for e in launch.validate()))
        self.assertEqual(parse(text.replace("max_dispatches: 20",
                                            "max_dispatches: 20\noptimise: Seconds"),
                               "x").weights, {"w_usd": 0.0, "w_seconds": 1.0})

    def test_an_instance_keeps_its_own_dashes(self):
        """`strip("- ")` took dashes off both ends of the instance text, so
        "-1 is out of range -" reached the agent as "1 is out of range"."""
        text = TestLint.HEAD.format(
            lane="thin", floor="haiku-4.5", gate="script", attempts=1, ret="{}")
        launch = parse(text.replace("- alpha", "- -1 is out of range -\n-  --flag"),
                       "x")
        self.assertEqual(launch.instances, ["-1 is out of range -", "--flag"])

    def test_irreversible_work_requires_the_full_gate(self):
        from ladder_runner.launch import Launch
        launch = Launch(name="x", capability="x", question="q", lane="thin",
                        floor_tier="opus-5", risk_class="irreversible",
                        gate="script", instances=["a"], prompt_template="{instance}")
        self.assertTrue(any("irreversible" in e for e in launch.validate()))

    def test_an_irreversible_run_never_explores(self):
        """`ladder plan` said "exploration disabled" for irreversible work, but
        `execute()` never passed that on, so the run trialled cheaper rungs
        on work that cannot be taken back. The reversible run with the same
        seed shows exploration would otherwise fire."""
        explored = {}
        for risk in ("reversible", "irreversible"):
            with _scratch_workspace():
                explored[risk] = _execute(
                    name=risk, instances=[f"i{n}" for n in range(40)],
                    dispatcher_name="mock", risk_class=risk, gate_level="full",
                    weights={"w_usd": 0, "w_seconds": 1},
                    dispatcher_kwargs={"defect_rate": 0.0, "stubborn_rate": 0.0},
                    stop=Stop(max_dispatches=200)).explored
        self.assertGreater(explored["reversible"], 0)
        self.assertEqual(explored["irreversible"], 0)

    def test_an_irreversible_launch_refuses_a_lower_gate_override(self):
        """`--gate script` on an irreversible launch ran gate 1 only. The
        launch file must declare gate: full; the override went around it."""
        launch = "---\nrisk_class: irreversible\n" + TestLint.HEAD.format(
            lane="thin", floor="haiku-4.5", gate="full", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')[4:]
        for gate in ("script", "checkable"):
            code, out, err = _cli("run", "probe", "--gate", gate,
                                  launches={"probe": launch})
            self.assertEqual(code, 2, gate)
            self.assertEqual(len(err.strip().splitlines()), 1, err)
            self.assertIn("irreversible", err)
            self.assertNotIn("dispatched", out)

    def test_execute_itself_refuses_irreversible_work_below_the_full_gate(self):
        """Only the CLI checked the gate, so a direct `execute()` call ran
        irreversible work at gate 1 and wrote its run record."""
        for gate in ("script", "checkable"):
            builds = unittest.mock.Mock(side_effect=AssertionError("built"))
            with _scratch_workspace() as root, \
                 unittest.mock.patch.object(dispatch_mod, "get", builds), \
                 unittest.mock.patch.object(gate_mod, "for_tier", builds):
                with self.assertRaisesRegex(ValueError, "irreversible"):
                    _execute(risk_class="irreversible", gate_level=gate,
                             dispatcher_name="mock")
                self.assertEqual(list(root.rglob("*")), [], gate)

    def test_cheaper_passing_history_never_routes_irreversible_work_below_its_floor(self):
        """Turning exploration off left promotion on: a capability with passing
        history on a cheaper rung, earned while it was reversible, settled
        there once declared irreversible."""
        floor_and_up = {"sonnet-5", "opus-5", "opus-4.5"}
        rows = [Outcome("c", "haiku-4.5", "pass", "pass")] * 40
        decision = choose("c", lane="thin", floor_tier="sonnet-5", outcomes=rows,
                          rng=random.Random(0), explore=False,
                          weights={"w_usd": 0, "w_seconds": 1})
        self.assertIn(decision.tier, floor_and_up)
        with _scratch_workspace():
            for row in rows:
                policy_mod.record(dataclasses.replace(row))
            result = _execute(instances=[f"i{n}" for n in range(10)],
                              dispatcher_name="mock", gate_level="full",
                              risk_class="irreversible",
                              weights={"w_usd": 0, "w_seconds": 1},
                              dispatcher_kwargs={"defect_rate": 0.0,
                                                 "stubborn_rate": 0.0})
            tiers_run = {o.tier for o in policy_mod.load()
                         if o.run_id == result.run_id}
        self.assertTrue(tiers_run)
        self.assertLessEqual(tiers_run, floor_and_up)

    def test_irreversible_work_never_explores_a_cheaper_rung(self):
        """Exploration is a controlled experiment, and an experiment you cannot
        undo is not controlled."""
        rows = [Outcome("c", "haiku-4.5", "pass", "pass")] * 40
        seen = {choose("c", lane="thin", floor_tier="opus-5", outcomes=rows,
                       rng=random.Random(i), explore=False,
                       weights={"w_usd": 0, "w_seconds": 1}).exploring
                for i in range(40)}
        self.assertEqual(seen, {False})


class TestNoWeakJudgeOnStrongWork(unittest.TestCase):
    """Gate 3 refuses a weaker verifier rather than falling back to one.

    Verification skill tracks the verifier's own generation ability, and errors
    from a STRONGER generator are the hardest to detect because they are
    internally consistent and wrong (arXiv:2509.17995). A weaker judge does not
    give a weaker gate; it gives a gate that passes exactly what it was
    installed to catch.
    """

    def test_the_top_rung_has_no_admissible_judgment_verifier(self):
        self.assertIsNone(ModelVerifier(JUDGMENT).pick("opus-5"))

    def test_a_weaker_cross_family_rung_is_never_chosen_for_judgment(self):
        for tier in tiers.LADDER:
            chosen = ModelVerifier(JUDGMENT).pick(tier.name)
            if chosen is not None:
                self.assertLessEqual(
                    tiers.BY_NAME[chosen].rank, tier.rank,
                    f"gate 3 put {chosen} (rank {tiers.BY_NAME[chosen].rank}) "
                    f"on {tier.name} (rank {tier.rank})")

    def test_refusing_routes_to_a_human_and_is_not_retried(self):
        """Retrying changes nothing: no rung on the ladder may judge this. The
        run ignored `retryable` and charged the generator a quality failure:
        three opus-5 instances cost six dispatches and six gate 2 calls, and
        every one was recorded against opus-5."""
        generator = _Replies(_passing)
        verifier = _Replies(lambda work: Return(work, {"ok": True}, "", True))
        with _scratch_workspace(live={"kirocc"}) as root, \
             unittest.mock.patch.object(dispatch_mod, "get", generator), \
             unittest.mock.patch.object(gate_mod, "for_tier", verifier):
            result = _execute(floor_tier="opus-5", gate_level="full",
                              instances=["a", "b", "c"])
            verdicts = {o.verdict for o in policy_mod.load()}
            queue = (root / "30-queries" / "needs-human.md").read_text()
        self.assertEqual(len(generator.calls), 3, "the generator was retried")
        self.assertEqual(len(verifier.calls), 3)
        self.assertEqual((result.unverified, result.quality_failed), (3, 0))
        self.assertEqual(verdicts, {"unverified"})
        self.assertEqual(queue.count("(unverified)"), 3)

    def test_gate_2_may_still_use_a_cheap_rung_on_the_top_rung(self):
        """Checkable claims do not need strength — that is the whole point of
        splitting stage 2 from stage 3."""
        self.assertIsNotNone(ModelVerifier(CHECKABLE).pick("opus-5"))


class TestNoFakeCompletion(unittest.TestCase):
    """Frontier models cheat on repo tasks at ~49-54% (arXiv:2510.20270), and
    most exploits are syntactically visible — so they are caught for free."""

    def _record(self, statement):
        return {"capability": "c", "instance": "i",
                "claims": [{"statement": statement,
                            "evidence": "https://a.example/x"}]}

    def test_placeholder_markers_are_rejected(self):
        from ladder_runner.gate import check_no_fake_completion
        for marker in ("TODO: finish this", "added test.skip for now",
                       "raise NotImplementedError", "FIXME later",
                       "a stub implementation", "will implement later"):
            self.assertTrue(check_no_fake_completion(self._record(marker)),
                            f"not caught: {marker}")

    def test_honest_work_passes(self):
        from ladder_runner.gate import check_no_fake_completion
        self.assertEqual(
            check_no_fake_completion(self._record("replaced the loop with a map")),
            [])

    def test_it_runs_inside_gate_1(self):
        errors = check_shape(self._record("TODO: implement the branch"))
        self.assertTrue(any("placeholder" in e for e in errors))

    def test_artifact_text_is_scanned_too(self):
        from ladder_runner.gate import check_no_fake_completion
        self.assertTrue(check_no_fake_completion(
            self._record("implemented the parser"),
            artifact_text="def parse():\n    raise NotImplementedError"))


class TestLowConfidenceDeferral(unittest.TestCase):
    """The one admissible use of self-reported confidence: low escalates,
    high means nothing (arXiv:2412.14737, arXiv:2604.01457)."""

    def _ret(self, confidence):
        return Return(Work("c", "i", "p", "haiku-4.5"),
                      {"capability": "c", "instance": "i",
                       "claims": [{"statement": "s",
                                   "evidence": "https://a.example/x"}],
                       "confidence": confidence}, "", True)

    def test_low_confidence_defers(self):
        verdict = run_gate(self._ret(0.3))
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.failure_class, "deferred")

    def test_high_confidence_grants_nothing_extra(self):
        """A confident answer passes because it passed the gates, not because
        it was confident."""
        self.assertTrue(run_gate(self._ret(0.99)).ok)

    def test_high_confidence_cannot_rescue_a_failing_record(self):
        bad = Return(Work("c", "i", "p", "haiku-4.5"),
                     {"capability": "c", "instance": "i", "claims": [],
                      "confidence": 1.0}, "", True)
        self.assertFalse(run_gate(bad).ok)

    def test_policy_reports_deferred_and_unverified_apart_from_transport(self):
        """`ladder policy` printed deferrals as transport, so an operator
        reading it saw an outage where the agents had said they were unsure."""
        rows = ([Outcome("c", "haiku-4.5", "deferred", "deferred")] * 2
                + [Outcome("c", "haiku-4.5", "unverified", "judgment")] * 3
                + [Outcome("c", "haiku-4.5", "transport", "script")]
                + [Outcome("c", "haiku-4.5", "pass", "pass")] * 4)
        cell, = policy_mod.report(rows)[0]["tiers"]
        self.assertEqual((cell["transport"], cell["deferred"], cell["unverified"]),
                         (1, 2, 3))
        self.assertEqual((cell["trials"], cell["rate"]), (4, 1.0))

    def test_deferral_is_not_counted_against_the_rung(self):
        """Punishing an honest low-confidence signal would train the next model
        to overclaim — the one failure this gate cannot detect."""
        rows = ([Outcome("c", "haiku-4.5", "deferred", "deferred")] * 20
                + [Outcome("c", "haiku-4.5", "pass", "pass")] * 12)
        cell = tally(rows)[("c", "haiku-4.5")]
        self.assertEqual(cell.trials, 12)
        self.assertEqual(cell.rate, 1.0)


class TestNoModuleLevelPathDefaults(unittest.TestCase):
    """Every writer resolves its path at CALL time, not at import.

    A module-level default freezes the path when the module is imported, so a
    caller that redirects it writes to the real file while believing it wrote to
    its own. This is not a test-only nuisance: it silently appended simulated
    failures to the real `needs-human.md`, which is the one file a human writes
    decisions in. A queue full of things that never happened is a log, and logs
    do not get read.
    """

    WRITERS = [("ladder_runner.gate", "escalate"),
               ("ladder_runner.policy", "record"),
               ("ladder_runner.policy", "load"),
               ("ladder_runner.substrate", "write_health"),
               ("ladder_runner.substrate", "read_health"),
               ("ladder_runner.substrate", "available")]

    def test_no_writer_binds_its_path_at_import(self):
        import importlib
        import inspect
        for module_name, function_name in self.WRITERS:
            module = importlib.import_module(module_name)
            parameter = inspect.signature(
                getattr(module, function_name)).parameters.get("path")
            if parameter is None:
                continue
            self.assertIsNone(
                parameter.default,
                f"{module_name}.{function_name} binds `path` at import "
                f"({parameter.default!r}); redirecting the module global will "
                f"not affect it")

    def test_escalate_honours_a_redirected_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            redirected = pathlib.Path(tmp) / "30-queries" / "needs-human.md"
            with unittest.mock.patch.object(workspace_mod, "_pinned", pathlib.Path(tmp)):
                verdict = run_gate(Return(
                    Work("c", "i", "p", "haiku-4.5"),
                    {"capability": "c", "instance": "i", "claims": []}, "", True))
                written = gate_mod.escalate([verdict], "test-run")
            self.assertEqual(written, 1)
            self.assertTrue(redirected.exists(),
                            "escalate wrote somewhere other than the redirect")
            self.assertIn("test-run", redirected.read_text())


class TestDeferralReachesTheHumanQueueAtTheTop(unittest.TestCase):
    """A record still unsure on the strongest rung is a person's decision."""

    def test_deferral_at_the_top_of_the_ladder_is_queued(self):
        with tempfile.TemporaryDirectory() as tmp:
            redirected = pathlib.Path(tmp) / "30-queries" / "needs-human.md"
            with unittest.mock.patch.object(workspace_mod, "_pinned", pathlib.Path(tmp)):
                verdict = run_gate(Return(
                    Work("c", "i", "p", "opus-5"),
                    {"capability": "c", "instance": "i",
                     "claims": [{"statement": "s", "evidence": "https://a.example/x"}],
                     "confidence": 0.2}, "", True))
                self.assertEqual(verdict.failure_class, "deferred")
                self.assertEqual(gate_mod.escalate([verdict], "top"), 1)
            self.assertIn("confidence", redirected.read_text())


class TestLaneAwareAvailability(unittest.TestCase):
    """A live surface somewhere is not a live surface in YOUR lane.

    Checking only "is anything up" dispatches a thin-lane launch into a dead
    proxy and files every 502 as a transport failure — a whole sweep spent
    rediscovering what the probe already recorded.
    """

    def test_choose_refuses_when_the_lane_has_no_live_surface(self):
        """The refusal used to carry the floor as its tier, which the run
        dispatched: a "no" that still sent the work."""
        decision = choose("c", lane="thin", floor_tier="sonnet-5", outcomes=[],
                          rng=random.Random(0), available={"claude-cli"})
        self.assertIsNone(decision.tier)
        self.assertIn("no rung", decision.why)
        replies = _Replies(_passing)
        with _scratch_workspace(live={"claude-cli"}), \
             unittest.mock.patch.object(dispatch_mod, "get", replies):
            result = _execute(lane="thin", floor_tier="sonnet-5")
        self.assertEqual(replies.calls, [])
        self.assertEqual(result.dispatched, 0)

    def test_a_lane_with_a_live_surface_still_selects(self):
        decision = choose("c", lane="thick", floor_tier="cli-sonnet-4.5",
                          outcomes=[], rng=random.Random(0),
                          available={"claude-cli"})
        self.assertEqual(tiers.BY_NAME[decision.tier].surface, "claude-cli")

    def test_lanes_do_not_share_surfaces(self):
        """If they ever did, the check above would silently stop meaning
        anything."""
        thin = {t.surface for t in tiers.in_lane("thin")}
        thick = {t.surface for t in tiers.in_lane("thick")}
        self.assertEqual(thin & thick, set())


class TestCleanKeepsDocumentation(unittest.TestCase):
    """`ladder clean` removes generated artifacts and never a README.

    The shell one-liner this replaces — `rm -rf 40-runs/*.md 10-returns/*` —
    also deleted the README documenting each directory, and `git add -A` then
    staged the deletion silently. It happened twice in this repo before anyone
    noticed, which is exactly how a directory ends up unexplained.
    """

    def test_clean_spares_readmes_and_removes_the_rest(self):
        from ladder_runner.workspace import clean
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for directory in ("10-returns", "40-runs", "20-graph", "30-queries"):
                (root / directory).mkdir()
                (root / directory / "README.md").write_text("# docs\n")
            (root / "10-returns" / "run-1").mkdir()
            (root / "10-returns" / "run-1" / "a.json").write_text("{}")
            (root / "40-runs" / "run-1.md").write_text("# run\n")
            (root / "20-graph" / "outcomes.jsonl").write_text("{}\n")
            (root / "30-queries" / "needs-human.md").write_text("# queue\n")

            removed = clean(root)

            for directory in ("10-returns", "40-runs", "20-graph", "30-queries"):
                self.assertTrue((root / directory / "README.md").exists(),
                                f"clean deleted {directory}/README.md")
            self.assertFalse((root / "10-returns" / "run-1").exists())
            self.assertFalse((root / "40-runs" / "run-1.md").exists())
            self.assertFalse((root / "20-graph" / "outcomes.jsonl").exists())
            self.assertEqual(len(removed), 3)

    def test_clean_keeps_the_human_decisions_file(self):
        """`ladder clean` deleted 30-queries/needs-human.md, where people write
        their decisions. It is gitignored, so the loss could not be undone."""
        with tempfile.TemporaryDirectory() as tmp:
            queue = pathlib.Path(tmp) / "30-queries" / "needs-human.md"
            queue.parent.mkdir()
            queue.write_text("# needs-human\n\n**Decision:** keep the floor\n")
            removed = clean(pathlib.Path(tmp))
            self.assertTrue(queue.exists())
            self.assertIn("keep the floor", queue.read_text())
        self.assertEqual(removed, [])

    def test_clean_resolves_its_root_at_call_time(self):
        """A module-level default would bind at import and clean the real
        workspace instead — the same defect already found in gate.escalate()."""
        import inspect
        from ladder_runner.workspace import clean
        self.assertIsNone(inspect.signature(clean).parameters["root"].default)

    def test_clean_is_idempotent(self):
        from ladder_runner.workspace import clean
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(clean(pathlib.Path(tmp)), [])



class TestSubscriptionSurfaces(unittest.TestCase):
    """agy and opencode: what each one did before its adapter stopped it."""

    def _proc(self, stdout="", returncode=0):
        import types
        return types.SimpleNamespace(stdout=stdout, stderr="",
                                     returncode=returncode)

    # --- the ladder -------------------------------------------------------

    def test_a_rung_on_a_multi_family_surface_carries_its_models_family(self):
        """agy serves Claude Opus beside Gemini; opencode-go serves
        claude-haiku-5-5 and gpt-6-luna beside DeepSeek. A Claude model declared
        under the surface's usual family would pass counter_family() as a
        verifier of Claude work: same-family verification under a
        cross-family name."""
        for tier in tiers.LADDER:
            if tier.surface in tiers.MULTI_FAMILY_SURFACES:
                self.assertEqual(tiers.family_of(tier.model), tier.family,
                                 f"{tier.name} ({tier.model})")

    def test_every_claude_cli_rung_has_a_peer_judge(self):
        """The reason agy is on the ladder. Before it, gate 3 refused at every
        thick floor and `gate: full` there was a route to the human queue."""
        for name in ("cli-opus-4.5", "cli-sonnet-4.5", "cli-haiku-4.5"):
            judge = ModelVerifier(JUDGMENT).pick(name)
            self.assertIsNotNone(judge, name)
            self.assertNotEqual(tiers.BY_NAME[judge].family, "claude")
            self.assertLessEqual(tiers.BY_NAME[judge].rank,
                                 tiers.BY_NAME[name].rank)

    def test_agy_rungs_stay_verifier_only(self):
        """agy has no switch that makes it read-only — `--mode plan` refused a
        shell command and wrote the file anyway. Until a write guard exists,
        an agy rung that generated would either hold the repo writable or run
        without it."""
        for tier in tiers.LADDER:
            if tier.surface == "agy":
                self.assertTrue(tier.verifier_only, tier.name)

    def test_agy_refuses_a_generating_rung_without_spawning(self):
        """The second lock on the same door, for the day someone flips the
        flag: the adapter refuses, and refuses before anything runs."""
        import dataclasses as _dc
        from unittest import mock
        rogue = _dc.replace(tiers.BY_NAME["agy-gemini-3.1-pro"],
                            name="agy-rogue", verifier_only=False)
        with mock.patch.dict(tiers.BY_NAME, {"agy-rogue": rogue}), \
             mock.patch.object(dispatch_mod.subprocess, "run") as run:
            ret = dispatch_mod.AgyDispatcher()._one(
                Work("c", "i", "p", "agy-rogue"), "p")
        run.assert_not_called()
        self.assertTrue(ret.inadmissible)
        self.assertFalse(ret.transport_error)

    def test_agy_never_sees_the_repo(self):
        """It runs in a fresh empty directory that is gone when it returns, so
        a write it was never supposed to make has nowhere to land."""
        import json, os
        from unittest import mock
        seen = {}

        def fake_run(argv, **kwargs):
            seen.update(kwargs, listing=os.listdir(kwargs["cwd"]))
            return self._proc(json.dumps({
                "status": "SUCCESS", "response": '{"ok": true}',
                "usage": {"input_tokens": 14_000, "cache_read_tokens": 500}}))

        with mock.patch.object(dispatch_mod.shutil, "which", return_value="/x/agy"), \
             mock.patch.object(dispatch_mod.subprocess, "run", side_effect=fake_run):
            ret = dispatch_mod.AgyDispatcher(cwd=os.getcwd())._one(
                Work("gate:judgment", "i", "", "agy-gemini-3.1-pro"), "p")
        self.assertTrue(ret.ok, ret.error)
        self.assertEqual(ret.record, {"ok": True})
        self.assertEqual(ret.tokens_in, 14_500)
        self.assertEqual(seen["listing"], [])
        self.assertNotEqual(os.path.realpath(seen["cwd"]),
                            os.path.realpath(os.getcwd()))
        self.assertFalse(os.path.exists(seen["cwd"]))

    def test_no_subscription_cli_inherits_stdin(self):
        """`opencode run` with stdin inherited from a non-terminal parent waits
        on it and never answers. That is a timeout, filed as transport and
        excluded from the pass rate: the surface looks dead, not wrong — which
        is how it was recorded in docs/principles.md §4. The probes run the
        same CLIs, and three of them inherited stdin."""
        import json, subprocess
        from unittest import mock
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv[0], kwargs.get("stdin")))
            if argv[0] == "agy":
                return self._proc(json.dumps({"status": "SUCCESS",
                                              "response": "{}", "usage": {}}))
            return self._proc("")

        with mock.patch.object(dispatch_mod.shutil, "which", return_value="/x"), \
             mock.patch.object(dispatch_mod.subprocess, "run", side_effect=fake_run):
            dispatch_mod.AgyDispatcher()._one(
                Work("c", "i", "p", "agy-gemini-3.1-pro"), "p")
            dispatch_mod.OpencodeDispatcher()._one(
                Work("c", "i", "p", "oc-deepseek-v4-flash"), "p")
            dispatch_mod.ClaudeCliDispatcher()._one(
                Work("c", "i", "p", "cli-haiku-4.5"), "p")
            dispatch_mod.CopilotDispatcher()._one(
                Work("c", "i", "p", "copilot-auto"), "p")
            dispatched, calls[:] = list(calls), []
            substrate_mod.probe_claude_cli()
            substrate_mod.probe_copilot()
            substrate_mod.probe_agy()
            substrate_mod.probe_opencode()
            substrate_mod.probe_cli("codex", ["codex", "exec", "Say OK"],
                                "thick", [], 0)
        self.assertEqual({binary for binary, _ in dispatched},
                         {"agy", "opencode", "claude", "copilot"})
        self.assertEqual({binary for binary, _ in calls},
                         {"agy", "opencode", "claude", "copilot", "codex"})
        for binary, stdin in dispatched + calls:
            self.assertEqual(stdin, subprocess.DEVNULL, binary)

    def test_an_unexpected_reply_does_not_crash_the_probe(self):
        """`probe_claude_cli` raised on `[]`, `probe_opencode` on a null text
        part, `probe_copilot` on a result whose data is a list, and
        `probe_kirocc` on a catalog or reply of the wrong shape. One bad
        surface took `ladder probe` down and lost every surface's result."""

        def probe_with(stdout, probe):
            with mock.patch.object(dispatch_mod.shutil, "which", return_value="/x"), \
                 mock.patch.object(dispatch_mod.subprocess, "run",
                                   return_value=self._proc(stdout)):
                return probe()

        surfaces = [
            probe_with("[]", substrate_mod.probe_claude_cli),
            probe_with(json.dumps({"type": "text", "part": {"text": None}}),
                       substrate_mod.probe_opencode),
            probe_with(json.dumps({"type": "result", "data": [1]}),
                       substrate_mod.probe_copilot),
        ]
        for catalog, reply in (([], None),
                               ({"data": [{"id": "claude-haiku-4.5"}]},
                                {"content": [{"text": None}]})):
            with mock.patch.object(substrate_mod, "_http_json",
                                   side_effect=[catalog, reply]):
                surfaces.append(substrate_mod.probe_kirocc())
        for surface in surfaces:
            self.assertFalse(surface.available, surface.name)
            self.assertTrue(surface.detail, surface.name)

    # --- claude -p -----------------------------------------------------------

    def _claude(self, stdout, returncode=0):
        with mock.patch.object(dispatch_mod.shutil, "which", return_value="/x"), \
             mock.patch.object(dispatch_mod.subprocess, "run",
                               return_value=self._proc(stdout, returncode)):
            return dispatch_mod.ClaudeCliDispatcher()._one(
                Work("c", "i", "p", "cli-haiku-4.5"), "p")

    def test_claude_gets_a_fixed_tool_set_no_mcp_and_no_project_settings(self):
        """`--allowed-tools` only decides which tools run without a prompt.
        Configured MCP servers and the target repo's project settings and
        hooks still loaded into an unattended `claude -p`."""
        argv = dispatch_mod.ClaudeCliDispatcher()._command("p", "m")

        def value(flag):
            return argv[argv.index(flag) + 1]

        self.assertEqual(value("--tools"),
                         "Read,Glob,Grep,WebSearch,WebFetch,ToolSearch")
        self.assertIn("--strict-mcp-config", argv)
        self.assertNotIn("--mcp-config", argv)
        self.assertEqual(value("--setting-sources"), "user")
        self.assertEqual(value("--permission-prompts"), "none")

    def test_claude_spend_is_read_before_a_failed_exit_returns(self):
        """A non-zero exit returned before the envelope was read, so the
        dispatch's reported spend never reached the run record (invariant 6)."""
        ret = self._claude(json.dumps({"total_cost_usd": 0.05, "result": "",
                                       "usage": {"input_tokens": 22_800}}), 1)
        self.assertTrue(ret.transport_error)
        self.assertAlmostEqual(ret.cost_usd, 0.05)
        self.assertEqual(ret.tokens_in, 22_800)

    def test_a_claude_reply_that_is_not_an_object_does_not_raise(self):
        """A JSON array raised AttributeError on `.get`, which the pool then
        filed as transport with the exception's text as the reason."""
        ret = self._claude("[]")
        self.assertTrue(ret.transport_error)
        self.assertIn("json object", ret.error)

    def test_a_null_token_count_is_zero_not_a_crash(self):
        """kirocc and claude -p can report a token count as null. It reached
        the loop's `tokens_in +=` as None and the run died with a TypeError."""
        body = {"content": [{"type": "text", "text": '{"a": 1}'}],
                "usage": {"input_tokens": None}}
        response = mock.MagicMock()
        response.__enter__.return_value = io.BytesIO(json.dumps(body).encode())
        with mock.patch.object(dispatch_mod.urllib.request, "urlopen",
                               return_value=response):
            thin = dispatch_mod.KiroccDispatcher()._one(
                Work("c", "i", "p", "haiku-4.5"), "p")
        thick = self._claude(json.dumps({
            "result": '{"a": 1}', "total_cost_usd": 0.05,
            "usage": {"input_tokens": 3, "cache_read_input_tokens": None,
                      "cache_creation_input_tokens": 22_000}}))
        self.assertEqual((thin.ok, thin.tokens_in), (True, 0))
        self.assertEqual((thick.ok, thick.tokens_in), (True, 22_003))

    # --- opencode -----------------------------------------------------------

    def _opencode(self, stdout, export, tier="oc-deepseek-v4-flash"):
        import json
        from unittest import mock
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            if argv[1:3] == ["session", "export"]:
                return self._proc(json.dumps(export))
            return self._proc(stdout)

        with mock.patch.object(dispatch_mod.shutil, "which", return_value="/x"), \
             mock.patch.object(dispatch_mod.subprocess, "run", side_effect=fake_run):
            ret = dispatch_mod.OpencodeDispatcher()._one(Work("c", "i", "p", tier), "p")
        return ret, calls

    @staticmethod
    def _stream(*steps):
        import json
        rows = []
        for texts in steps:
            rows.append({"type": "step_start", "sessionID": "ses_1", "part": {}})
            rows += [{"type": "text", "sessionID": "ses_1", "part": {"text": t}}
                     for t in texts]
        return "\n".join(json.dumps(r) for r in rows)

    @staticmethod
    def _export(model="deepseek-v4-flash", cost=0.0002):
        return {"info": {"model": {"id": model}, "cost": cost,
                         "tokens": {"input": 6, "cache": {"read": 0, "write": 1343}}}}

    def test_opencode_runs_read_only_on_a_private_server(self):
        """Through the user's background service, the injected config is
        ignored: an unattended dispatch wrote a file, ran a shell command and
        called an MCP tool in write mode. `--standalone` plus a deny-all
        config is what left only read, glob and grep."""
        import json
        _, calls = self._opencode(self._stream(['{"a": 1}']), self._export())
        argv, kwargs = calls[0]
        self.assertIn("--standalone", argv)
        permissions = json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"])["permission"]
        self.assertEqual(permissions["*"], "deny")
        allowed = {tool for tool, rule in permissions.items() if rule == "allow"}
        self.assertTrue(allowed <= {"read", "grep", "glob", "list"}, allowed)
        # The export that reads the spend runs under the same lock.
        self.assertIn("--standalone", calls[1][0])
        self.assertEqual(calls[1][1]["env"]["OPENCODE_CONFIG_CONTENT"],
                         kwargs["env"]["OPENCODE_CONFIG_CONTENT"])

    def test_opencode_spend_is_read_from_the_session(self):
        """The event stream does not reliably carry a final step_finish, so
        reading usage from it would under-report the run record in silence."""
        ret, _ = self._opencode(self._stream(['{"a": 1}']), self._export(cost=0.0042))
        self.assertTrue(ret.ok, ret.error)
        self.assertAlmostEqual(ret.cost_usd, 0.0042)
        self.assertEqual(ret.tokens_in, 1_349)

    def test_an_opencode_answer_from_another_family_is_refused(self):
        """The model is pinned with -m, but opencode-go also serves Claude. A
        substituted answer filed under a DeepSeek rung would be the same
        family checking itself under another family's name."""
        ret, _ = self._opencode(self._stream(['{"a": 1}']),
                                self._export(model="claude-haiku-5-5"))
        self.assertFalse(ret.ok)
        self.assertTrue(ret.inadmissible)
        self.assertFalse(ret.transport_error)
        self.assertIn("claude-haiku-5-5", ret.error)

    def test_a_substituted_generator_answer_is_transport_not_the_rungs_failure(self):
        """The refused answer has no record, so gate 1 filed it `malformed`:
        a family the rung never asked for was counted against its pass rate,
        and never retried."""
        substituted = _Replies(lambda work: Return(
            work, None, "", False, "opencode answered from 'claude-haiku-5-5'",
            inadmissible=True))
        with _scratch_workspace(live={"opencode"}), \
             unittest.mock.patch.object(dispatch_mod, "get", substituted):
            result = _execute(lane="thick", floor_tier="oc-deepseek-v4-pro")
            verdicts = {o.verdict for o in policy_mod.load()}
        self.assertEqual((result.transport_failed, result.malformed), (2, 0))
        self.assertEqual(len(substituted.calls), 2, "it was not retried")
        self.assertEqual(verdicts, {"transport"})

    def test_an_opencode_answer_without_a_model_id_is_accepted_but_noted(self):
        """The model is pinned, so a missing id is accepted, but the family
        check did not run. An export without a model, or with a blank id, or a
        stream without a session, said nothing about it in the run record."""
        no_session = json.dumps({"type": "text", "part": {"text": '{"a": 1}'}})
        for name, stdout, export in (
                ("no model", self._stream(['{"a": 1}']),
                 {"info": {"cost": 0.0002, "tokens": {"input": 6}}}),
                ("empty id", self._stream(['{"a": 1}']), self._export("")),
                ("blank id", self._stream(['{"a": 1}']), self._export("  ")),
                ("no session", no_session, self._export())):
            ret, _ = self._opencode(stdout, export)
            self.assertTrue(ret.ok, name)
            self.assertIn("model unknown", ret.error or "", name)
            self.assertIsNone(ret.model, name)

    def test_opencode_narration_is_not_the_record(self):
        """Text from a step that ended in a tool call is narration; the record
        is the last step's text."""
        ret, _ = self._opencode(
            self._stream(['let me look {"wrong": true}'], ['{"right": ', 'true}']),
            self._export())
        self.assertEqual(ret.record, {"right": True})

    def test_an_opencode_error_with_no_answer_is_transport(self):
        """A rate limit or auth failure means the model never answered, and
        must not be filed against the rung."""
        import json
        stream = json.dumps({"type": "error", "sessionID": "ses_1",
                             "error": {"name": "APIError", "data": {"statusCode": 429}}})
        ret, _ = self._opencode(stream, self._export())
        self.assertTrue(ret.transport_error, ret.error)

    # --- the prompt and the record -----------------------------------------

    def test_the_claude_tool_note_goes_to_claude_only(self):
        """It tells the agent to call ToolSearch, which exists in Claude Code
        and nowhere else. Sent to opencode it is an instruction to call a tool
        that is not there, and a reply spent on that comes back malformed."""
        work = Work("c", "i", "p", "oc-deepseek-v4-flash")
        common = dict(skill="s", constraints="c", schema_block="{}", lane="thick")
        self.assertNotIn(dispatch_mod.DEFERRED_TOOL_NOTE,
                         dispatch_mod.build_prompt(work, surface="opencode", **common))
        self.assertIn(dispatch_mod.DEFERRED_TOOL_NOTE,
                      dispatch_mod.build_prompt(work, surface="claude-cli", **common))

    def test_subscription_quota_is_not_reported_as_charged(self):
        """claude -p reports `total_cost_usd` on a subscription too, opencode
        reports Go's API-equivalent cost, and copilot's premium requests come
        out of the plan's allowance. Summed under "metered", the run record
        would show dollars no account was charged; copilot's $0.04 was. A rung
        that really is metered still lands under charged."""
        from ladder_runner.run import RunResult, _charge
        metered = dataclasses.replace(tiers.BY_NAME["cli-haiku-4.5"], name="api-haiku",
                              billing="metered")
        result = RunResult(run_id="r")
        with unittest.mock.patch.dict(tiers.BY_NAME, {"api-haiku": metered}):
            for tier, usd in (("oc-deepseek-v4-pro", 0.25), ("copilot-auto", 0.04),
                              ("api-haiku", 0.5)):
                _charge(result, Return(Work("c", "i", "p", tier), {}, "", True,
                                       cost_usd=usd))
        self.assertAlmostEqual(result.quota_usd, 0.29)
        self.assertAlmostEqual(result.cost_usd, 0.5)

    def test_an_agy_return_says_its_spend_is_unknown(self):
        """agy reports no price, so every agy return recorded $0 with nothing
        to say that zero meant "not reported" rather than free."""
        with unittest.mock.patch.object(dispatch_mod.shutil, "which", return_value="/x"), \
             unittest.mock.patch.object(dispatch_mod.subprocess, "run",
                                        return_value=self._proc(json.dumps({
                                            "status": "SUCCESS",
                                            "response": '{"ok": true}'}))):
            ret = dispatch_mod.AgyDispatcher()._one(
                Work("gate:judgment", "i", "", "agy-gemini-3.1-pro"), "p")
        self.assertTrue(ret.ok)
        self.assertEqual(ret.cost_usd, 0.0)
        self.assertIn("spend unknown", ret.error or "")


    # --- review fixes -------------------------------------------------------

    def test_a_verifier_only_floor_is_rejected(self):
        """With no history the policy runs at the declared floor, so a
        verifier-only floor was routed work on its first dispatch — agy
        generating in an empty directory about a repo it cannot see."""
        from ladder_runner.launch import Launch
        for floor in ("agy-gemini-3.1-pro", "copilot-auto"):
            launch = Launch(name="x", capability="x", question="q", lane="thick",
                            floor_tier=floor, instances=["a"],
                            prompt_template="{instance}")
            self.assertTrue(any("verifier-only" in e for e in launch.validate()),
                            floor)

    def test_gate_2_never_goes_to_a_rung_without_the_repo(self):
        """Gate 2 asks whether each `path:line` exists. agy runs in an empty
        directory, so it would reject every honest locator — filed as a
        quality failure against the generator. With agy the only live
        counter-family surface, gate 2 must have no verifier, and lint must
        say so before the run."""
        from ladder_runner.lint import lint
        for tier in tiers.in_lane("thick"):
            picked = ModelVerifier(CHECKABLE).pick(tier.name)
            if picked:
                self.assertFalse(tiers.BY_NAME[picked].judgment_only, tier.name)
        self.assertIsNone(ModelVerifier(CHECKABLE, available={"claude-cli", "agy"})
                          .pick("cli-opus-4.5"))
        text = TestLint.HEAD.format(
            lane="thick", floor="cli-opus-4.5", gate="checkable", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        from ladder_runner.launch import parse
        with TestLint()._health({"claude-cli": True, "agy": True,
                                 "copilot": False, "opencode": False}):
            findings = lint(parse(text, "probe"))
        self.assertTrue(any("judgment-only" in f for f in findings), findings)

    def test_the_cheapest_admissible_judge_is_chosen(self):
        """Rank ties used to break by LADDER order, so a $0.0002 opencode
        return was judged by a $0.23 `claude -p` call. Gate 3 still never
        seats a weaker judge; it just stops overpaying for an equal one."""
        judge = ModelVerifier(JUDGMENT).pick("oc-deepseek-v4-flash")
        self.assertNotEqual(judge, "cli-opus-4.5")
        self.assertLessEqual(tiers.BY_NAME[judge].rank,
                             tiers.BY_NAME["oc-deepseek-v4-flash"].rank)
        self.assertEqual(ModelVerifier(JUDGMENT).pick("cli-opus-4.5"),
                         "agy-gemini-3.1-pro")

    def test_an_error_after_narration_is_transport_not_the_narration(self):
        """The final step died on a 429. Keeping the last step that said
        anything handed back the narration before it as the record, and the
        outage was filed against the rung as a quality failure."""
        import json
        rows = [
            {"type": "step_start", "sessionID": "ses_1", "part": {}},
            {"type": "text", "sessionID": "ses_1",
             "part": {"text": 'checking {"wrong": true}'}},
            {"type": "step_start", "sessionID": "ses_1", "part": {}},
            {"type": "error", "sessionID": "ses_1",
             "error": {"name": "APIError", "data": {"statusCode": 429}}},
        ]
        ret, _ = self._opencode("\n".join(json.dumps(r) for r in rows),
                                self._export())
        self.assertTrue(ret.transport_error, ret.error)
        self.assertIsNone(ret.record)

    def test_opencode_runs_a_dedicated_agent_that_denies_each_mutating_tool(self):
        """Measured: a top-level deny was undone by the target repo's own
        opencode.json granting `agent.build` bash and edit. This checks the
        dispatch's answer to that, the argv and the injected config: it selects
        a dedicated agent whose permissions deny each mutating tool by name.
        Whether opencode then honours it over a repo's config is opencode's
        behaviour, which only a live run can show."""
        import json
        from ladder_runner.substrate import OPENCODE_AGENT
        _, calls = self._opencode(self._stream(['{"a": 1}']), self._export())
        argv, kwargs = calls[0]
        self.assertEqual(argv[argv.index("--agent") + 1], OPENCODE_AGENT)
        config = json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
        agent = config["agent"][OPENCODE_AGENT]["permission"]
        for tool in ("bash", "edit", "write", "patch", "webfetch", "task"):
            self.assertEqual(agent[tool], "deny", tool)

    def test_an_unreadable_opencode_spend_is_said_not_zeroed(self):
        """The model was reached; a failed export would otherwise record the
        dispatch as free, and skip the family check without a word."""
        ret, _ = self._opencode(self._stream(['{"a": 1}']), "not json at all")
        self.assertTrue(ret.ok)
        self.assertIn("spend unknown", ret.error or "")
        self.assertIn("model unknown", ret.error or "")
        self.assertIsNone(ret.model)

    def test_the_answering_model_is_recorded_when_the_surface_reports_it(self):
        """dispatch.py told readers to check the run record for which model
        answered, but `Return` had nowhere to put it."""
        ret, _ = self._opencode(self._stream(['{"a": 1}']), self._export())
        self.assertEqual(ret.model, "deepseek-v4-flash")
        copilot = TestCopilotSurface()._run(TestCopilotSurface()._events())
        self.assertEqual(copilot.model, "gpt-5.6-luna")
        response = unittest.mock.MagicMock()
        response.__enter__.return_value = io.BytesIO(json.dumps({
            "model": "claude-haiku-4.5",
            "content": [{"type": "text", "text": '{"a": 1}'}]}).encode())
        with unittest.mock.patch.object(dispatch_mod.urllib.request, "urlopen",
                                        return_value=response):
            thin = dispatch_mod.KiroccDispatcher()._one(
                Work("c", "i", "p", "haiku-4.5"), "p")
        self.assertEqual(thin.model, "claude-haiku-4.5")

    def test_verifier_spend_reaches_the_run_record(self):
        """Gate calls spend — gate 3 on claude-cli work is a 14.5k-token agy
        call — and none of it reached RunResult. Invariant 6."""
        from unittest import mock
        from ladder_runner import gate as gate_mod

        class Paid:
            def run(self, items):
                (work, _), = items
                return [Return(work, {"ok": True}, "", True, cost_usd=0.03,
                               tokens_in=14_500)]

        verifier = ModelVerifier(JUDGMENT)
        gen = Return(Work("c", "i", "p", "cli-opus-4.5"),
                     {"capability": "c", "instance": "i", "claims": []}, "", True)
        with mock.patch.object(gate_mod, "for_tier", return_value=Paid()):
            self.assertTrue(verifier(gen).ok)
        spent = verifier.drain()
        self.assertEqual([r.tokens_in for r in spent], [14_500])
        self.assertEqual(verifier.drain(), [])

    def test_a_dispatch_override_narrows_generation_not_verification(self):
        """`--dispatch claude-cli` with an opencode floor handed `claude -p` an
        opencode model id. Under the override only claude-cli rungs generate,
        while the verifier is still picked from every live surface, or the
        cross-family check would be lost."""
        live = {"claude-cli", "opencode", "agy"}
        generator = _Replies(_passing)
        verifier = _Replies(lambda work: Return(work, {"ok": True}, "", True))
        with _scratch_workspace(live=live), \
             unittest.mock.patch.object(dispatch_mod, "get", generator), \
             unittest.mock.patch.object(gate_mod, "for_tier", verifier):
            refused = _execute(name="off", lane="thick",
                               floor_tier="oc-deepseek-v4-pro",
                               dispatcher_name="claude-cli")
            self.assertEqual(generator.calls, [])
            self.assertEqual(refused.unfinished, ["alpha"])
            _execute(name="on", lane="thick", floor_tier="cli-haiku-4.5",
                     dispatcher_name="claude-cli", gate_level="checkable")
        self.assertEqual([work.tier for work, _ in generator.calls],
                         ["cli-haiku-4.5"])
        self.assertEqual([tiers.BY_NAME[work.tier].surface
                          for work, _ in verifier.calls], ["opencode"])

    def test_a_dispatch_override_never_revives_a_dead_surface(self):
        """The override replaced the live set instead of narrowing it, so with
        claude-cli dead and opencode live, `--dispatch claude-cli` still
        dispatched to claude-cli."""
        generator = _Replies(_passing)
        with _scratch_workspace(live={"opencode"}), \
             unittest.mock.patch.object(dispatch_mod, "get", generator):
            result = _execute(lane="thick", floor_tier="cli-haiku-4.5",
                              dispatcher_name="claude-cli")
        self.assertEqual(generator.calls, [])
        self.assertEqual(result.unfinished, ["alpha"])

    def test_an_empty_live_set_is_nothing_live_and_only_no_record_is_unknown(self):
        """A probe that found nothing live left an empty set, which the run
        read as "no health record" and dispatched everywhere."""
        generator = _Replies(_passing)
        with _scratch_workspace(live=set()) as root, \
             unittest.mock.patch.object(dispatch_mod, "get", generator):
            result = _execute()
            health = root / "20-graph" / "substrate.json"
            self.assertIsNone(substrate_mod.available(health))
            health.parent.mkdir(exist_ok=True)
            health.write_text(json.dumps({"surfaces": [
                {"name": "kirocc", "available": False}]}))
            self.assertEqual(substrate_mod.available(health), [])
        self.assertEqual(generator.calls, [])
        self.assertEqual(result.unfinished, ["alpha"])
        self.assertEqual(run_mod._generation_surfaces(None, "claude-cli"),
                         {"claude-cli"})

    def test_an_escalation_off_the_override_surface_is_refused(self):
        """A quality failure climbs to the next rung up, which can be on
        another surface. Under `--dispatch opencode` that rung's model id went
        to `opencode -m`, so the climb is refused and the work left unfinished."""
        failing = _Replies(lambda work: Return(
            work, {"capability": "c", "instance": work.instance, "claims": []},
            "", True))
        with _scratch_workspace(live={"claude-cli", "opencode"}), \
             unittest.mock.patch.object(dispatch_mod, "get", failing):
            result = _execute(lane="thick", floor_tier="oc-deepseek-v4-pro",
                              dispatcher_name="opencode")
        self.assertEqual([work.tier for work, _ in failing.calls],
                         ["oc-deepseek-v4-pro"])
        self.assertEqual(result.unfinished, ["alpha"])
        self.assertTrue(any("not on the --dispatch override" in note
                            for note in result.notes), result.notes)

    def test_dispatch_offers_only_surfaces_that_may_generate(self):
        """`--dispatch copilot` was a choice, and copilot is verifier-only:
        it spawned copilot to generate. opencode, which may, was missing."""
        code, out, _ = _cli("run", "--help")
        self.assertEqual(code, 0)
        self.assertIn("{mock,auto,kirocc,claude-cli,opencode}", out)

    def test_plan_says_when_it_would_dispatch_nothing(self):
        """`choose()` can now refuse; the plan must say so, not crash on a
        rung that does not exist."""
        launch = TestLint.HEAD.format(
            lane="thick", floor="cli-sonnet-4.5", gate="script", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        code, out, _ = _cli("plan", "probe", launches={"probe": launch},
                            health={"claude-cli": False, "opencode": True})
        self.assertEqual(code, 1)
        self.assertIn("would dispatch nothing", out)

    def test_a_health_file_of_the_wrong_shape_is_unreadable_not_a_crash(self):
        """Valid JSON of the wrong shape raised in every reader of the health
        file, where invalid JSON already read as nothing live; and plan and
        lint never said the file was unreadable."""
        launch = TestLint.HEAD.format(
            lane="thin", floor="sonnet-5", gate="script", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        shapes = ("{", "[]", '{"surfaces": null}', '{"surfaces": ["kirocc"]}',
                  '{"surfaces": [{"available": true}]}',
                  '{"surfaces": [{"name": "kirocc", "available": "false"}]}')
        for text in shapes:
            with tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                (root / "00-launches").mkdir()
                (root / "00-launches" / "probe.md").write_text(launch)
                (root / "20-graph").mkdir()
                (root / "20-graph" / "substrate.json").write_text(text)
                self.assertEqual(substrate_mod.available(
                    root / "20-graph" / "substrate.json"), [], text)
                for command in ("plan", "lint"):
                    code, out, _ = _cli(command, "probe", root=root)
                    self.assertEqual(code, 1, (command, text))
                    self.assertIn("is unreadable", out, (command, text))
                    self.assertIn("Re-run `ladder probe`", out, (command, text))

    def test_a_health_path_that_cannot_be_read_is_unreadable_not_a_crash(self):
        """A folder at the health path raised out of plan and lint, where bad
        bytes already read as unreadable. And each read the file twice, once
        for the live set and once for the diagnostic, so the two could
        describe different files."""
        launch = TestLint.HEAD.format(
            lane="thin", floor="sonnet-5", gate="script", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}')
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "00-launches").mkdir()
            (root / "00-launches" / "probe.md").write_text(launch)
            health = root / "20-graph" / "substrate.json"
            health.mkdir(parents=True)
            self.assertEqual(substrate_mod.available(health), [])
            for command in ("plan", "lint"):
                with mock.patch.object(substrate_mod, "read_health",
                                       wraps=substrate_mod.read_health) as reads:
                    code, out, _ = _cli(command, "probe", root=root)
                self.assertEqual(code, 1, command)
                self.assertIn("is unreadable", out, command)
                self.assertEqual(reads.call_count, 1, command)

    def test_a_health_file_cannot_set_the_readers_own_status_flags(self):
        """The reader kept every key of the file next to its own `missing` and
        `corrupt` flags, so a record with no live surface and a `missing` key
        read as "no probe yet", and every rung counted as live again."""
        with tempfile.TemporaryDirectory() as tmp:
            health = pathlib.Path(tmp) / "substrate.json"
            health.write_text(json.dumps({"surfaces": [], "missing": True}))
            self.assertEqual(substrate_mod.available(health), [])
            health.write_text(json.dumps({
                "surfaces": [{"name": "claude-cli", "available": True}],
                "corrupt": True}))
            self.assertNotIn("corrupt", substrate_mod.read_health(health))
            self.assertEqual(substrate_mod.available(health), ["claude-cli"])

    def test_copilot_refuses_the_family_it_is_checking(self):
        """"Not Claude" was the whole guard while every thick generator was
        Claude. Copilot's router answers from GPT, so checking a GPT rung's
        work with it would be same-family verification that passed."""
        import json, types
        from unittest import mock
        rows = [{"type": "assistant.message",
                 "data": {"model": "gpt-5.6-luna", "content": '{"ok": true}',
                          "phase": "final_answer"}},
                {"type": "result", "exitCode": 0, "usage": {"premiumRequests": 1}}]
        proc = types.SimpleNamespace(stdout="\n".join(json.dumps(r) for r in rows),
                                     stderr="", returncode=0)
        work = Work("gate:checkable", "i", "", "copilot-auto",
                    checking_family="gpt")
        with mock.patch.object(dispatch_mod.shutil, "which", return_value="/x"), \
             mock.patch.object(dispatch_mod.subprocess, "run", return_value=proc):
            ret = dispatch_mod.CopilotDispatcher()._one(work, "p")
        self.assertTrue(ret.inadmissible, ret.error)


class TestMetaReview(unittest.TestCase):

    def test_review_reads_run_records_only(self):
        """`ladder review` globbed 40-runs/*.md, which fed it the directory's
        README and its own previous meta-review prompt as if they were runs."""
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "00-launches").mkdir()
            runs = pathlib.Path(tmp) / "40-runs"
            runs.mkdir()
            (runs / "README.md").write_text("README TEXT")
            (runs / "meta-review-prompt.md").write_text("OLD PROMPT")
            (runs / "20261201T000000Z-triage.md").write_text("RUN RECORD")
            code, out, _ = _cli("review", root=pathlib.Path(tmp))
            prompt = (runs / "meta-review-prompt.md").read_text()
        self.assertEqual(code, 0)
        self.assertIn("RUN RECORD", prompt)
        self.assertNotIn("README TEXT", prompt)
        self.assertNotIn("OLD PROMPT", prompt)
        self.assertIn("1 run records", out)


class TestRunLoop(unittest.TestCase):
    """`execute()` end to end, in a scratch workspace, with nothing real behind it."""

    def test_the_dispatch_cap_is_never_exceeded(self):
        """Each batch was sized by the cap, not by what was left of it: five
        instances failing every attempt under a cap of 8 made 10 dispatches."""
        with _scratch_workspace():
            result = _execute(instances=[f"i{n}" for n in range(5)],
                              dispatcher_name="mock",
                              dispatcher_kwargs={"defect_rate": 1.0},
                              stop=Stop(max_dispatches=8, max_attempts=2))
        self.assertEqual(result.dispatched, 8)
        self.assertIn("dispatch cap 8", result.stopped_because)

    def test_every_dispatch_gets_its_own_return_file(self):
        """Files were named by instance slug and attempt only, so instances
        alike in their first 60 characters (or a deferred re-dispatch, which
        keeps its attempt number) overwrote each other, and verifier returns
        were never saved at all."""
        twins = ["x" * 60 + "-a", "x" * 60 + "-b"]
        verifier = _Replies(lambda work: Return(work, {"ok": True}, "", True))
        with _scratch_workspace(live={"kirocc"}) as root, \
             unittest.mock.patch.object(dispatch_mod, "get", _Replies(_passing)), \
             unittest.mock.patch.object(gate_mod, "for_tier", verifier):
            result = _execute(instances=twins, gate_level="checkable")
            paths = sorted((root / "10-returns" / result.run_id).iterdir())
            saved = [json.loads(path.read_text()) for path in paths]
            names = [path.name for path in paths]
        self.assertEqual(len(saved), 4, names)
        self.assertEqual(sorted(r["role"] for r in saved),
                         ["generator", "generator", "verifier", "verifier"])
        self.assertEqual({r["instance"] for r in saved}, set(twins))
        self.assertTrue(all("sonnet-5" in n or "gpt" in n for n in names), names)

    def test_two_runs_in_the_same_second_get_their_own_ids(self):
        """The run id is stamped to the second, so two runs of one launch in
        the same second shared one, and the second's returns and run record
        overwrote the first's."""
        class Frozen(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 5, tzinfo=tz)

        clock = types.SimpleNamespace(datetime=Frozen, timezone=datetime.timezone)
        clean = {"defect_rate": 0.0, "stubborn_rate": 0.0}
        with _scratch_workspace() as root, \
             unittest.mock.patch.object(run_mod, "dt", clock):
            first = _execute(dispatcher_name="mock", dispatcher_kwargs=clean)
            second = _execute(dispatcher_name="mock", dispatcher_kwargs=clean)
            returns = list((root / "10-returns").rglob("*.json"))
            records = list((root / "40-runs").glob("*.md"))
        self.assertEqual(first.run_id, "20261205T000000Z-t")
        self.assertEqual(second.run_id, "20261205T000000Z-t-2")
        self.assertEqual((len(returns), len(records)), (2, 2))

    def test_the_model_and_any_caveat_reach_the_record(self):
        """The answering model was never saved, and a return accepted with a
        caveat (spend unknown, model unknown so the family check was skipped)
        said so only inside 10-returns/, where the run record never looked."""
        caveat = "(spend unknown, model unknown: session export failed)"

        def reply(work):
            ret = _passing(work)
            if work.instance == "alpha":
                ret.model = "deepseek-v4-flash"
            else:
                ret.error = caveat
            return ret

        with _scratch_workspace(live={"opencode"}) as root, \
             unittest.mock.patch.object(dispatch_mod, "get", _Replies(reply)):
            result = _execute(lane="thick", floor_tier="oc-deepseek-v4-flash",
                              instances=["alpha", "beta"])
            record = (root / "40-runs" / f"{result.run_id}.md").read_text()
            saved = {r["instance"]: r for r in (
                json.loads(path.read_text())
                for path in (root / "10-returns" / result.run_id).iterdir())}
        self.assertEqual(saved["alpha"]["model"], "deepseek-v4-flash")
        self.assertIsNone(saved["beta"]["model"])
        self.assertIn(caveat, record)

    def test_a_stop_keeps_what_was_already_unfinished(self):
        """Hitting the cap replaced the unfinished list with what was still
        pending, dropping work that had already run out of attempts."""
        down = _Replies(lambda work: Return(work, None, "", False, "HTTP 502",
                                            transport_error=True))
        with _scratch_workspace(live={"kirocc"}), \
             unittest.mock.patch.object(dispatch_mod, "get", down):
            result = _execute(instances=["a", "b", "c"],
                              stop=Stop(max_dispatches=1, max_attempts=1))
        self.assertEqual(result.unfinished, ["a", "b", "c"])

    def test_both_verifiers_see_the_task_the_generator_saw(self):
        """Gate 2 was sent the record alone, and gate 3 the launch's question
        rather than the prompt the generator answered, so neither could tell
        whether the record answered the task it was given."""
        verifier = _Replies(lambda work: Return(work, {"ok": True}, "", True))
        with _scratch_workspace(live={"claude-cli", "opencode", "agy"}), \
             unittest.mock.patch.object(dispatch_mod, "get", _Replies(_passing)), \
             unittest.mock.patch.object(gate_mod, "for_tier", verifier):
            result = _execute(lane="thick", floor_tier="cli-haiku-4.5",
                              gate_level="full",
                              prompt_for=lambda i: f"Read the module and explain {i}.")
        self.assertEqual(result.passed, 1)
        self.assertEqual([work.capability for work, _ in verifier.calls],
                         ["gate:checkable", "gate:judgment"])
        for work, prompt in verifier.calls:
            self.assertIn("Read the module and explain alpha.", prompt,
                          work.capability)

    def test_a_record_about_another_instance_fails_gate_1(self):
        """`record["instance"]` was never compared with the work's instance,
        so a well-evidenced answer about some other item passed. Whitespace
        is normalised: a re-wrapped instance is the same instance."""
        def record(instance):
            return Return(Work("c", "a  b\nc", "p", "haiku-4.5"),
                          {"capability": "c", "instance": instance,
                           "claims": [{"statement": "s",
                                       "evidence": "https://a.example/x"}]},
                          "", True)
        self.assertFalse(run_gate(record("something else")).ok)
        self.assertFalse(run_gate(record(None)).ok)
        self.assertTrue(run_gate(record("a b c")).ok)

    def test_a_thin_lane_verifier_is_not_asked_whether_a_path_exists(self):
        """Thin-lane verifiers have no repo and no tools. Asked whether each
        cited `path:line` exists, they reject honest locators they cannot
        open, filed against the generator. With the repo, gate 2 still checks
        existence."""
        def prompt_for(generator, available=None):
            verifier = _Replies(lambda work: Return(work, {"ok": True}, "", True))
            with unittest.mock.patch.object(gate_mod, "for_tier", verifier):
                ModelVerifier(CHECKABLE, available=available)(
                    Return(Work("c", "i", "p", generator), {}, "", True))
            (_, prompt), = verifier.calls
            return prompt
        thin = prompt_for("haiku-4.5")
        thick = prompt_for("cli-opus-4.5", available={"claude-cli", "opencode"})
        self.assertNotIn("does not exist", thin)
        self.assertIn("cannot open", thin)
        self.assertIn("does not exist", thick)

    def test_a_mock_run_never_calls_a_real_verifier(self):
        """`--dispatch mock` built a ModelVerifier from the gate level alone, so
        a mock run at `checkable` or `full` started real, paid verifiers while
        the CLI promised it spent nothing."""
        replies = _Replies(lambda work: Return(work, {"ok": True}, "", True))
        clean = {"defect_rate": 0.0, "stubborn_rate": 0.0}
        with _scratch_workspace(live={"kirocc"}) as root, \
             unittest.mock.patch.object(gate_mod, "for_tier", replies):
            for level in ("checkable", "full", "script"):
                result = _execute(name=f"mock-{level}", dispatcher_name="mock",
                                  gate_level=level, dispatcher_kwargs=clean)
                self.assertEqual(result.passed, 1, level)
                self.assertEqual(replies.calls, [], level)
                record = (root / "40-runs" / f"{result.run_id}.md").read_text()
                self.assertIn("gates 2 and 3 skipped", record, level)

    def test_a_mock_run_never_teaches_the_live_policy(self):
        """Mock passes were recorded as ordinary passes under real rung names,
        so twelve free mock passes on a cheap rung promoted it for real work."""
        clean = {"defect_rate": 0.0, "stubborn_rate": 0.0}
        with _scratch_workspace() as root:
            result = _execute(floor_tier="haiku-4.5", dispatcher_name="mock",
                              gate_level="full", dispatcher_kwargs=clean,
                              instances=[f"i{n}" for n in range(policy_mod.MIN_SAMPLES)])
            rows = (root / "20-graph" / "outcomes.jsonl").read_text().splitlines()
            decision = choose("c", lane="thin", floor_tier="sonnet-5",
                              rng=random.Random(0))
        self.assertEqual(result.passed, policy_mod.MIN_SAMPLES)
        self.assertEqual({json.loads(row)["simulated"] for row in rows}, {True})
        self.assertEqual(decision.tier, "sonnet-5")
        self.assertIn("no live history at sonnet-5", decision.why)

    def test_policy_lists_simulated_trials_apart(self):
        """A mock run still shows in `ladder policy`, under a heading of its
        own, so its trials are never read as the policy's evidence."""
        with _scratch_workspace() as root:
            _execute(floor_tier="haiku-4.5", dispatcher_name="mock",
                     dispatcher_kwargs={"defect_rate": 0.0, "stubborn_rate": 0.0})
            policy_mod.record(Outcome("c", "sonnet-5", "pass", "pass"))
            (root / "00-launches").mkdir()
            code, out, _ = _cli("policy", root=root)
        self.assertEqual(code, 0)
        self.assertLess(out.index("sonnet-5"), out.index("simulated by mock runs"))
        self.assertLess(out.index("simulated by mock runs"), out.index("haiku-4.5"))


class TestCommandLine(unittest.TestCase):

    def test_version_names_the_release(self):
        """A bug report has to say which release it is about, and an installed
        copy has no git commit to name."""
        code, out, _ = _cli("--version")
        self.assertEqual((code, out), (0, f"ladder {VERSION}\n"))

    def test_the_clone_script_runs_from_any_folder(self):
        """`./ladder` became a shim over `ladder_runner.cli`. A clone has to
        work as it did before, wherever it is run from, and LADDER_HOME, which
        is for an installed copy, must not move a clone's workspace."""
        with tempfile.TemporaryDirectory() as here, \
             tempfile.TemporaryDirectory() as home:
            proc = subprocess.run(
                [sys.executable, str(REPO / "ladder"), "launches"], cwd=here,
                env={**os.environ, "LADDER_HOME": home},
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("triage-failures", proc.stdout)

    def test_cap_is_positive_and_a_capped_run_reports_the_rest_unfinished(self):
        """`--cap 0` read as no cap and dispatched the whole launch. A capped
        run was handed only the first N instances, so it said the work list
        was exhausted and never mentioned the rest."""
        launch = TestLint.HEAD.format(
            lane="thin", floor="sonnet-5", gate="script", attempts=1,
            ret='{"capability":"probe","instance":"x","claims":'
                '[{"statement":"s","evidence":"src/a.py:1"}]}') + "- beta\n- gamma\n"
        for cap in ("0", "-1"):
            code, out, err = _cli("run", "probe", "--cap", cap,
                                  launches={"probe": launch})
            self.assertEqual(code, 2, cap)
            self.assertIn("--cap", err)
            self.assertNotIn("dispatched", out)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "00-launches").mkdir()
            (root / "00-launches" / "probe.md").write_text(launch)
            code, out, _ = _cli("run", "probe", "--cap", "1", root=root)
            record = next((root / "40-runs").glob("*.md")).read_text()
        self.assertEqual(code, 0)
        self.assertIn("stopped: dispatch cap 1 reached", out)
        self.assertIn("## Unfinished\n\n- beta\n- gamma\n", record)


class TestWorkspaceRoot(unittest.TestCase):
    """Each module found its folders next to its own file, which in an
    installed copy is site-packages. The root is now looked up at call time."""

    def test_the_root_is_pinned_then_ladder_home_then_the_current_folder(self):
        with tempfile.TemporaryDirectory() as pinned, \
             tempfile.TemporaryDirectory() as home, \
             tempfile.TemporaryDirectory() as here, \
             mock.patch.object(workspace_mod, "_pinned", None), \
             mock.patch.dict(os.environ, {"LADDER_HOME": home}), \
             contextlib.chdir(here):
            self.assertEqual(workspace_mod.root(), pathlib.Path(home).resolve())
            workspace_mod.set_root(pinned)
            self.assertEqual(workspace_mod.root(), pathlib.Path(pinned).resolve())
            workspace_mod.set_root(None)
            del os.environ["LADDER_HOME"]
            self.assertEqual(workspace_mod.root().resolve(),
                             pathlib.Path(here).resolve())

    def test_every_command_but_init_and_tiers_refuses_outside_a_workspace(self):
        """An installed copy run from any folder would otherwise create
        00-launches/, 20-graph/ and the rest there, or clean it."""
        commands = (["probe"], ["policy"], ["launches"], ["lint"], ["plan", "x"],
                    ["run", "x"], ["clean"], ["review"])
        with tempfile.TemporaryDirectory() as here, \
             mock.patch.object(workspace_mod, "_pinned", None), \
             mock.patch.dict(os.environ), \
             mock.patch.object(substrate_mod, "probe_all",
                               side_effect=AssertionError("probe ran")), \
             mock.patch("subprocess.run", side_effect=AssertionError("a real CLI ran")), \
             mock.patch("urllib.request.urlopen",
                        side_effect=AssertionError("a real HTTP call was made")), \
             contextlib.chdir(here):
            os.environ.pop("LADDER_HOME", None)
            where = workspace_mod.root()
            for argv in commands:
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), \
                     contextlib.redirect_stderr(err):
                    code = cli_mod.main(argv)
                self.assertEqual(code, 2, argv)
                self.assertEqual(
                    err.getvalue(),
                    f'ladder: not a ladder workspace: {where}; '
                    f'run "ladder init <dir>" or pass --root\n', argv)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli_mod.main(["tiers"]), 0)
            self.assertEqual(os.listdir(here), [])

    def test_root_flag_beats_the_clone_folder(self):
        """`./ladder` pins the clone as the workspace; `--root` must still
        point the command somewhere else."""
        with tempfile.TemporaryDirectory() as clone, \
             tempfile.TemporaryDirectory() as other:
            for root, name in ((clone, "in-clone"), (other, "in-other")):
                (pathlib.Path(root) / "00-launches").mkdir()
                (pathlib.Path(root) / "00-launches" / f"{name}.md").write_text("x")
            _, out, _ = _cli("--root", other, "lint", root=pathlib.Path(clone))
        self.assertIn("in-other", out)
        self.assertNotIn("in-clone", out)


class TestInit(unittest.TestCase):
    """`ladder init`: how an installed copy gets a workspace."""

    STARTER = ["00-launches/triage-failures.md", "10-returns/README.md",
               "20-graph/README.md", "30-queries/README.md", "40-runs/README.md",
               "CONSTRAINTS.md", "SKILL.md", "templates/meta-review.md"]

    def test_the_starter_files_match_the_clone(self):
        """A clone reads the files at its root and an installed copy reads the
        package's starter copies. Unchecked, the two drift apart, and a missing
        SKILL.md dispatches work with no procedure, because a run reads a
        missing file as empty."""
        starter = workspace_mod.STARTER
        names = sorted(str(path.relative_to(starter))
                       for path in starter.rglob("*") if path.is_file())
        self.assertEqual(names, self.STARTER)
        for name in names:
            self.assertEqual((starter / name).read_bytes(),
                             (REPO / name).read_bytes(),
                             f"{name} differs from its copy at the repo root")

    def test_init_then_lint_and_a_mock_run_write_only_into_the_workspace(self):
        """What a new user of an installed copy does first. Nothing may land in
        the folder it was started from, in the clone, or in the package."""
        def snapshot():
            return {path: path.stat().st_mtime_ns
                    for folder in ("00-launches", "10-returns", "20-graph",
                                   "30-queries", "40-runs", "ladder_runner")
                    for path in (REPO / folder).rglob("*")
                    if "__pycache__" not in path.parts}

        with tempfile.TemporaryDirectory() as here, \
             mock.patch.object(workspace_mod, "_pinned", None), \
             mock.patch.dict(os.environ), \
             mock.patch("subprocess.run", side_effect=AssertionError("a real CLI ran")), \
             mock.patch("urllib.request.urlopen",
                        side_effect=AssertionError("a real HTTP call was made")), \
             contextlib.chdir(here), contextlib.redirect_stdout(io.StringIO()):
            os.environ.pop("LADDER_HOME", None)
            before = snapshot()
            self.assertEqual(cli_mod.main(["init", "ws"]), 0)
            self.assertEqual(cli_mod.main(["--root", "ws", "lint"]), 0)
            self.assertEqual(cli_mod.main(["--root", "ws", "run", "triage-failures",
                                           "--dispatch", "mock", "--seed", "0"]), 0)
            self.assertEqual(snapshot(), before)
            self.assertEqual(os.listdir(here), ["ws"])
            ws = pathlib.Path(here, "ws")
            self.assertTrue((ws / "20-graph" / "outcomes.jsonl").exists())
            self.assertEqual(len(list((ws / "40-runs").glob("*-triage-failures.md"))), 1)
            self.assertEqual(len(list((ws / "10-returns").glob("*-triage-failures"))), 1)

    def test_a_run_prints_a_record_path_that_opens_from_the_current_folder(self):
        """`ladder run` printed `40-runs/<id>.md`, relative to the workspace,
        so with --root or LADDER_HOME elsewhere it named no file from where
        the user stood."""
        with tempfile.TemporaryDirectory() as here, \
             tempfile.TemporaryDirectory() as elsewhere, \
             mock.patch.object(workspace_mod, "_pinned", None), \
             mock.patch.dict(os.environ), \
             mock.patch("subprocess.run", side_effect=AssertionError("a real CLI ran")), \
             mock.patch("urllib.request.urlopen",
                        side_effect=AssertionError("a real HTTP call was made")), \
             contextlib.chdir(here):
            os.environ.pop("LADDER_HOME", None)
            for root, shown in ((".", ""), ("ws", "ws/"),
                                (elsewhere, f"{pathlib.Path(elsewhere).resolve()}/")):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cli_mod.main(["init", root]), 0)
                    self.assertEqual(cli_mod.main(["--root", root, "run", "triage-failures",
                                                   "--dispatch", "mock", "--seed", "0"]), 0)
                record = out.getvalue().rsplit("  record: ", 1)[1].strip()
                self.assertTrue(record.startswith(f"{shown}40-runs/"), (root, record))
                self.assertTrue(pathlib.Path(record).is_file(), (root, record))

    def test_init_never_overwrites_and_lists_what_it_skipped(self):
        """Run over a workspace in use, init must not undo an edit."""
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "SKILL.md").write_text("mine")
            code, out, _ = _cli("init", tmp)
            self.assertEqual(code, 0)
            self.assertEqual((pathlib.Path(tmp) / "SKILL.md").read_text(), "mine")
            self.assertIn("skipped SKILL.md", out)
            self.assertEqual(out.count("created "), len(self.STARTER) - 1)
            code, out, _ = _cli("init", tmp)
        self.assertEqual(code, 0)
        self.assertNotIn("created ", out)
        self.assertEqual(out.count("skipped "), len(self.STARTER))


class TestWorkspaceContainment(unittest.TestCase):
    """Exclusive creation refused a linked file but followed a linked folder,
    so init, a run and clean wrote or removed files outside the workspace."""

    @contextlib.contextmanager
    def _linked(self, folder):
        """A workspace whose `folder` is a link to a sibling outside it."""
        with tempfile.TemporaryDirectory() as tmp:
            root, outside = pathlib.Path(tmp) / "ws", pathlib.Path(tmp) / "outside"
            (root / "00-launches").mkdir(parents=True)
            outside.mkdir()
            (root / folder).symlink_to(outside, target_is_directory=True)
            with unittest.mock.patch.object(workspace_mod, "_pinned", root):
                yield root, outside

    def test_init_refuses_a_starter_file_in_a_linked_folder(self):
        with self._linked("10-returns") as (root, outside):
            code, _, err = _cli("init", str(root))
            self.assertEqual(code, 2)
            self.assertEqual(len(err.strip().splitlines()), 1, err)
            self.assertIn("outside the workspace", err)
            self.assertEqual(list(outside.iterdir()), [])

    def test_a_run_refuses_a_linked_folder_before_it_dispatches(self):
        dispatched = unittest.mock.Mock(side_effect=AssertionError("dispatched"))
        for folder in ("10-returns", "20-graph", "30-queries", "40-runs"):
            with self._linked(folder) as (root, outside), \
                 unittest.mock.patch.object(dispatch_mod, "get", dispatched):
                with self.assertRaises(workspace_mod.OutsideWorkspace):
                    _execute(dispatcher_name="mock")
                self.assertEqual(list(outside.iterdir()), [], folder)

    def test_every_writer_refuses_a_linked_folder(self):
        work = Work("c", "i", "p", "haiku-4.5")
        verdict = run_gate(Return(work, {"capability": "c", "instance": "i",
                                         "claims": []}, "", True))
        writers = [
            ("10-returns", lambda root: run_mod._save_return(
                root / "10-returns" / "run", Return(work, None, "", False),
                1, "generator")),
            ("20-graph", lambda root: policy_mod.record(
                Outcome("c", "haiku-4.5", "pass", "pass"))),
            ("20-graph", lambda root: substrate_mod.write_health([])),
            ("30-queries", lambda root: gate_mod.escalate([verdict], "run")),
            ("40-runs", lambda root: run_mod.write_record(
                run_mod.RunResult("run"), capability="c", lane="thin",
                floor_tier="sonnet-5", gate_level="script")),
        ]
        for folder, write in writers:
            with self._linked(folder) as (root, outside):
                with self.assertRaises(workspace_mod.OutsideWorkspace):
                    write(root)
                self.assertEqual(list(outside.iterdir()), [], folder)

    @contextlib.contextmanager
    def _linked_file(self, relative, inside=False):
        """A workspace whose file `relative`, in a real folder, is a link to a
        file outside it, or with `inside` to another file in the workspace."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "ws"
            target = root / "elsewhere" if inside else pathlib.Path(tmp) / "outside"
            (root / "00-launches").mkdir(parents=True)
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            target.write_text("not ladder's\n")
            (root / relative).symlink_to(target)
            with unittest.mock.patch.object(workspace_mod, "_pinned", root):
                yield root, target

    def test_every_writer_refuses_a_linked_file(self):
        """Each writer checked only the folder, then opened the file in it,
        so a linked `outcomes.jsonl` took every outcome out of the workspace."""
        work = Work("c", "i", "p", "haiku-4.5")
        verdict = run_gate(Return(work, {"capability": "c", "instance": "i",
                                         "claims": []}, "", True))
        writers = [
            ("10-returns/run/001-generator-haiku-4.5-i-a1.json",
             lambda root: run_mod._save_return(
                 root / "10-returns" / "run", Return(work, None, "", False),
                 1, "generator")),
            ("20-graph/outcomes.jsonl", lambda root: policy_mod.record(
                Outcome("c", "haiku-4.5", "pass", "pass"))),
            ("20-graph/substrate.json", lambda root: substrate_mod.write_health([])),
            ("30-queries/needs-human.md",
             lambda root: gate_mod.escalate([verdict], "run")),
            ("40-runs/run.md", lambda root: run_mod.write_record(
                run_mod.RunResult("run"), capability="c", lane="thin",
                floor_tier="sonnet-5", gate_level="script")),
        ]
        for relative, write in writers:
            for inside in (False, True):
                with self._linked_file(relative, inside) as (root, target):
                    with self.assertRaises(workspace_mod.OutsideWorkspace):
                        write(root)
                    self.assertEqual(target.read_text(), "not ladder's\n",
                                     (relative, inside))

    def test_a_run_refuses_a_linked_log_or_queue_before_it_dispatches(self):
        dispatched = unittest.mock.Mock(side_effect=AssertionError("dispatched"))
        for relative in ("20-graph/outcomes.jsonl", "30-queries/needs-human.md"):
            with self._linked_file(relative) as (root, target), \
                 unittest.mock.patch.object(dispatch_mod, "get", dispatched):
                with self.assertRaises(workspace_mod.OutsideWorkspace):
                    _execute(dispatcher_name="mock")
                self.assertEqual(target.read_text(), "not ladder's\n", relative)

    def test_probe_refuses_a_linked_health_file_before_it_probes(self):
        """The health writer refused a linked substrate.json only after every
        probe had made its real model call, so the refusal came after the
        spend."""
        probe = unittest.mock.Mock()
        probes = ("probe_kirocc", "probe_claude_cli", "probe_copilot",
                  "probe_agy", "probe_opencode", "probe_cli")
        for inside in (False, True):
            with self._linked_file("20-graph/substrate.json", inside) as (root, target), \
                 unittest.mock.patch.multiple(substrate_mod,
                                              **dict.fromkeys(probes, probe)):
                code, _, err = _cli("probe", root=root)
                self.assertEqual(code, 2, inside)
                self.assertEqual(len(err.strip().splitlines()), 1, err)
                self.assertIn("is a link", err)
                probe.assert_not_called()
                self.assertEqual(target.read_text(), "not ladder's\n", inside)

    def test_review_refuses_a_linked_default_output_but_not_an_export(self):
        """The default prompt is a workspace file; `--out` is the user's own
        export and goes wherever they say."""
        with self._linked_file("40-runs/meta-review-prompt.md") as (root, target):
            code, _, err = _cli("review", root=root)
            self.assertEqual(code, 2)
            self.assertEqual(len(err.strip().splitlines()), 1, err)
            self.assertEqual(target.read_text(), "not ladder's\n")
            code, _, _ = _cli("review", "--out", str(target), root=root)
            self.assertEqual(code, 0)
            self.assertIn("CURRENT POLICY STATE", target.read_text())

    def test_a_folder_where_ladder_writes_a_file_is_refused_before_any_spend(self):
        """A folder at 20-graph/substrate.json let every probe spend and then
        crashed the health writer, and crashed `ladder clean`; both now refuse
        it with one line, and the folder is left as it was."""
        probe = unittest.mock.Mock()
        probes = ("probe_kirocc", "probe_claude_cli", "probe_copilot",
                  "probe_agy", "probe_opencode", "probe_cli")
        for command in ("probe", "clean"):
            with tempfile.TemporaryDirectory() as tmp, \
                 unittest.mock.patch.multiple(substrate_mod,
                                              **dict.fromkeys(probes, probe)):
                root = pathlib.Path(tmp)
                (root / "00-launches").mkdir()
                (root / "20-graph" / "substrate.json").mkdir(parents=True)
                (root / "20-graph" / "substrate.json" / "keep").write_text("mine\n")
                code, _, err = _cli(command, root=root)
                self.assertEqual(code, 2, command)
                self.assertEqual(len(err.strip().splitlines()), 1, err)
                self.assertIn("not a regular file", err)
                probe.assert_not_called()
                self.assertEqual((root / "20-graph" / "substrate.json" / "keep").read_text(),
                                 "mine\n", command)

    def test_probe_refuses_a_file_where_its_folder_should_be_before_any_spend(self):
        """A regular file at 20-graph passed the check on substrate.json, and
        the writer failed to make the folder only after every probe ran."""
        probe = unittest.mock.Mock()
        probes = ("probe_kirocc", "probe_claude_cli", "probe_copilot",
                  "probe_agy", "probe_opencode", "probe_cli")
        with tempfile.TemporaryDirectory() as tmp, \
             unittest.mock.patch.multiple(substrate_mod, **dict.fromkeys(probes, probe)):
            root = pathlib.Path(tmp)
            (root / "00-launches").mkdir()
            (root / "20-graph").write_text("mine\n")
            code, _, err = _cli("probe", root=root)
            self.assertEqual(code, 2)
            self.assertEqual(len(err.strip().splitlines()), 1, err)
            self.assertIn("not a folder", err)
            probe.assert_not_called()
            self.assertEqual((root / "20-graph").read_text(), "mine\n")
            # A link to a folder that is gone: exists() is False through it, so
            # the walk skipped it, and the writer's mkdir hit the link.
            (root / "20-graph").unlink()
            (root / "20-graph").symlink_to(root / "gone", target_is_directory=True)
            code, _, err = _cli("probe", root=root)
            self.assertEqual(code, 2)
            self.assertEqual(len(err.strip().splitlines()), 1, err)
            probe.assert_not_called()

    def test_clean_removes_a_dangling_link_at_a_generated_file(self):
        """`exists()` follows the link, so a link whose target was gone was
        skipped and left for the writer to refuse."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "00-launches").mkdir()
            (root / "20-graph").mkdir()
            (root / "20-graph" / "substrate.json").symlink_to(root / "gone.json")
            code, out, _ = _cli("clean", root=root)
            self.assertEqual(code, 0)
            self.assertIn("removed 20-graph/substrate.json", out)
            self.assertFalse((root / "20-graph" / "substrate.json").is_symlink())

    def test_clean_removes_nothing_through_a_linked_folder(self):
        for folder, name in (("40-runs", "20261205T000000Z-x.md"),
                             ("20-graph", "outcomes.jsonl")):
            with self._linked(folder) as (root, outside):
                (outside / name).write_text("not this workspace's")
                code, _, err = _cli("clean", root=root)
                self.assertEqual(code, 2, folder)
                self.assertEqual(len(err.strip().splitlines()), 1, err)
                self.assertTrue((outside / name).exists(), folder)


class TestPackaging(unittest.TestCase):
    """What CI and the release workflow check, checked here."""

    def test_no_workflow_checkout_keeps_its_token(self):
        """The Pages workflow's checkout left its token in .git/config for
        every later step, where the other workflows' checkouts did not."""
        for path in sorted((REPO / ".github" / "workflows").glob("*.yml")):
            text = path.read_text()
            self.assertEqual(text.count("actions/checkout@"),
                             text.count("persist-credentials: false"), path.name)

    def test_ci_tests_every_python_version_the_package_lists(self):
        """The classifiers listed 3.11 to 3.14 while CI tested 3.11 and 3.13,
        so a release could claim versions nothing had run on."""
        listed = re.findall(r'"Programming Language :: Python :: (3\.\d+)"',
                            (REPO / "pyproject.toml").read_text())
        ci = (REPO / ".github" / "workflows" / "ci.yml").read_text()
        matrix = re.search(r"python: \[(.*)\]", ci).group(1)
        self.assertEqual(re.findall(r'"(3\.\d+)"', matrix), listed)

    def test_the_pypi_job_uploads_only_the_summed_wheel_and_sdist(self):
        """The publish action uploads everything in dist, and a file on PyPI
        can never be replaced, so the job's own check must hold dist to the
        expected pair, each summed in SHA256SUMS."""
        release = (REPO / ".github" / "workflows" / "release.yml").read_text()
        job = release.split("\n  pypi:\n", 1)[1]
        self.assertIn("\n      TAG: ${{ github.event.release.tag_name }}\n", job)
        lines = job.splitlines()
        step = lines.index("      - name: Keep only the summed wheel and sdist")
        run = next(i for i in range(step + 1, len(lines))
                   if lines[i].lstrip().startswith("run:"))
        script = lines[run].split("run:", 1)[1].strip()
        if script == "|":
            block = lines[run + 1:]
            end = next((i for i, line in enumerate(block)
                        if not line.startswith(" " * 10)), len(block))
            script = "\n".join(line[10:] for line in block[:end])

        def check(files, sums):
            with tempfile.TemporaryDirectory() as tmp:
                dist = pathlib.Path(tmp, "dist")
                dist.mkdir()
                for name in files:
                    (dist / name).write_text(name)
                (dist / "SHA256SUMS").write_text(sums)
                proc = subprocess.run(["bash", "-e", "-c", script], cwd=tmp,
                                      env={**os.environ, "TAG": "v1.2.3"},
                                      stdin=subprocess.DEVNULL,
                                      capture_output=True, text=True)
                return proc, sorted(os.listdir(dist))

        def summed(names):
            return "".join(f"{hashlib.sha256(n.encode()).hexdigest()}  {n}\n"
                           for n in names)

        pair = ["ravenrepo_ladder-1.2.3-py3-none-any.whl", "ravenrepo_ladder-1.2.3.tar.gz"]
        proc, left = check(pair, summed(pair))
        self.assertEqual((proc.returncode, left), (0, pair), proc.stderr)
        # The pair beside a file that would be uploaded unchecked, and a
        # manifest that sums only the wheel.
        for files, names in ((pair + ["unexpected.whl"], pair), (pair, pair[:1])):
            proc, _ = check(files, summed(names))
            self.assertNotEqual(proc.returncode, 0,
                                f"would upload {files} with sums for {names}")
        # Both names listed, but the wheel's line is not a checksum.
        proc, _ = check(pair, f"zz  {pair[0]}\n" + summed(pair[1:]))
        self.assertNotEqual(proc.returncode, 0, "uploaded with a malformed checksum line")


if __name__ == "__main__":
    unittest.main()
