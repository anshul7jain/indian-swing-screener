from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

import pandas as pd
import yfinance as yf

from .config import DEFAULT_BENCHMARK_SYMBOL
from .indicators import add_indicators
from .screener import _sector_scores
from .strategies import evaluate_strategies


@dataclass(frozen=True)
class BacktestConfig:
    start_date: str = "2024-01-01"
    min_score: float = 85
    max_symbols: int | None = 40
    max_holding_days: int = 30
    risk_per_trade_pct: float = 1.0
    max_long_positions: int = 10
    max_short_positions: int = 10
    round_trip_cost_pct: float = 0.35
    stalled_exit_days: int = 10


def _download_start(start_date: str) -> str:
    start = pd.Timestamp(start_date).date() - timedelta(days=430)
    return start.isoformat()


def _fetch_history_range(yahoo_symbol: str, start: str, end: str | None = None) -> pd.DataFrame:
    df = yf.download(
        yahoo_symbol,
        start=start,
        end=end,
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
    )

    if df.empty:
        return df

    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [col[0] for col in df.columns]

    expected = ["Open", "High", "Low", "Close", "Adj Close", "Volume"]
    available = [col for col in expected if col in df.columns]
    df = df[available].dropna(subset=["Open", "High", "Low", "Close"])
    df.index = pd.to_datetime(df.index)
    return df


def _prepare_benchmark(config: BacktestConfig) -> tuple[pd.DataFrame, list[str]]:
    failures: list[str] = []
    try:
        history = _fetch_history_range(DEFAULT_BENCHMARK_SYMBOL, _download_start(config.start_date))
        if history.empty or len(history) < 230:
            return pd.DataFrame(), [f"{DEFAULT_BENCHMARK_SYMBOL}: not enough benchmark history"]
        return add_indicators(history), failures
    except Exception as exc:  # noqa: BLE001 - keep backtests resilient if benchmark fetch fails.
        failures.append(f"{DEFAULT_BENCHMARK_SYMBOL}: {exc}")
        return pd.DataFrame(), failures


def _prepare_histories(
    universe: pd.DataFrame,
    config: BacktestConfig,
) -> tuple[dict[str, pd.DataFrame], list[str]]:
    histories: dict[str, pd.DataFrame] = {}
    failures: list[str] = []
    sample = universe.head(config.max_symbols) if config.max_symbols else universe

    for stock in sample.itertuples(index=False):
        try:
            history = _fetch_history_range(stock.yahoo_symbol, _download_start(config.start_date))
            if history.empty or len(history) < 230:
                failures.append(f"{stock.symbol}: not enough price history")
                continue

            enriched = add_indicators(history)
            enriched["Close_prev"] = enriched["Close"].shift(1)
            enriched["High_prev"] = enriched["High"].shift(1)
            enriched["Low_prev"] = enriched["Low"].shift(1)
            enriched["symbol"] = stock.symbol
            enriched["name"] = stock.name
            enriched["sector"] = stock.sector
            histories[stock.symbol] = enriched
        except Exception as exc:  # noqa: BLE001 - keep backtest resilient per symbol.
            failures.append(f"{stock.symbol}: {exc}")

    return histories, failures


def _benchmark_values(benchmark_history: pd.DataFrame, run_date: pd.Timestamp) -> dict[str, object]:
    if benchmark_history.empty or run_date not in benchmark_history.index:
        return {
            "benchmark_close": pd.NA,
            "benchmark_sma_50": pd.NA,
            "benchmark_sma_200": pd.NA,
            "benchmark_sma_200_slope_20": pd.NA,
            "benchmark_ret_3m": pd.NA,
            "benchmark_ret_6m": pd.NA,
        }

    benchmark = benchmark_history.loc[run_date]
    return {
        "benchmark_close": benchmark.get("Close", pd.NA),
        "benchmark_sma_50": benchmark.get("sma_50", pd.NA),
        "benchmark_sma_200": benchmark.get("sma_200", pd.NA),
        "benchmark_sma_200_slope_20": benchmark.get("sma_200_slope_20", pd.NA),
        "benchmark_ret_3m": benchmark.get("ret_3m", pd.NA),
        "benchmark_ret_6m": benchmark.get("ret_6m", pd.NA),
    }


