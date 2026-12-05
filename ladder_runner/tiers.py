"""The ladder itself: tiers, what they cost, and the order you climb them.

A tier is not a model. A tier is a (surface, model) pair, because the same
model costs two wildly different amounts depending on which surface you reach
it through — 91 input tokens via kirocc, 22,810 via `claude -p`. Treating
"haiku" as one rung hides the only number that matters.

Cost is not a scalar, and pretending it is produces confident nonsense
------------------------------------------------------------------------
Three different currencies are in play on this machine:

  dollars   `claude -p` on an API key is metered: $0.047 (haiku) to $0.23
            (opus) a dispatch before the task text is even considered. On a
            subscription the same figure is the API-equivalent price of the
            quota spent — see `CLAUDE_CLI_BILLING` and `Tier.billing`.
  quota     kirocc is subscription-backed. A dispatch costs no dollars and
            some unknown fraction of a rate limit you will discover by
            hitting it.
  seconds   every dispatch costs wall clock, and on a 300-agent sweep the
            critical path is the thing you actually feel.

So `Tier.cost` is three declared numbers with declared units, and
`objective()` combines them with weights the launch file sets. A launch that
cares about a monthly bill and a launch that cares about finishing before
standup are not the same query, and neither should be hard-coded.

What the literature does and does not license here
--------------------------------------------------
The well-studied way to decide "can the cheap tier take this?" is token-level
uncertainty (arXiv:2404.10136), and it needs logits. Every surface here is a
black box — an HTTP endpoint or a subprocess — so that method is unavailable,
not merely inconvenient. FrugalGPT's learned scorer (arXiv:2305.05176) needs
labeled in-distribution data, which a fresh workspace does not have either.

What is left is the thing this workspace can actually observe: whether the
gate passed. So the routing policy is empirical and local — for this
capability, the cheapest tier whose gate pass rate cleared the bar over enough
runs — and it starts pessimistic and earns its way down. See `policy.py`.
"""

from __future__ import annotations

import dataclasses

from .substrate import Lane


@dataclasses.dataclass(frozen=True)
class Cost:
    """Three currencies, declared. None of them is "cost"."""

    usd: float          # metered dollars per dispatch, at zero task tokens
    tokens_in: int      # fixed context dragged along before your prompt
    seconds: float      # observed median latency for a short answer

    def objective(self, w_usd: float = 1.0, w_tokens: float = 0.0,
                  w_seconds: float = 0.0) -> float:
        """Scalarise, under weights the caller owns.

        Default weights optimise dollars only, which is right for a metered
        surface and actively wrong for a subscription-backed one — a launch
        against kirocc should weight seconds, because dollars are all zero
        there and an all-zero objective makes every rung look identical.
        """
        return w_usd * self.usd + w_tokens * self.tokens_in / 1000.0 + w_seconds * self.seconds


@dataclasses.dataclass(frozen=True)
class Tier:
    """One rung: a model reached through a specific surface."""

    name: str            # what a launch file and an outcome record refer to
    surface: str         # must match a Surface.name from substrate.py
    model: str           # the id the surface expects, verbatim
    lane: str            # thin | thick — inherited from the surface
    family: str          # claude | gpt | gemini | deepseek | … — the axis a
                         # verifier must differ on. See `family_of()`.
    rank: int            # 0 = strongest. Climb order, not quality proof.
    cost: Cost
    note: str = ""
    # A rung that may VERIFY but may never be routed work. Set only where the
    # surface cannot tell you in advance which model will answer: a pass rate
    # measured on such a rung is not a pass rate for anything you can select
    # again, so the policy has nothing to learn and would be recording outcomes
    # against a name rather than a model. Pricing cannot express this — a rung
    # priced above every sibling is still reachable by a launch that weights a
    # currency differently, and pricing it high to prevent routing would be
    # fudging a measurement to obtain a behaviour.
    verifier_only: bool = False
    # Whether `cost.usd` is money that leaves an account (`metered`) or the
    # API-equivalent price of quota a subscription already paid for
    # (`subscription`). Routing reads both the same way, because quota burn on
    # every subscription here scales with what the call would have cost at
    # list price. The run record must NOT read them the same way: summing a
    # subscription's API-equivalent figure under "metered" reports dollars
    # that were never charged, and the meta-review reads the run record
    # beside the policy state.
    billing: str = "metered"
    # A rung that may serve gate 3 and never gate 2. Gate 2 asks whether each
    # cited `path:line` EXISTS, which only a verifier holding the repo can
    # answer; gate 3 is told gates 1 and 2 already established that and judges
    # the reasoning, which needs only the record. A rung that runs without the
    # repo (agy, see below) would reject every honest locator at gate 2 as
    # nonexistent — filed as a quality failure against the generator.
    judgment_only: bool = False
    # A rung that may serve gate 2 and never gate 3: a router whose model is
    # chosen per dispatch by someone else. A judge you cannot name in advance
    # is not one gate 3 can stand behind. Rank cannot express this — a rung is
    # peer-or-stronger to every generator at or below its own rank — and
    # pricing it out works only while a cheaper judge happens to be live.
    checkable_only: bool = False


