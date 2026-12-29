"""
Scoring: how well a candidate leg combination matches a user-drawn target
payoff shape, blended with how favorable its absolute risk profile is and
how likely it is to finish in profit, minus a fee-driven leg-count
penalty.

Ranking priority (defaults) — expressed in the order the user asked for:

    1. Shape fit (largest weight) — the user drew a curve on the canvas
       to express *what kind* of payoff they want. Within the universe
       of combos whose other factors are competitive, the one that
       matches the drawn shape most closely is the right answer.

    2. Win probability — "high chance of happening".
    3. Absolute max profit — "want more profit, not legs that give
       very little".
    4. Absolute max loss — "minimizing risk".
    5. Leg-count penalty — same shape, same win/profit/risk → fewer
       legs wins, because each leg adds brokerage + STT + GST +
       exchange fees. India options are charged per leg, so a 4-leg
       iron condor pays roughly 4x the per-trade fees of a 1-leg call.

The leg penalty is applied as an additive term per extra leg beyond
the first (a 1-leg combo has zero penalty; a 2-leg combo gets one unit
of `leg_count_penalty`; etc.). It's small enough that a multi-leg
combo with clearly better shape/win/profit/risk still wins over a
1-leg alternative, but large enough that two near-tied combos get
broken by leg count.

The previous version of this module had a near-perfect shape match on
a tiny-payoff structure outrank a clearly more profitable,
higher-win-probability combo. The fix moved shape from dominant to
*one of four* axes. The user then asked for shape to be *re-emphasized*
as the tie-breaker among holy-grail candidates — which is what this
ordering does: shape is now the largest single weight, but profit
(0.25), loss (0.20), and win prob (0.30) collectively outweigh shape
(0.25), so a small-profit spread that happens to fit the drawn shape
perfectly still loses to a long call with materially more profit and
a comparable win rate. The leg-count penalty further nudges ties
toward fewer legs.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from .payoff import (
    RiskProfile,
    SynthesizedLeg,
    batch_payoff,
    combo_payoff,
    evaluate_risk,
    leg_arrays,
    risk_grid,
)
from .probability import win_probability


@dataclass(frozen=True)
class ScoredCombo:
    legs: list[SynthesizedLeg]
    risk: RiskProfile
    shape_score: float  # 0..1, higher = closer shape match
    profit_score: float  # 0..1, higher = larger absolute max profit
    loss_score: float  # 0..1, higher = smaller absolute max loss
    win_probability: float  # 0..1, P(profit at expiry); 0.5 (neutral) if spot/iv/years unknown
    rupee_score: (
        float | None
    )  # 0..1, closeness to a user-set rupee profit/loss target; None if unset
    leg_count_penalty: float  # additive subtractor applied to the base score (>= 0)
    score: float  # final ranking score (base blend minus penalty)


def _shape_score(target: np.ndarray, candidates: np.ndarray) -> np.ndarray:
    """
    Shape match invariant to the target's absolute scale — a user drawing a
    curve on screen has no way to know what P&L numbers are realistic for a
    given underlying, so what matters is direction and relative proportions,
    not literal rupee values.

    Finds the best-fit scale `alpha` (least squares) mapping each candidate
    curve (one row of `candidates`) onto the target, then scores by the
    residual after that rescaling. A negative or ~zero `alpha` means the best
    "fit" is a flat or mirror-image curve (e.g. matching a drawn profit hump
    with a loss hump) — that's not a shape match, so it scores 0 rather than
    being rewarded for accidentally correlating.
    """
    denom = (candidates * candidates).sum(axis=-1)
    flat = denom < 1e-9
    alpha = (candidates * target).sum(axis=-1) / np.where(flat, 1.0, denom)
    residual = target - alpha[..., None] * candidates
    target_spread = float(np.std(target)) + 1e-9
    normalized_rmse = np.sqrt(np.mean(residual**2, axis=-1)) / target_spread
    return np.where(flat | (alpha <= 0), 0.0, 1.0 / (1.0 + normalized_rmse))


def _profit_score(max_profit: np.ndarray, normalization: float) -> np.ndarray:
    """
    Absolute max profit, normalized to [0, 1] against the chain's
    `normalization` benchmark (computed by the caller from the candidate
    premiums — see `search.synthesize`).

    - Unlimited upside (naked long call past the highest strike) -> 1.0
    - Zero or negative -> 0.0
    - Anything in between saturates at 1.0 once it crosses the benchmark

    This is the score that gives "want more profit, not legs that give
    very little" teeth: two combos with identical shape and identical
    win probability get ranked by absolute reward, not by their shape's
    P/L ratio.
    """
    if normalization <= 0:
        return np.zeros_like(max_profit)
    return np.where(max_profit > 0, np.minimum(max_profit / normalization, 1.0), 0.0)


def _loss_score(max_loss: np.ndarray, normalization: float) -> np.ndarray:
    """
    Absolute max loss, inverted and normalized to [0, 1] (higher = better,
    i.e. smaller loss). `normalization` is the same benchmark used by
    `_profit_score`.

    - Unlimited downside (naked short call past the highest strike) -> 0.0
    - Zero or positive max loss (can't lose, e.g. fully hedged or the
      payoff stays non-negative across the grid) -> 1.0
    - Anything in between linearly interpolates

    Note: `max_loss` is a non-positive number in practice (it's the min of
    the payoff curve), so `max_loss / normalization` is negative or zero;
    we add it to 1.0 to flip the sign.
    """
    if normalization <= 0:
        return np.zeros_like(max_loss)
    return np.where(max_loss >= 0, 1.0, np.clip(1.0 + max_loss / normalization, 0.0, 1.0))


def _rupee_score(
    max_profit: np.ndarray,
    max_loss: np.ndarray,
    target_max_profit: float | None,
    target_max_loss: float | None,
) -> np.ndarray | None:
    """
    Closeness of a combo's actual max profit/loss (per lot — one lot per
    leg, same convention as `RiskProfile.max_profit`/`max_loss`) to rupee
    targets the user typed in directly, as opposed to inferring "enough
    profit" from a chain-relative heuristic (see `_profit_score`).

    Returns `None` when neither target is set, so callers can tell "the
    user didn't ask for a rupee target" apart from "asked for one and
    missed it" — the former should not affect ranking at all.

    Each side that *is* set contributes independently, then the two are
    averaged:

    - Profit target is a floor ("I want to make at least this much"):
      max_profit >= target scores 1.0 (unlimited profit always clears the
      floor); short of it scales down linearly to 0 at zero profit.
    - Loss target is a ceiling ("I don't want to lose more than this"):
      |max_loss| <= target scores 1.0, tapering to 0 as the actual loss
      grows to double the target; unlimited loss scores 0.
    """
    scores = []
    if target_max_profit is not None and target_max_profit > 0:
        scores.append(
            np.where(max_profit > 0, np.minimum(max_profit / target_max_profit, 1.0), 0.0)
        )
    if target_max_loss is not None and target_max_loss > 0:
        ratio = np.abs(np.minimum(max_loss, 0.0)) / target_max_loss
        scores.append(np.clip(2.0 - ratio, 0.0, 1.0))
    if not scores:
        return None
    return sum(scores) / len(scores)


def score_batch(
    prices: np.ndarray,
    target: np.ndarray,
    legs: tuple[np.ndarray, ...],
    lot_size: int,
    shape_weight: float,
    profit_weight: float,
    loss_weight: float,
    win_prob_weight: float,
    leg_count_penalty: float = 0.0,
    profit_normalization: float = 50_000.0,
    spot: float | None = None,
    iv: float | None = None,
    years: float | None = None,
    rupee_weight: float = 0.0,
    target_max_profit: float | None = None,
    target_max_loss: float | None = None,
) -> dict[str, np.ndarray | float | None]:
    """
    The one scoring implementation (see `score_combo` for the blend), over many
    combos of the same leg count at once. `legs` is `payoff.leg_arrays` shaped
    (combos, legs_per_combo). Every returned array has one entry per combo.
    """
    strikes, direction, sign, _, qty = legs
    combos, leg_count = strikes.shape
    payoff = batch_payoff(prices, legs, lot_size)
    shape = _shape_score(target, payoff)

    # The points `risk_grid` adds to `prices` (the combo's strikes, 0, two beyond the top strike). Shape stays
    # on `prices`/`target` because the target curve is only defined there.
    top = strikes.max(axis=1)
    step = float(prices[-1] - prices[-2]) if len(prices) >= 2 else 0.0
    steps = np.full(combos, step) if step > 0 else np.maximum(top * 0.01, 1.0)
    extra = np.column_stack([strikes, np.zeros(combos), top + steps, top + 2 * steps])
    extra_payoff = batch_payoff(extra, legs, lot_size)
    # Past the highest strike only the calls still move, so their net quantity is the right-edge slope.
    slope = (np.where(direction > 0, sign * qty, 0.0)).sum(axis=1) * lot_size
    max_profit = np.where(
        slope > 1e-9, math.inf, np.maximum(payoff.max(axis=1), extra_payoff.max(axis=1))
    )
    max_loss = np.where(
        slope < -1e-9, -math.inf, np.minimum(payoff.min(axis=1), extra_payoff.min(axis=1))
    )

    win_p = 0.5
    if spot and spot > 0 and iv and iv > 0 and years and years > 0:
        # The payoff's sign is constant only beyond the LAST BREAKEVEN, not beyond the drawn grid: a curve narrower
        # than the breakevens gave the whole tail probability 0 (a long call 24500 at 24250 read 0.00 vs 0.41).
        # Evaluate over the lognormal's own +/-6 sigma range as well. A repeated price is a zero-width segment.
        span = 6.0 * iv * math.sqrt(years)
        shared = np.concatenate(
            [prices, np.linspace(spot * math.exp(-span), spot * math.exp(span), 241)]
        )
        win_prices = np.sort(
            np.concatenate([np.broadcast_to(shared, (combos, len(shared))), extra], axis=1), axis=1
        )
        win_p = win_probability(
            win_prices, batch_payoff(win_prices, legs, lot_size), spot, iv, years
        )
    win_p = np.broadcast_to(win_p, (combos,))

    profit_s = _profit_score(max_profit, profit_normalization)
    loss_s = _loss_score(max_loss, profit_normalization)
    rupee_s = _rupee_score(max_profit, max_loss, target_max_profit, target_max_loss)
    base = (
        shape_weight * shape
        + profit_weight * profit_s
        + loss_weight * loss_s
        + win_prob_weight * win_p
        + rupee_weight * (rupee_s if rupee_s is not None else 0.0)
    )
    penalty = max(0.0, leg_count_penalty) * max(0, leg_count - 1)
    return {
        "shape": shape,
        "profit": profit_s,
        "loss": loss_s,
        "win_probability": win_p,
        "rupee": rupee_s,
        "penalty": penalty,
        "score": np.maximum(0.0, base - penalty),
    }


def score_combo(
    prices: np.ndarray,
    target: np.ndarray,
    legs: list[SynthesizedLeg],
    lot_size: int,
    shape_weight: float,
    profit_weight: float,
    loss_weight: float,
    win_prob_weight: float,
    leg_count_penalty: float = 0.0,
    profit_normalization: float = 50_000.0,
    spot: float | None = None,
    iv: float | None = None,
    years: float | None = None,
    rupee_weight: float = 0.0,
    target_max_profit: float | None = None,
    target_max_loss: float | None = None,
) -> ScoredCombo:
    """
    Blend four axes into a base score, then subtract a leg-count penalty:

        base   = shape_weight * shape
               + profit_weight * profit_score
               + loss_weight * loss_score
               + win_prob_weight * win_probability
        score  = max(0.0, base - leg_count_penalty * (len(legs) - 1))

    The penalty is per extra leg beyond the first (a 1-leg combo has no
    penalty; a 2-leg combo gets one unit; a 4-leg gets three units). The
    multiplier is supplied by the caller (`search.synthesize` defaults
    to 0.03, i.e. a 3% per-leg fee haircut). The penalty is small enough
    to be a tie-breaker, not a veto — a 4-leg combo with clearly better
    shape / win prob / profit / loss still wins over a 1-leg alternative
    with marginal benefits.

    The final score is clamped at 0 so a long penalty against an
    otherwise-mediocre combo doesn't produce a negative ranking score
    (which would interact oddly with sort orders downstream).

    `rupee_weight`/`target_max_profit`/`target_max_loss` add a fifth,
    opt-in axis: closeness to a rupee profit/loss the user typed directly
    (see `_rupee_score`), on top of — not instead of — the four shape/
    profit/loss/win-prob axes above. Defaulted to inert (weight 0, no
    targets) so existing callers are unaffected; a caller that wants rupee
    targets to matter passes a nonzero `rupee_weight` and should reduce the
    other weights so the total still reflects the intended priority split.
    """
    parts = score_batch(
        prices,
        target,
        tuple(a[None, :] for a in leg_arrays(legs)),
        lot_size,
        shape_weight,
        profit_weight,
        loss_weight,
        win_prob_weight,
        leg_count_penalty,
        profit_normalization,
        spot,
        iv,
        years,
        rupee_weight,
        target_max_profit,
        target_max_loss,
    )
    # The full profile (breakevens, P/L ratio) is only needed for a combo that is returned, not to rank it.
    risk_prices = risk_grid(prices, legs)
    risk = evaluate_risk(risk_prices, combo_payoff(risk_prices, legs, lot_size))
    return ScoredCombo(
        legs=legs,
        risk=risk,
        shape_score=float(parts["shape"][0]),
        profit_score=float(parts["profit"][0]),
        loss_score=float(parts["loss"][0]),
        win_probability=float(parts["win_probability"][0]),
        rupee_score=None if parts["rupee"] is None else float(parts["rupee"][0]),
        leg_count_penalty=parts["penalty"],
        score=float(parts["score"][0]),
    )