def _build_daily_rows(
    histories: dict[str, pd.DataFrame],
    benchmark_history: pd.DataFrame,
    run_date: pd.Timestamp,
) -> pd.DataFrame:
    rows = []
    benchmark = _benchmark_values(benchmark_history, run_date)
    benchmark_ret_3m = benchmark["benchmark_ret_3m"]
    benchmark_ret_6m = benchmark["benchmark_ret_6m"]

    for symbol, history in histories.items():
        if run_date not in history.index:
            continue
        row = history.loc[run_date]
        if row[["Close", "sma_50", "sma_150", "sma_200", "rsi_14", "atr_14"]].isna().any():
            continue
        rows.append(
            {
                "symbol": symbol,
                "name": row["name"],
                "sector": row["sector"],
                **benchmark,
                "relative_strength_3m": row.get("ret_3m", pd.NA) - benchmark_ret_3m,
                "relative_strength_6m": row.get("ret_6m", pd.NA) - benchmark_ret_6m,
                **row.to_dict(),
            }
        )
    return pd.DataFrame(rows)


def _capacity(side: str, active_positions: list[dict[str, object]], config: BacktestConfig) -> int:
    limit = config.max_long_positions if side == "Long" else config.max_short_positions
    open_count = sum(1 for position in active_positions if position["side"] == side)
    return max(0, limit - open_count)


def _select_orders(
    daily_rows: pd.DataFrame,
    active_positions: list[dict[str, object]],
    run_date: pd.Timestamp,
    config: BacktestConfig,
) -> list[dict[str, object]]:
    if daily_rows.empty:
        return []

    sector_scores = _sector_scores(daily_rows)
    active_symbols = {str(position["symbol"]) for position in active_positions}
    available = {
        "Long": _capacity("Long", active_positions, config),
        "Short": _capacity("Short", active_positions, config),
    }
    candidates: list[dict[str, object]] = []

    for _, row in daily_rows.iterrows():
        sector_score = round(sector_scores.get(row["sector"], 50), 1)
        for signal in evaluate_strategies(row, sector_score):
            if signal.score < config.min_score:
                continue
            candidates.append(
                {
                    "side": signal.side,
                    "symbol": row["symbol"],
                    "name": row["name"],
                    "sector": row["sector"],
                    "strategy": signal.strategy,
                    "score": signal.score,
                    "signal_date": run_date.date().isoformat(),
                    "planned_entry": signal.entry,
                    "planned_stop": signal.stop,
                    "planned_target": signal.target,
                    "risk_pct": signal.risk_pct,
                    "reasons": signal.reasons,
                }
            )

    orders: list[dict[str, object]] = []
    selected_symbols = set(active_symbols)
    for candidate in sorted(candidates, key=lambda item: item["score"], reverse=True):
        side = str(candidate["side"])
        symbol = str(candidate["symbol"])
        if available.get(side, 0) <= 0 or symbol in selected_symbols:
            continue
        orders.append(candidate)
        selected_symbols.add(symbol)
        available[side] -= 1

    return orders


def _open_position(
    order: dict[str, object],
    history: pd.DataFrame,
    run_date: pd.Timestamp,
) -> dict[str, object] | None:
    if run_date not in history.index:
        return None

    row = history.loc[run_date]
    entry = float(row["Open"]) if pd.notna(row["Open"]) else float(order["planned_entry"])
    side = str(order["side"])
    stop = float(order["planned_stop"])

    if side == "Long":
        risk = entry - stop
        if risk <= 0:
            return None
        target = entry + (2 * risk)
    else:
        risk = stop - entry
        if risk <= 0:
            return None
        target = entry - (2 * risk)
        if target <= 0:
            return None

    return {
        **order,
        "entry_date": run_date.date().isoformat(),
        "entry": round(entry, 2),
        "planned_target": round(target, 2),
        "current_stop": stop,
        "original_risk": risk,
        "bars_held": 0,
        "mfe_r": 0.0,
    }


def _close_position(
    position: dict[str, object],
    run_date: pd.Timestamp,
    exit_price: float,
    exit_reason: str,
    config: BacktestConfig,
) -> dict[str, object]:
    entry = float(position["entry"])
    risk = float(position["original_risk"])
    side = str(position["side"])
    gross_price_move = exit_price - entry if side == "Long" else entry - exit_price
    cost_value = entry * (config.round_trip_cost_pct / 100)
    net_price_move = gross_price_move - cost_value
    gross_return_pct = (gross_price_move / entry) * 100
    net_return_pct = gross_return_pct - config.round_trip_cost_pct

    return {
        **position,
        "exit_date": run_date.date().isoformat(),
        "exit": round(exit_price, 2),
        "exit_reason": exit_reason,
        "holding_days": int((run_date - pd.Timestamp(str(position["entry_date"]))).days),
        "holding_bars": int(position["bars_held"]) + 1,
        "gross_return_pct": round(gross_return_pct, 2),
        "return_pct": round(net_return_pct, 2),
        "cost_pct": config.round_trip_cost_pct,
        "r_multiple": round(net_price_move / risk, 2),
        "planned_stop": round(float(position["planned_stop"]), 2),
        "planned_target": round(float(position["planned_target"]), 2),
    }