# What `claude -p` bills on this machine. A property of the ACCOUNT, not of
# the surface, so it is one constant: a Claude subscription (Pro/Max) spends
# quota, an API key spends dollars, and the same harness reports the same
# `total_cost_usd` either way. Flip it to "metered" on an API key.
CLAUDE_CLI_BILLING = "subscription"

# Substrings that name a model's family. Order matters: the first hit wins, and
# ids like `gpt-oss-120b` must be GPT family even though they are open weights.
_FAMILY_MARKERS = (
    ("claude", "claude"), ("gpt", "gpt"), ("gemini", "gemini"),
    ("deepseek", "deepseek"), ("qwen", "qwen"), ("glm", "glm"),
    ("kimi", "kimi"), ("minimax", "minimax"), ("grok", "grok"),
    ("mimo", "mimo"), ("longcat", "longcat"),
)


def family_of(model: str) -> str | None:
    """The family a model id names, or None when nothing on file matches.

    The single-family surfaces never needed this: everything on `claude-cli`
    is Claude. The two subscription CLIs added after it are not like that —
    `agy` serves Claude Opus and Sonnet beside Gemini, and `opencode-go` serves
    `claude-haiku-5-5` and `gpt-6-luna` beside DeepSeek and Qwen. On those, a
    rung's family has to follow its model, or a Claude model declared under the
    surface's "usual" family would pass `counter_family()` as a verifier of
    Claude work.
    """
    lowered = (model or "").lower()
    for marker, family in _FAMILY_MARKERS:
        if marker in lowered:
            return family
    return None


# Surfaces that serve more than one model family behind one binary. Every rung
# on one of these must carry the family its model id names — see the test
# named after that defect.
MULTI_FAMILY_SURFACES = ("kirocc", "agy", "opencode")


# --- the ladder, as measured on this machine ------------------------------
# Latencies are from a cold "Say OK" probe, max_tokens=8. They are indicative,
# not a benchmark: they measure time-to-first-useful-response for a trivial
# prompt, which is what a router needs and not what a user experiences.
#
# usd=0.0 on kirocc rungs is literal — the proxy is backed by a subscription
# credential and meters nothing. It is NOT a claim that these calls are free of
# consequence; they spend quota. Weight seconds when you route within kirocc.

