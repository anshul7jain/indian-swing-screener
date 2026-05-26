from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd

MIN_AVG_VALUE = 50_000_000
MAX_ATR_PCT = 0.08
MAX_RISK_PCT = 7.5


@dataclass(frozen=True)
class StrategySignal:
    side: str
    strategy: str
    signal: str
    score: float
    entry: float
    stop: float
    target: float
    risk_pct: float
    reward_risk: float
    reasons: str


def _safe_float(value: object, default: float = math.nan) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out


def _long_risk_plan(close: float, atr: float, low_10: float) -> tuple[float, float, float, float, float]:
    entry = close
    atr_stop = close - (2 * atr)
    swing_stop = low_10 if not math.isnan(low_10) else atr_stop
    stop = max(min(atr_stop, swing_stop), close * 0.88)
    risk = max(entry - stop, 0.01)
    target = entry + (2 * risk)
    risk_pct = (risk / entry) * 100
    reward_risk = (target - entry) / risk
    return entry, stop, target, risk_pct, reward_risk


def _short_risk_plan(close: float, atr: float, high_10: float) -> tuple[float, float, float, float, float]:
    entry = close
    atr_stop = close + (2 * atr)
    swing_stop = high_10 if not math.isnan(high_10) else atr_stop
    stop = min(max(atr_stop, swing_stop), close * 1.12)
    risk = max(stop - entry, 0.01)
    target = entry - (2 * risk)
    risk_pct = (risk / entry) * 100
    reward_risk = (entry - target) / risk
    return entry, stop, target, risk_pct, reward_risk


def _market_regime(row: pd.Series) -> tuple[bool, bool, str]:
    close = _safe_float(row.get("benchmark_close"))
    sma_50 = _safe_float(row.get("benchmark_sma_50"))
    sma_200 = _safe_float(row.get("benchmark_sma_200"))
    slope = _safe_float(row.get("benchmark_sma_200_slope_20"), 0)

    if any(math.isnan(value) for value in [close, sma_50, sma_200]):
        return True, False, "market unavailable"

    long_ok = close > sma_50 > sma_200 and slope >= 0
    short_ok = close < sma_50 < sma_200 or close < sma_200 and slope < 0
    if long_ok:
        label = "NIFTY uptrend"
    elif short_ok:
        label = "NIFTY downtrend"
    else:
        label = "NIFTY neutral"
    return long_ok, short_ok, label


def _liquid_and_controlled(row: pd.Series) -> tuple[bool, list[str]]:
    avg_value = _safe_float(row.get("avg_value_20"), MIN_AVG_VALUE)
    atr_pct = _safe_float(row.get("atr_pct"), 0)
    reasons: list[str] = []

    if avg_value < MIN_AVG_VALUE:
        return False, reasons
    reasons.append("liquid")

    if atr_pct > MAX_ATR_PCT:
        return False, reasons
    reasons.append("ATR controlled")
    return True, reasons


def _relative_strength_ok(row: pd.Series, side: str) -> bool:
    rel_3m = _safe_float(row.get("relative_strength_3m"), 0)
    rel_6m = _safe_float(row.get("relative_strength_6m"), 0)
    if side == "Long":
        return rel_3m > 0 and rel_6m >= -0.03
    return rel_3m < 0 and rel_6m <= 0.03


def _long_trend_template(row: pd.Series) -> bool:
    close = _safe_float(row.get("Close"))
    sma_50 = _safe_float(row.get("sma_50"))
    sma_150 = _safe_float(row.get("sma_150"))
    sma_200 = _safe_float(row.get("sma_200"))
    ema_50 = _safe_float(row.get("ema_50"))
    ema_150 = _safe_float(row.get("ema_150"))
    ema_200 = _safe_float(row.get("ema_200"))
    slope_200 = _safe_float(row.get("sma_200_slope_20"))
    dist_high = _safe_float(row.get("distance_to_52w_high"))
    dist_low = _safe_float(row.get("distance_to_52w_low"))

    required = [close, sma_50, sma_150, sma_200, ema_50, ema_150, ema_200, slope_200, dist_high, dist_low]
    if any(math.isnan(value) for value in required):
        return False

    return (
        close > sma_50 > sma_150 > sma_200
        and close > ema_50 > ema_150 > ema_200
        and slope_200 > 0
        and dist_high >= -0.25
        and dist_low >= 0.30
    )