def _process_position_day(
    position: dict[str, object],
    row: pd.Series,
    run_date: pd.Timestamp,
    config: BacktestConfig,
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    side = str(position["side"])
    entry = float(position["entry"])
    stop = float(position["current_stop"])
    target = float(position["planned_target"])
    risk = float(position["original_risk"])
    open_price = float(row["Open"])
    high = float(row["High"])
    low = float(row["Low"])
    close = float(row["Close"])
    ema_20 = row.get("ema_20")

    if side == "Long":
        if open_price <= stop:
            return _close_position(position, run_date, open_price, "gap_stop", config), None
        if open_price >= target:
            return _close_position(position, run_date, open_price, "gap_target", config), None

        hit_stop = low <= stop
        hit_target = high >= target
        if hit_stop and hit_target:
            return _close_position(position, run_date, stop, "stop_and_target_same_day", config), None
        if hit_stop:
            return _close_position(position, run_date, stop, "stop", config), None
        if hit_target:
            return _close_position(position, run_date, target, "target", config), None

        mfe_r = max(float(position["mfe_r"]), (high - entry) / risk)
        if int(position["bars_held"]) + 1 >= config.stalled_exit_days and mfe_r < 0.5:
            return _close_position(position, run_date, close, "stalled_exit", config), None
        if int(position["bars_held"]) + 1 >= config.max_holding_days:
            return _close_position(position, run_date, close, "time_exit", config), None

        new_stop = stop
        if mfe_r >= 1:
            new_stop = max(new_stop, entry)
        if mfe_r >= 1.5 and pd.notna(ema_20) and float(ema_20) < close:
            new_stop = max(new_stop, float(ema_20))
    else:
        if open_price >= stop:
            return _close_position(position, run_date, open_price, "gap_stop", config), None
        if open_price <= target:
            return _close_position(position, run_date, open_price, "gap_target", config), None

        hit_stop = high >= stop
        hit_target = low <= target
        if hit_stop and hit_target:
            return _close_position(position, run_date, stop, "stop_and_target_same_day", config), None
        if hit_stop:
            return _close_position(position, run_date, stop, "stop", config), None
        if hit_target:
            return _close_position(position, run_date, target, "target", config), None

        mfe_r = max(float(position["mfe_r"]), (entry - low) / risk)
        if int(position["bars_held"]) + 1 >= config.stalled_exit_days and mfe_r < 0.5:
            return _close_position(position, run_date, close, "stalled_exit", config), None
        if int(position["bars_held"]) + 1 >= config.max_holding_days:
            return _close_position(position, run_date, close, "time_exit", config), None

        new_stop = stop
        if mfe_r >= 1:
            new_stop = min(new_stop, entry)
        if mfe_r >= 1.5 and pd.notna(ema_20) and float(ema_20) > close:
            new_stop = min(new_stop, float(ema_20))

    updated = {**position, "current_stop": new_stop, "mfe_r": mfe_r, "bars_held": int(position["bars_held"]) + 1}
    return None, updated


def _force_close_open_positions(
    active_positions: list[dict[str, object]],
    histories: dict[str, pd.DataFrame],
    last_date: pd.Timestamp,
    config: BacktestConfig,
) -> list[dict[str, object]]:
    trades = []
    for position in active_positions:
        history = histories[str(position["symbol"])]
        if last_date not in history.index:
            continue
        trades.append(_close_position(position, last_date, float(history.loc[last_date]["Close"]), "end_of_data", config))
    return trades


def _metrics(trades_df: pd.DataFrame, config: BacktestConfig) -> tuple[pd.DataFrame, dict[str, float]]:
    equity_trades = trades_df.sort_values(["exit_date", "entry_date"], ascending=[True, True]).copy()
    equity_trades["equity_r"] = equity_trades["r_multiple"].cumsum()
    equity_trades["equity_pct"] = equity_trades["equity_r"] * config.risk_per_trade_pct
    equity = equity_trades[["exit_date", "equity_r", "equity_pct"]].copy()
    equity["exit_date"] = pd.to_datetime(equity["exit_date"])
    equity["drawdown_pct"] = equity["equity_pct"] - equity["equity_pct"].cummax()

    wins = trades_df[trades_df["r_multiple"] > 0]
    losses = trades_df[trades_df["r_multiple"] <= 0]
    longs = trades_df[trades_df["side"] == "Long"]
    shorts = trades_df[trades_df["side"] == "Short"]
    metrics = {
        "trades": float(len(trades_df)),
        "long_trades": float(len(longs)),
        "short_trades": float(len(shorts)),
        "win_rate_pct": round((len(wins) / len(trades_df)) * 100, 2),
        "avg_return_pct": round(float(trades_df["return_pct"].mean()), 2),
        "avg_r": round(float(trades_df["r_multiple"].mean()), 2),
        "total_r": round(float(trades_df["r_multiple"].sum()), 2),
        "profit_factor": round(
            float(wins["r_multiple"].sum() / abs(losses["r_multiple"].sum())) if not losses.empty else 999.0,
            2,
        ),
        "max_drawdown_pct": round(float(equity["drawdown_pct"].min()), 2),
    }
    return equity, metrics


def _simulate_exit(
    history: pd.DataFrame,
    signal_date: pd.Timestamp,
    entry: float,
    stop: float,
    target: float,
    max_holding_days: int,
) -> dict[str, object] | None:
    future = history.loc[history.index > signal_date].head(max_holding_days)
    if future.empty:
        return None

    entry_date = future.index[0]
    entry = float(future.iloc[0]["Open"]) if pd.notna(future.iloc[0]["Open"]) else entry
    if entry <= stop:
        return None

    for day, row in future.iterrows():
        low = float(row["Low"])
        high = float(row["High"])

        hit_stop = low <= stop
        hit_target = high >= target
        if hit_stop and hit_target:
            exit_price = stop
            exit_reason = "stop_and_target_same_day"
        elif hit_stop:
            exit_price = stop
            exit_reason = "stop"
        elif hit_target:
            exit_price = target
            exit_reason = "target"
        else:
            continue

        return {
            "entry_date": entry_date.date().isoformat(),
            "exit_date": day.date().isoformat(),
            "entry": round(entry, 2),
            "exit": round(exit_price, 2),
            "exit_reason": exit_reason,
            "holding_days": int((day - entry_date).days),
            "return_pct": round(((exit_price / entry) - 1) * 100, 2),
        }

    last_day = future.index[-1]
    last_close = float(future.iloc[-1]["Close"])
    return {
        "entry_date": entry_date.date().isoformat(),
        "exit_date": last_day.date().isoformat(),
        "entry": round(entry, 2),
        "exit": round(last_close, 2),
        "exit_reason": "time_exit",
        "holding_days": int((last_day - entry_date).days),
        "return_pct": round(((last_close / entry) - 1) * 100, 2),
    }


def run_backtest(
    universe: pd.DataFrame,
    config: BacktestConfig,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, float], list[str]]:
    benchmark_history, benchmark_failures = _prepare_benchmark(config)
    histories, failures = _prepare_histories(universe, config)
    failures = benchmark_failures + failures
    if not histories:
        return pd.DataFrame(), pd.DataFrame(), {}, failures

    all_dates = sorted(set().union(*(set(history.index) for history in histories.values())))
    start = pd.Timestamp(config.start_date)
    trades: list[dict[str, object]] = []
    active_positions: list[dict[str, object]] = []
    pending_orders: list[dict[str, object]] = []

    for run_date in all_dates:
        if run_date < start:
            continue

        new_positions: list[dict[str, object]] = []
        for order in pending_orders:
            if str(order["symbol"]) in {str(position["symbol"]) for position in active_positions + new_positions}:
                continue
            if _capacity(str(order["side"]), active_positions + new_positions, config) <= 0:
                continue
            position = _open_position(order, histories[str(order["symbol"])], run_date)
            if position is not None:
                new_positions.append(position)
        pending_orders = []
        active_positions.extend(new_positions)

        remaining_positions: list[dict[str, object]] = []
        for position in active_positions:
            history = histories[str(position["symbol"])]
            if run_date not in history.index:
                remaining_positions.append(position)
                continue
            closed, updated = _process_position_day(position, history.loc[run_date], run_date, config)
            if closed is not None:
                trades.append(closed)
            elif updated is not None:
                remaining_positions.append(updated)
        active_positions = remaining_positions

        daily_rows = _build_daily_rows(histories, benchmark_history, run_date)
        pending_orders = _select_orders(daily_rows, active_positions, run_date, config)

    if active_positions and all_dates:
        trades.extend(_force_close_open_positions(active_positions, histories, all_dates[-1], config))

    trades_df = pd.DataFrame(trades)
    if trades_df.empty:
        return trades_df, pd.DataFrame(), {}, failures

    trades_df = trades_df.sort_values(["entry_date", "side", "score"], ascending=[True, True, False]).reset_index(drop=True)
    equity, metrics = _metrics(trades_df, config)
    return trades_df, equity, metrics, failures
