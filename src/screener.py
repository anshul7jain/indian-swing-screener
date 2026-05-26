from __future__ import annotations

import pandas as pd

from .config import DEFAULT_BENCHMARK_SYMBOL
from .data import fetch_history
from .indicators import add_indicators, latest_complete_row
from .strategies import evaluate_strategies


def _sector_scores(latest_rows: pd.DataFrame) -> dict[str, float]:
    if latest_rows.empty:
        return {}

    sector_strength = (
        latest_rows.assign(
            weighted_return=lambda df: (df["ret_3m"].fillna(0) * 0.65)
            + (df["ret_6m"].fillna(0) * 0.35)
        )
        .groupby("sector", as_index=False)["weighted_return"]
        .mean()
    )
    sector_strength["sector_score"] = sector_strength["weighted_return"].rank(pct=True) * 100
    return dict(zip(sector_strength["sector"], sector_strength["sector_score"], strict=False))


def collect_latest_rows(
    universe: pd.DataFrame,
    period: str = "18mo",
    max_symbols: int | None = None,
) -> tuple[pd.DataFrame, dict[str, pd.DataFrame], list[str]]:
    rows: list[dict[str, object]] = []
    histories: dict[str, pd.DataFrame] = {}
    failures: list[str] = []
    benchmark_latest = pd.Series(dtype="float64")

    try:
        benchmark_history = add_indicators(fetch_history(DEFAULT_BENCHMARK_SYMBOL, period))
        benchmark_latest = latest_complete_row(benchmark_history)
        if benchmark_latest.empty:
            failures.append(f"{DEFAULT_BENCHMARK_SYMBOL}: benchmark indicators unavailable")
    except Exception as exc:  # noqa: BLE001 - benchmark loss should not break the app.
        failures.append(f"{DEFAULT_BENCHMARK_SYMBOL}: {exc}")

    sample = universe.head(max_symbols) if max_symbols else universe
    for stock in sample.itertuples(index=False):
        try:
            history = fetch_history(stock.yahoo_symbol, period)
            if history.empty or len(history) < 210:
                failures.append(f"{stock.symbol}: not enough price history")
                continue

            enriched = add_indicators(history)
            enriched["Close_prev"] = enriched["Close"].shift(1)
            enriched["High_prev"] = enriched["High"].shift(1)
            enriched["Low_prev"] = enriched["Low"].shift(1)
            latest = latest_complete_row(enriched)
            if latest.empty:
                failures.append(f"{stock.symbol}: indicators unavailable")
                continue

            benchmark_ret_3m = benchmark_latest.get("ret_3m", pd.NA)
            benchmark_ret_6m = benchmark_latest.get("ret_6m", pd.NA)
            histories[stock.symbol] = enriched
            rows.append(
                {
                    "symbol": stock.symbol,
                    "yahoo_symbol": stock.yahoo_symbol,
                    "name": stock.name,
                    "sector": stock.sector,
                    "date": latest.name.date().isoformat(),
                    "benchmark_close": benchmark_latest.get("Close", pd.NA),
                    "benchmark_sma_50": benchmark_latest.get("sma_50", pd.NA),
                    "benchmark_sma_200": benchmark_latest.get("sma_200", pd.NA),
                    "benchmark_sma_200_slope_20": benchmark_latest.get("sma_200_slope_20", pd.NA),
                    "benchmark_ret_3m": benchmark_ret_3m,
                    "benchmark_ret_6m": benchmark_ret_6m,
                    "relative_strength_3m": latest.get("ret_3m", pd.NA) - benchmark_ret_3m,
                    "relative_strength_6m": latest.get("ret_6m", pd.NA) - benchmark_ret_6m,
                    **latest.to_dict(),
                }
            )
        except Exception as exc:  # noqa: BLE001 - keep the dashboard resilient per-symbol.
            failures.append(f"{stock.symbol}: {exc}")

    return pd.DataFrame(rows), histories, failures


def screen_universe(
    universe: pd.DataFrame,
    period: str = "18mo",
    min_score: float = 65,
    max_symbols: int | None = None,
) -> tuple[pd.DataFrame, dict[str, pd.DataFrame], list[str]]:
    latest_rows, histories, failures = collect_latest_rows(universe, period, max_symbols)
    if latest_rows.empty:
        return pd.DataFrame(), histories, failures

    sector_scores = _sector_scores(latest_rows)
    signal_rows: list[dict[str, object]] = []

    for _, row in latest_rows.iterrows():
        sector_score = round(sector_scores.get(row["sector"], 50), 1)
        for signal in evaluate_strategies(row, sector_score):
            if signal.score < min_score:
                continue
            signal_rows.append(
                {
                    "date": row["date"],
                    "symbol": row["symbol"],
                    "name": row["name"],
                    "sector": row["sector"],
                    "side": signal.side,
                    "sector_score": sector_score,
                    "strategy": signal.strategy,
                    "signal": signal.signal,
                    "score": signal.score,
                    "close": round(float(row["Close"]), 2),
                    "entry": signal.entry,
                    "stop": signal.stop,
                    "target": signal.target,
                    "risk_pct": signal.risk_pct,
                    "reward_risk": signal.reward_risk,
                    "rsi_14": round(float(row["rsi_14"]), 1),
                    "volume_ratio": round(float(row["volume_ratio"]), 2),
                    "atr_pct": round(float(row["atr_pct"]) * 100, 2),
                    "avg_value_cr": round(float(row["avg_value_20"]) / 10_000_000, 2),
                    "ret_1m_pct": round(float(row["ret_1m"]) * 100, 2),
                    "ret_3m_pct": round(float(row["ret_3m"]) * 100, 2),
                    "ret_6m_pct": round(float(row["ret_6m"]) * 100, 2),
                    "relative_strength_3m_pct": round(float(row["relative_strength_3m"]) * 100, 2),
                    "distance_to_52w_high_pct": round(float(row["distance_to_52w_high"]) * 100, 2),
                    "distance_to_52w_low_pct": round(float(row["distance_to_52w_low"]) * 100, 2),
                    "reasons": signal.reasons,
                }
            )

    signals = pd.DataFrame(signal_rows)
    if signals.empty:
        return signals, histories, failures

    signals = signals.sort_values(
        by=["score", "sector_score", "relative_strength_3m_pct"],
        ascending=[False, False, False],
    ).reset_index(drop=True)
    return signals, histories, failures