def _short_trend_template(row: pd.Series) -> bool:
    close = _safe_float(row.get("Close"))
    sma_50 = _safe_float(row.get("sma_50"))
    sma_150 = _safe_float(row.get("sma_150"))
    sma_200 = _safe_float(row.get("sma_200"))
    ema_50 = _safe_float(row.get("ema_50"))
    ema_150 = _safe_float(row.get("ema_150"))
    ema_200 = _safe_float(row.get("ema_200"))
    slope_200 = _safe_float(row.get("sma_200_slope_20"))
    dist_low = _safe_float(row.get("distance_to_52w_low"))

    required = [close, sma_50, sma_150, sma_200, ema_50, ema_150, ema_200, slope_200, dist_low]
    if any(math.isnan(value) for value in required):
        return False

    return close < sma_50 < sma_150 < sma_200 and close < ema_50 < ema_150 < ema_200 and slope_200 < 0 and dist_low <= 0.35


def breakout_signal(row: pd.Series, sector_score: float = 50) -> StrategySignal | None:
    close = _safe_float(row.get("Close"))
    rsi = _safe_float(row.get("rsi_14"))
    atr = _safe_float(row.get("atr_14"))
    low_10 = _safe_float(row.get("low_10_prev"))
    high_20 = _safe_float(row.get("high_20_prev"))
    dist_high = _safe_float(row.get("distance_to_52w_high"))
    volume_ratio = _safe_float(row.get("volume_ratio"), 1)
    ret_3m = _safe_float(row.get("ret_3m"), 0)
    ret_6m = _safe_float(row.get("ret_6m"), 0)

    if any(math.isnan(value) for value in [close, rsi, atr, dist_high]):
        return None

    market_long_ok, _, market_label = _market_regime(row)
    liquidity_ok, quality_reasons = _liquid_and_controlled(row)
    trend_ok = _long_trend_template(row)
    breakout_ok = close > high_20 if not math.isnan(high_20) else dist_high >= -0.08
    rsi_ok = 52 <= rsi <= 74
    strength_ok = ret_3m > 0.03 and ret_6m > 0
    relative_strength_ok = _relative_strength_ok(row, "Long")

    if not all([market_long_ok, liquidity_ok, trend_ok, breakout_ok, rsi_ok, strength_ok, relative_strength_ok]):
        return None

    entry, stop, target, risk_pct, reward_risk = _long_risk_plan(close, atr, low_10)
    if risk_pct > MAX_RISK_PCT:
        return None

    score = 65
    score += min(10, max(0, (dist_high + 0.25) * 40))
    score += 8 if volume_ratio >= 1.3 else min(6, max(0, volume_ratio * 3))
    score += min(8, max(0, ret_3m * 40))
    score += min(5, max(0, sector_score / 20))
    score += 4 if risk_pct <= 5 else 0

    reasons = ["50/150/200 uptrend", "relative strength", "20d breakout", market_label, *quality_reasons]
    if volume_ratio >= 1.3:
        reasons.append("volume expansion")
    if sector_score >= 60:
        reasons.append("strong sector")

    return StrategySignal(
        side="Long",
        strategy="Quality Momentum Breakout",
        signal="Long watch",
        score=round(score, 1),
        entry=round(entry, 2),
        stop=round(stop, 2),
        target=round(target, 2),
        risk_pct=round(risk_pct, 2),
        reward_risk=round(reward_risk, 2),
        reasons=", ".join(reasons),
    )