LADDER: tuple[Tier, ...] = (
    # --- thin lane · kirocc · Claude family -------------------------------
    Tier("opus-5", "kirocc", "claude-opus-5[1m]", Lane.THIN, "claude", 0,
         Cost(0.0, 91, 1.50),
         "1M context. The rung you escalate to, not the one you start on.",
         billing="subscription"),
    Tier("opus-4.5", "kirocc", "claude-opus-4.5", Lane.THIN, "claude", 1,
         Cost(0.0, 91, 1.57), billing="subscription"),
    Tier("sonnet-5", "kirocc", "claude-sonnet-5", Lane.THIN, "claude", 2,
         Cost(0.0, 91, 1.69), billing="subscription"),
    Tier("haiku-4.5", "kirocc", "claude-haiku-4.5", Lane.THIN, "claude", 4,
         Cost(0.0, 91, 0.74),
         "Fastest rung measured. Default first attempt in the thin lane.",
         billing="subscription"),

    # --- thin lane · kirocc · GPT family ----------------------------------
    # These exist for one structural reason: a verifier must not share a
    # family with the generator. See docs/principles.md.
    Tier("gpt-5.6-sol", "kirocc", "gpt-5.6-sol", Lane.THIN, "gpt", 2,
         Cost(0.0, 91, 0.75),
         "Cross-family verifier for Claude-generated work.",
         billing="subscription"),
    Tier("gpt-5.6-terra", "kirocc", "gpt-5.6-terra", Lane.THIN, "gpt", 2,
         Cost(0.0, 91, 0.78), billing="subscription"),
    Tier("gpt-5.6-luna", "kirocc", "gpt-5.6-luna", Lane.THIN, "gpt", 3,
         Cost(0.0, 91, 0.78), billing="subscription"),

    # --- thick lane · claude -p -------------------------------------------
    # Every rung here pays the same 22.8k harness tax. The dollar figures are
    # the measured floor for a one-word answer, so real work costs more — but
    # the floor is what makes routing a classification job here indefensible.
    Tier("cli-opus-4.5", "claude-cli", "claude-opus-4-5", Lane.THICK, "claude", 0,
         Cost(0.2297, 22_804, 8.0),
         "Measured floor $0.2297 for one word. Reserve for work that earns it.",
         billing=CLAUDE_CLI_BILLING),
    Tier("cli-sonnet-4.5", "claude-cli", "claude-sonnet-4-5", Lane.THICK, "claude", 2,
         Cost(0.1000, 22_800, 6.0),
         "Interpolated usd — not measured. Probe before trusting it.",
         billing=CLAUDE_CLI_BILLING),
    Tier("cli-haiku-4.5", "claude-cli", "claude-haiku-4-5-20251001", Lane.THICK, "claude", 4,
         Cost(0.0468, 22_810, 5.0),
         "Measured floor $0.0468 for one word: 100% harness, 0% answer.",
         billing=CLAUDE_CLI_BILLING),

    # --- thick lane · copilot · a router, not a model -----------------------
    # This rung exists for the gate, not for the savings. It was the thick
    # lane's first non-Claude rung; before it, `counter_family()` returned []
    # for every thick tier. agy and opencode have since joined it, and gate 2
    # prefers the cheaper opencode rungs while they are live — this one is the
    # repo-holding gate 2 verifier when opencode is not.
    #
    # There is one rung here and it is not a model, for two independent
    # reasons. Copilot meters PREMIUM REQUESTS, one per call, flat across
    # models, so down-routing inside this surface buys nothing. And the model
    # cannot be selected at all: `--model` takes only "auto", and the router
    # chooses per task. Declaring a rung per model would invent a choice this
    # surface does not offer and file outcomes against rungs nobody picked.
    #
    # Rank 5 is deliberate pessimism. Gate 2 takes the cheapest counter-family
    # rung, so this serves there. `checkable_only` keeps it off gate 3: a judge
    # whose identity is decided per dispatch by someone else's router is not a
    # judge you can stand behind, and gate 3 refusing is the documented correct
    # answer when no admissible judge exists. Rank alone did not do it: work
    # from a rank-5 opencode flash rung had copilot as a peer, and it was the
    # cheapest one whenever the opencode judges were down.
    #
    # `verifier_only` is what keeps it out of generation, and it has to be a
    # flag rather than a price. At $0.04 this rung is CHEAPER than
    # cli-haiku-4.5 ($0.0468) and carries fewer tokens than any claude-cli rung
    # (15,690 vs 22,800+), so under both the usd and the tokens weighting it
    # sorts first and the explore step routes real work onto it — measured at
    # 52 of 300 dispatches from a cli-opus-4.5 floor. An earlier draft of this
    # comment claimed the price prevented that. It did not; only the flag does.
    #
    # Billed as `subscription`: premium requests come out of the plan's
    # monthly allowance. The usd figure is one request at GitHub's published
    # overage rate, the marginal cost once the allowance is gone, used as the
    # API-equivalent price of the quota spent. Filed as metered, it put dollars
    # in the run record that no account was charged. It is recorded for the run
    # record's arithmetic, not to influence routing, which is now impossible by
    # construction.
    Tier("copilot-auto", "copilot", "auto", Lane.THICK, "copilot", 5,
         Cost(0.04, 15_690, 15.4),
         "The model is 'auto' because that is the only value copilot's --model "
         "accepts here: the router picks per task and told us 'gpt-5.6-luna' "
         "for one prompt and 'mai-code-1.1-flash' for the next. The rung you "
         "reach IS the router. checkable_only keeps it off gate 3 for that "
         "reason. usd "
         "is 1 premium request at GitHub's published overage rate, NOT measured "
         "on this account; tokens_in and seconds are measured.",
         verifier_only=True, checkable_only=True, billing="subscription"),

    # --- thick lane · agy (Antigravity) · Gemini family, verifier only ------
    # The first non-Claude rung strong enough to JUDGE thick-lane work. Before
    # it, gate 3 refused at every thick floor: copilot is rank 5 on purpose, so
    # `gate: full` sent every thick return to a human.
    #
    # Rank 0 is a declaration, not a measurement: Gemini 3.1 Pro is Google's
    # frontier tier and postdates Opus 4.5, so it is seated as a peer. If the
    # verifier-accuracy measurements show otherwise, lower it — the
    # failure mode of a too-generous rank here is a weak judge on strong work,
    # which is the one configuration gate 3 exists to refuse.
    #
    # `verifier_only` because agy cannot be made read-only from the command
    # line. Measured 2026-10-09: `--mode plan` blocked a shell command and
    # still wrote a file into its workspace. The only documented guard is a
    # PreToolUse deny hook in `.agents/hooks.json`, which would mean editing the
    # target repo or the user's global config. A verifier needs nothing from the
    # repo — the record is in its prompt — so the adapter runs agy in an empty
    # throwaway directory and anything it writes is deleted with it. A generator
    # needs the repo, and there is no safe way to hand it over yet. The same
    # reason makes it `judgment_only`: gate 2 checks that locators exist.
    #
    # agy's JSON reply does not say which model answered, so unlike copilot and
    # opencode this rung cannot check for a substitution. Accepted risk, named:
    # if `gemini-3.1-pro-high` were retired and agy fell back to a Claude model,
    # Claude would judge Claude and nothing here would notice. Re-probe after
    # any agy update.
    #
    # tokens_in and seconds are measured with `--sandbox` from an empty
    # directory (14,554 / 14,560 tokens; 15.8 s and 18.3 s). usd is NOT
    # measured — agy reports no price — and is an estimate at Gemini 3 Pro's
    # published input rate of $2/M tokens. Routing never reads it: the flag
    # keeps this rung out of generation by construction.
    Tier("agy-gemini-3.1-pro", "agy", "gemini-3.1-pro-high", Lane.THICK,
         "gemini", 0, Cost(0.029, 14_554, 17.0),
         "Peer-strength cross-family judge for claude-cli work. Runs in an "
         "empty temp directory: a verifier needs its prompt, not the repo.",
         verifier_only=True, judgment_only=True, billing="subscription"),

    # --- thick lane · opencode (OpenCode Go) · several families -------------
    # Read-only by construction: the adapter injects a dedicated agent whose
    # permissions deny every tool except read/glob/grep/list, on a private
    # `--standalone` server so the user's running opencode service (and its
    # config) is never reused. Measured 2026-10-09, each layer for a reason:
    #   - through the service, an unattended `opencode run` wrote a file, ran
    #     a shell command and called an MCP tool in write mode;
    #   - standalone with only a top-level deny, a target repo's own
    #     `opencode.json` granting `agent.build` bash/edit turned both back on;
    #   - with `--agent ladder-readonly` defined inline, the same hostile repo
    #     config — even one redefining `ladder-readonly` itself — got read,
    #     glob and grep and nothing else.
    #
    # Denying the tools is also what makes these rungs cheap: the fixed context
    # fell from 24,481 tokens to 1,205–1,933, because tool schemas and MCP
    # servers were most of the harness. Still a thick-lane surface, because it
    # can read the repo, but two orders of magnitude lighter than `claude -p`.
    # The figure includes ~/.config/opencode/AGENTS.md and any AGENTS.md in the
    # working directory, so it moves with both — treat it as a band.
    #
    # usd is opencode's own per-session `cost`, read from `session export`:
    # the API-equivalent price Go's quota is accounted in. Ranks are declared,
    # pessimistically: the two larger models are seated as peers of Haiku, not
    # above it, so a failed cli-haiku-4.5 attempt still escalates to Sonnet
    # rather than sideways onto another family's guess; the flashes sit below
    # everything that generates. Pass rates, not these numbers, decide whether
    # they earn more.
    #
    # These rungs have no web access; claude-cli rungs do (WebSearch,
    # WebFetch). A capability that needs the web will fail here for tool
    # reasons, and the policy will learn that as a pass rate — up to
    # MIN_SAMPLES trials per rung. Give such a launch a claude-cli floor and
    # expect its exploration to cost those trials, or keep it off this lane's
    # cheap end until rungs can be filtered by what a capability needs.
    #
    # Two flash rungs of different families at the same rank so that a
    # flash-generated return always has a cross-family peer, and kimi-k3 is
    # absent because it cost ~9x deepseek-v4-pro and was the slowest measured.
    Tier("oc-deepseek-v4-pro", "opencode", "opencode-go/deepseek-v4-pro",
         Lane.THICK, "deepseek", 4, Cost(0.00102, 1_933, 4.4),
         billing="subscription"),
    Tier("oc-glm-5.3", "opencode", "opencode-go/glm-5.3",
         Lane.THICK, "glm", 4, Cost(0.00103, 1_205, 3.6),
         billing="subscription"),
    Tier("oc-qwen3.8-flash", "opencode", "opencode-go/qwen3.8-flash",
         Lane.THICK, "qwen", 5, Cost(0.00034, 1_930, 4.3),
         billing="subscription"),
    Tier("oc-deepseek-v4-flash", "opencode", "opencode-go/deepseek-v4-flash",
         Lane.THICK, "deepseek", 5, Cost(0.00020, 1_349, 3.7),
         "Cheapest thick rung measured: $0.0002 and 1,349 tokens for one word.",
         billing="subscription"),
)