def pullback_signal(row: pd.Series, sector_score: float = 50) -> StrategySignal | None:
    close = _safe_float(row.get("Close"))
    high = _safe_float(row.get("High"))
    low = _safe_float(row.get("Low"))
    prev_high = _safe_float(row.get("High_prev"))
    ema_20 = _safe_float(row.get("ema_20"))
    rsi = _safe_float(row.get("rsi_14"))
    atr = _safe_float(row.get("atr_14"))
    low_10 = _safe_float(row.get("low_10_prev"))
    dist_ema = _safe_float(row.get("distance_to_ema_20"))
    dist_high = _safe_float(row.get("distance_to_52w_high"), -1)
    ret_3m = _safe_float(row.get("ret_3m"), 0)
    volume_ratio = _safe_float(row.get("volume_ratio"), 1)

    if any(math.isnan(value) for value in [close, high, low, ema_20, rsi, atr, dist_ema]):
        return None

    market_long_ok, _, market_label = _market_regime(row)
    liquidity_ok, quality_reasons = _liquid_and_controlled(row)
    trend_ok = _long_trend_template(row)
    touched_ema = low <= ema_20 * 1.02 or abs(dist_ema) <= 0.025
    confirmation = close > prev_high if not math.isnan(prev_high) else close > high * 0.98
    not_too_extended = -0.18 <= dist_high <= -0.02
    rsi_ok = 48 <= rsi <= 67
    relative_strength_ok = _relative_strength_ok(row, "Long")

    if not all([market_long_ok, liquidity_ok, trend_ok, touched_ema, confirmation, not_too_extended, rsi_ok, relative_strength_ok]):
        return None

    entry, stop, target, risk_pct, reward_risk = _long_risk_plan(close, atr, low_10)
    if risk_pct > MAX_RISK_PCT:
        return None

    score = 66
    score += 8 if volume_ratio >= 1.1 else min(5, max(0, volume_ratio * 3))
    score += min(8, max(0, ret_3m * 40))
    score += min(5, max(0, sector_score / 20))
    score += 5 if risk_pct <= 5 else 0

    reasons = ["50/150/200 uptrend", "20 EMA pullback", "bounce above prior high", "relative strength", market_label, *quality_reasons]
    if sector_score >= 60:
        reasons.append("strong sector")

    return StrategySignal(
        side="Long",
        strategy="Quality Trend Pullback",
        signal="Long watch",
        score=round(score, 1),
        entry=round(entry, 2),
        stop=round(stop, 2),
        target=round(target, 2),
        risk_pct=round(risk_pct, 2),
        reward_risk=round(reward_risk, 2),
        reasons=", ".join(reasons),
    )


def short_breakdown_signal(row: pd.Series, sector_score: float = 50) -> StrategySignal | None:
    close = _safe_float(row.get("Close"))
    rsi = _safe_float(row.get("rsi_14"))
    atr = _safe_float(row.get("atr_14"))
    high_10 = _safe_float(row.get("high_10_prev"))
    low_20 = _safe_float(row.get("low_20_prev"))
    dist_low = _safe_float(row.get("distance_to_52w_low"))
    volume_ratio = _safe_float(row.get("volume_ratio"), 1)
    ret_3m = _safe_float(row.get("ret_3m"), 0)
    ret_6m = _safe_float(row.get("ret_6m"), 0)
    weak_sector_score = 100 - sector_score

    if any(math.isnan(value) for value in [close, rsi, atr, dist_low]):
        return None

    _, market_short_ok, market_label = _market_regime(row)
    liquidity_ok, quality_reasons = _liquid_and_controlled(row)
    trend_ok = _short_trend_template(row)
    breakdown_ok = close < low_20 if not math.isnan(low_20) else dist_low <= 0.20
    rsi_ok = 26 <= rsi <= 50
    weakness_ok = ret_3m < -0.03 and ret_6m < 0
    relative_weakness_ok = _relative_strength_ok(row, "Short")

    if not all([market_short_ok, liquidity_ok, trend_ok, breakdown_ok, rsi_ok, weakness_ok, relative_weakness_ok]):
        return None

    entry, stop, target, risk_pct, reward_risk = _short_risk_plan(close, atr, high_10)
    if risk_pct > MAX_RISK_PCT or target <= 0:
        return None

    score = 65
    score += min(8, max(0, (0.35 - dist_low) * 25))
    score += 8 if volume_ratio >= 1.3 else min(6, max(0, volume_ratio * 3))
    score += min(8, max(0, abs(ret_3m) * 40))
    score += min(5, max(0, weak_sector_score / 20))
    score += 4 if risk_pct <= 5 else 0

    reasons = ["50/150/200 downtrend", "relative weakness", "20d breakdown", market_label, *quality_reasons]
    if volume_ratio >= 1.3:
        reasons.append("volume expansion")
    if weak_sector_score >= 60:
        reasons.append("weak sector")

    return StrategySignal(
        side="Short",
        strategy="Market Downtrend Breakdown",
        signal="Short watch",
        score=round(score, 1),
        entry=round(entry, 2),
        stop=round(stop, 2),
        target=round(target, 2),
        risk_pct=round(risk_pct, 2),
        reward_risk=round(reward_risk, 2),
        reasons=", ".join(reasons),
    )