BY_NAME = {tier.name: tier for tier in LADDER}


def lane(name: str) -> str:
    return BY_NAME[name].lane


def in_lane(lane_name: str) -> list[Tier]:
    return [t for t in LADDER if t.lane == lane_name]


def climb_order(lane_name: str, *, family: str | None = None,
                weights: dict | None = None) -> list[Tier]:
    """Rungs cheapest-first, which is the order a cascade tries them.

    Ties broken by `rank` so that two rungs of equal measured cost are still
    ordered weakest-first — climbing should be monotone in capability, or an
    escalation can land on a rung no better than the one that just failed.
    """
    weights = weights or {}
    rungs = [t for t in in_lane(lane_name)
             if (family is None or t.family == family) and not t.verifier_only]
    return sorted(rungs, key=lambda t: (t.cost.objective(**weights), -t.rank))


def escalation_path(start: str, *, weights: dict | None = None,
                    available: set[str] | None = None) -> list[Tier]:
    """The rungs above `start`, in the order to try them after a gate failure.

    Strictly stronger only. A failed rung must never escalate sideways into a
    rung of equal rank: the second attempt would be a re-roll dressed up as a
    correction, and the run record would show two failures where there was one
    coin flipped twice.

    `available` drops rungs whose surface the probe did not find live; None,
    no health record, keeps them all. The run's climbs, `plan` and `lint` all
    pass it, so what they print and check is the path a retry can take.
    """
    here = BY_NAME[start]
    stronger = [t for t in in_lane(here.lane)
                if t.rank < here.rank and not t.verifier_only
                and (available is None or t.surface in available)]
    weights = weights or {}
    return sorted(stronger, key=lambda t: (t.cost.objective(**weights), -t.rank))


def counter_family(tier_name: str) -> list[Tier]:
    """Rungs a verifier may use against work generated on `tier_name`.

    Different family, same lane. This is the mechanical half of the gate rule:
    an evaluator's harmful self-preference concentrates exactly where it errs
    as a generator (arXiv:2504.03846), and self-recognition drives self-
    preference (arXiv:2404.13076). Same-family verification is therefore
    weakest precisely where it is needed, so the gate refuses it.
    """
    here = BY_NAME[tier_name]
    return sorted((t for t in in_lane(here.lane) if t.family != here.family),
                  key=lambda t: t.rank)