def short_rally_failure_signal(row: pd.Series, sector_score: float = 50) -> StrategySignal | None:
    close = _safe_float(row.get("Close"))
    high = _safe_float(row.get("High"))
    low = _safe_float(row.get("Low"))
    prev_low = _safe_float(row.get("Low_prev"))
    ema_20 = _safe_float(row.get("ema_20"))
    rsi = _safe_float(row.get("rsi_14"))
    atr = _safe_float(row.get("atr_14"))
    high_10 = _safe_float(row.get("high_10_prev"))
    dist_ema = _safe_float(row.get("distance_to_ema_20"))
    ret_3m = _safe_float(row.get("ret_3m"), 0)
    volume_ratio = _safe_float(row.get("volume_ratio"), 1)
    weak_sector_score = 100 - sector_score

    if any(math.isnan(value) for value in [close, high, low, ema_20, rsi, atr, dist_ema]):
        return None

    _, market_short_ok, market_label = _market_regime(row)
    liquidity_ok, quality_reasons = _liquid_and_controlled(row)
    trend_ok = _short_trend_template(row)
    rallied_to_ema = high >= ema_20 * 0.98 or abs(dist_ema) <= 0.035
    rejection = close < prev_low if not math.isnan(prev_low) else close < low * 1.02
    rsi_ok = 32 <= rsi <= 55
    relative_weakness_ok = _relative_strength_ok(row, "Short")

    if not all([market_short_ok, liquidity_ok, trend_ok, rallied_to_ema, rejection, rsi_ok, relative_weakness_ok]):
        return None

    entry, stop, target, risk_pct, reward_risk = _short_risk_plan(close, atr, high_10)
    if risk_pct > MAX_RISK_PCT or target <= 0:
        return None

    score = 66
    score += 8 if volume_ratio >= 1.1 else min(5, max(0, volume_ratio * 3))
    score += min(8, max(0, abs(ret_3m) * 40))
    score += min(5, max(0, weak_sector_score / 20))
    score += 5 if risk_pct <= 5 else 0

    reasons = ["50/150/200 downtrend", "20 EMA rally failure", "relative weakness", market_label, *quality_reasons]
    if weak_sector_score >= 60:
        reasons.append("weak sector")

    return StrategySignal(
        side="Short",
        strategy="Bear Rally Failure",
        signal="Short watch",
        score=round(score, 1),
        entry=round(entry, 2),
        stop=round(stop, 2),
        target=round(target, 2),
        risk_pct=round(risk_pct, 2),
        reward_risk=round(reward_risk, 2),
        reasons=", ".join(reasons),
    )


def evaluate_strategies(row: pd.Series, sector_score: float = 50) -> list[StrategySignal]:
    signals = []
    for evaluator in (breakout_signal, pullback_signal, short_breakdown_signal, short_rally_failure_signal):
        signal = evaluator(row, sector_score)
        if signal is not None:
            signals.append(signal)
    return signals
