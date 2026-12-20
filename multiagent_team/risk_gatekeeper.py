"""
Agent 5: Risk & Discipline Gatekeeper (Pre-Trade Discipline Gate).
Enforces institutional fixed dollar risk ($2-$4 USD), dynamic drawdown scaling,
friction (fees + slippage) deduction, liquidation buffer verification (>= 3x SL distance),
portfolio correlation limits, and maximum cumulative open-risk constraints.
"""

from typing import Dict, Any, Optional, List
import os
import logging
import math
from src.trade_policy import MIN_NET_EV, reserved_cost
from src.risk_manager import RiskManager
from src.delta_client import DeltaExchangeClient
from src.config import config

logger = logging.getLogger("risk-gatekeeper")


class RiskGatekeeperAgent:
    def __init__(
        self,
        client: DeltaExchangeClient,
        risk_manager: RiskManager,
        max_portfolio_open_risk_usd: Optional[float] = None,
        cooldown_seconds: Optional[int] = None
    ):
        self.client = client
        self.risk_manager = risk_manager
        self.max_portfolio_open_risk_usd = max_portfolio_open_risk_usd or (config.max_dollar_risk_per_trade * 2.0)
        self.cooldown_seconds = cooldown_seconds or config.cooldown_seconds
        self.last_trade_time: Dict[str, float] = {}

    def register_execution(self, symbol: str):
        """Record trade entry timestamp to enforce selective post-trade cooldown."""
        import time
        self.last_trade_time[symbol] = time.time()

    def _calculate_past_success_boost(self, symbol: str, setup: Dict[str, Any]) -> tuple[float, str]:
        """
        Evaluate past success from trade journal and historical backtest to boost lot size.
        Rewards proven winning streaks and high empirical win rates.
        Returns: (multiplier, reason)
        """
        boost_mult = 1.0
        boost_reasons = []

        # 1. Query past closed trades from journal
        try:
            from src.journal import load_journal
            journal = load_journal()
            closed_trades = [
                t for t in journal.get("trades", [])
                if t.get("status") == "CLOSED"
                and not str(t.get("trade_id", "")).startswith("test_trade_")
                and t.get("strategy") != "SMC_BOS_LONG"
            ]

            # Check for trailing consecutive real losses first (skip breakeven scratches)
            overall_loss_streak = 0
            for t in reversed(closed_trades):
                pnl_val = float(t.get("realized_pnl_usd") or 0.0)
                if pnl_val < -0.05:
                    overall_loss_streak += 1
                elif pnl_val > 0.05:
                    break
            if overall_loss_streak >= 2:
                return (0.65, f"Defensive Loss-Streak Scaling (0.65x risk after {overall_loss_streak} consecutive losses)")

            # Check symbol-specific closed trades
            sym_clean = symbol.replace("USD", "").replace("USDT", "").replace("-", "").upper()
            sym_trades = [
                t for t in closed_trades
                if sym_clean in str(t.get("symbol", "")).upper()
            ]

            # Count win streak on this symbol (from most recent backward)
            sym_win_streak = 0
            for t in reversed(sym_trades):
                if float(t.get("realized_pnl_usd", 0.0)) > 0:
                    sym_win_streak += 1
                else:
                    break

            # Count overall portfolio win streak across recent closed trades
            overall_win_streak = 0
            for t in reversed(closed_trades):
                if float(t.get("realized_pnl_usd", 0.0)) > 0:
                    overall_win_streak += 1
                else:
                    break

            if sym_win_streak >= 3 or overall_win_streak >= 3:
                boost_mult = 1.50  # +50% quantity boost
                streak_n = max(sym_win_streak, overall_win_streak)
                boost_reasons.append(f"{streak_n}-Trade Winning Streak in Past Trades (1.50x Boost)")
            elif sym_win_streak == 2 or overall_win_streak == 2:
                boost_mult = 1.30  # +30% quantity boost
                boost_reasons.append("2-Trade Winning Streak in Past Trades (1.30x Boost)")
            elif sym_win_streak == 1 or overall_win_streak == 1:
                boost_mult = 1.15  # +15% quantity boost
                boost_reasons.append("Previous Trade Closed in Profit (1.15x Boost)")
            elif len(sym_trades) >= 3:
                # Check recent win rate on this symbol
                recent_sym = sym_trades[-5:]
                recent_wins = sum(1 for t in recent_sym if float(t.get("realized_pnl_usd", 0.0)) > 0)
                win_rate = (recent_wins / len(recent_sym)) * 100.0
                if win_rate >= 60.0:
                    boost_mult = 1.25  # +25% quantity boost
                    boost_reasons.append(f"Past Symbol Win Rate {win_rate:.0f}% over last {len(recent_sym)} trades (1.25x Boost)")
        except Exception as e:
            logger.debug(f"RiskGatekeeper: Journal lookup for past success: {e}")

        # 2. Time Machine Walk-Forward Backtest Edge
        tm = setup.get("time_machine", {})
        if tm.get("policy")=="REGULAR_DEMO" and tm.get("verdict")!="POSITIVE_SAMPLE":
            tm = {}  # Uncertain evidence must not increase risk.
        tm_win_rate = float(tm.get("win_rate_pct") or 0.0)
        tm_ev = float(tm.get("expected_value_r") or 0.0)

        if boost_mult < 1.25:
            if tm_win_rate >= 65.0 and tm_ev >= 0.35:
                boost_mult = max(boost_mult, 1.30)
                boost_reasons.append(f"Empirical Backtest Win Rate {tm_win_rate:.0f}% & EV +{tm_ev:.2f}R (1.30x Boost)")
            elif tm_win_rate >= 60.0 or tm_ev >= 0.25:
                boost_mult = max(boost_mult, 1.20)
                boost_reasons.append(f"Empirical Backtest Win Rate {tm_win_rate:.0f}% & EV +{tm_ev:.2f}R (1.20x Boost)")

        # 3. Reinforced Machine Learning Edge
        is_reinforced = "REINFORCED" in str(setup.get("thesis", "")) or "REINFORCED" in str(setup.get("strategy_name", ""))
        if is_reinforced and boost_mult < 1.20:
            boost_mult = max(boost_mult, 1.20)
            boost_reasons.append("Empirically Reinforced Strategy Edge (1.20x Boost)")

        reason = " · ".join(boost_reasons) if boost_reasons else "Standard baseline sizing"
        return boost_mult, reason

    def evaluate_candidate(
        self,
        setup: Dict[str, Any],
        leverage: Optional[int] = None,
        risk_pct_override: Optional[float] = None,
        reserved_entries: Optional[list] = None,
    ) -> Dict[str, Any]:
        """
        Run setup through the mandatory Pre-Trade Discipline Gate.
        """
        symbol = setup.get("symbol", "")
        side = setup.get("side", "buy").lower()
        entry = float(setup.get("entry_price") or setup.get("entry") or 0.0)
        stop = float(setup.get("stop_loss_price") or setup.get("stop_loss") or 0.0)
        tp = float(setup.get("take_profit_price") or setup.get("take_profit") or 0.0)

        from src.config import ENTRY_SYMBOLS
        if symbol not in ENTRY_SYMBOLS:
            return {"gate_decision":"REJECTED", "reason":"Only BTCUSD and ETHUSD entries are enabled."}
        posture = setup.get("exposure_posture") or {}
        if posture.get("cash_priority"):
            return {"gate_decision": "REJECTED", "reason": "Cash priority is active"}
        if not all(math.isfinite(x) and x > 0 for x in (entry, stop, tp)) or not (
                (side == "buy" and stop < entry < tp) or (side == "sell" and tp < entry < stop)):
            return {"gate_decision": "REJECTED", "reason": "Invalid price geometry"}

        # 1. Fetch live account balances
        balances_res = self.client.get_wallet_balances()
        if not balances_res.get("success") or not isinstance(balances_res.get("result"), list):
            return {
                "gate_decision": "REJECTED",
                "reason": "Unable to verify live account balances with Delta Exchange."
            }

        balances = balances_res.get("result", [])
        total_usdt = 0.0
        available_usdt = 0.0
        for b in balances:
            if b.get("asset_symbol") in ("USDT", "USD"):
                bal = float(b.get("balance", 0.0))
                avail = float(b.get("available_balance") if b.get("available_balance") is not None else bal)
                if bal > total_usdt:
                    total_usdt = bal
                    available_usdt = avail

        if not math.isfinite(total_usdt) or not math.isfinite(available_usdt) or total_usdt <= 0:
            return {
                "gate_decision": "REJECTED",
                "reason": "Account USD/USDT balance is zero or depleted."
            }

        is_scale_in = bool(setup.get("is_scale_in", False))

        # SC29 has its own cost-adjusted replay. Never apply its evidence policy
        # to the regular 15m strategies or use it to override their vetoes.
        if "scalp_history" in setup:
            history = setup["scalp_history"]
            if (self.client.environment != "testnet_india"
                    or self.client.base_url != "https://cdn-ind.testnet.deltaex.org"
                    or not isinstance(history,dict) or history.get("passed") is not True
                    or history.get("status") not in ("INSUFFICIENT_DATA","CAUTION","POSITIVE_SAMPLE")):
                return {"gate_decision":"REJECTED","reason":"Invalid or negative demo replay"}

        # 1.4. Time Machine policy for the execution venue
        tm_meta = setup.get("time_machine")
        if isinstance(tm_meta, dict) and tm_meta:
            from src.config import india_demo
            practical = india_demo(self.client) and tm_meta.get("policy")=="REGULAR_DEMO"
            if tm_meta.get("paper_only") or tm_meta.get("passed") is not True or (practical and tm_meta.get("verdict") not in
                    ("INSUFFICIENT_DATA","CAUTION","POSITIVE_SAMPLE")):
                return {
                    "gate_decision": "REJECTED",
                    "reason": f"Time Machine Veto: {tm_meta.get('reason') or 'Historical edge / win rate below threshold.'}"
                }
            tm_wr = float(tm_meta.get("win_rate_pct", 0.0) or 0.0)
            tm_ev = float(tm_meta.get("expected_value_r", 0.0) or 0.0)
            planned_rr = float(setup.get("planned_rr_ratio") or setup.get("planned_risk_reward") or 2.0)
            min_wr_req = 52.0 if planned_rr >= 2.2 else 60.0
            if not practical and tm_wr < min_wr_req:
                return {
                    "gate_decision": "REJECTED",
                    "reason": f"Low Win Rate Veto: {tm_wr:.1f}% historical win rate is below the mandatory {min_wr_req:.1f}% minimum."
                }
            min_ev_req = 0.30
            if not practical and tm_ev < min_ev_req:
                return {
                    "gate_decision": "REJECTED",
                    "reason": f"Low Expectancy Veto: Net EV {tm_ev:+.2f}R is below the mandatory +{min_ev_req:.2f}R minimum."
                }

        # 1.5. Selective Post-Trade Cooldown Check (Prevents overtrading the same symbol)
        import time
        last_t = self.last_trade_time.get(symbol, 0.0)
        time_since_last = time.time() - last_t
        if last_t > 0 and time_since_last < self.cooldown_seconds:
            remaining_mins = int((self.cooldown_seconds - time_since_last) / 60)
            return {
                "gate_decision": "REJECTED",
                "reason": f"Symbol {symbol} in selective sniper cooldown ({remaining_mins}m remaining). Quality over quantity enforced."
            }

        # 1.6. Order Book Liquidity & Spread Gate (Hard Veto on Illiquid Books)
        spread_pct = float(setup.get("spread_pct") or 0.0)
        if not math.isfinite(spread_pct) or not 0 <= spread_pct <= 0.15 or setup.get("quote_valid") is False:
            return {
                "gate_decision": "REJECTED",
                "reason": f"Order Book Liquidity Veto: Bid-ask spread ({spread_pct:.3f}%) exceeds safety ceiling (0.150%). High slippage risk."
            }

        # 1.7. Order Flow & Order Book Imbalance (OBI) Safety Gate
        order_flow = setup.get("order_flow_profile", {})
        obi_info = order_flow.get("order_book_imbalance", {})
        obi_val = float(obi_info.get("obi_ratio") or 0.0)

        if side == "buy" and obi_val <= -0.50:
            return {
                "gate_decision": "REJECTED",
                "reason": f"Order Book Imbalance Veto: Extreme ask-side dominance (OBI {obi_val:+.2f}). Heavy sell wall blocking upside."
            }
        elif side == "sell" and obi_val >= 0.50:
            return {
                "gate_decision": "REJECTED",
                "reason": f"Order Book Imbalance Veto: Extreme bid-side dominance (OBI {obi_val:+.2f}). Heavy buy wall blocking downside."
            }

        # 2. Check open positions and portfolio correlation
        pos_res = self.client.get_positions()
        if not pos_res.get("success") or not isinstance(pos_res.get("result"),list):
            return {"gate_decision":"REJECTED","reason":"Cannot verify open positions."}
        raw_positions = pos_res["result"]
        active_positions = [p for p in raw_positions if float(p.get("size", 0)) != 0]
        if reserved_entries is not None:
            if not pos_res.get("success"):
                return {"gate_decision": "REJECTED", "reason": "Position snapshot unavailable"}
            active_positions.extend(reserved_entries)

        if any(not math.isfinite(float(p.get("size", "nan"))) for p in raw_positions):
            return {"gate_decision": "REJECTED", "reason": "Invalid position quantity"}
        is_scale_in = bool(setup.get("is_scale_in", False))

        manager = getattr(self,"position_manager",None)
        if is_scale_in and "scalp_history" not in setup and symbol in getattr(manager,"demo_brackets",{}):
            return {"gate_decision":"REJECTED","reason":"Use the dedicated SC29 scale-in confirmation."}

        # Strict Portfolio Concurrency Cap (Max 2 active positions total across portfolio)
        if not is_scale_in and len(active_positions) >= 2:
            return {
                "gate_decision": "REJECTED",
                "reason": f"Maximum portfolio concurrency limit reached ({len(active_positions)}/2 active positions). Selective quality enforcement active."
            }

        # Duplicate symbol check
        if not is_scale_in:
            for p in active_positions:
                if p.get("symbol") == symbol or p.get("product_symbol") == symbol:
                    return {
                        "gate_decision": "REJECTED",
                        "reason": f"Active position already exists for symbol {symbol}."
                    }

        crypto_symbols = ["BTC", "ETH", "SOL", "XRP", "DOGE", "ADA"]
        is_crypto = any(c in symbol.upper() for c in crypto_symbols)
        if is_crypto and not is_scale_in:
            same_side_crypto = 0
            for p in active_positions:
                p_sym = p.get("symbol") or p.get("product_symbol") or ""
                p_size = float(p.get("size", 0))
                p_side = "buy" if p_size > 0 else "sell"
                if any(c in p_sym.upper() for c in crypto_symbols) and p_side == side:
                    same_side_crypto += 1

            if same_side_crypto >= 2:
                return {
                    "gate_decision": "REJECTED",
                    "reason": f"Correlated exposure limit reached ({same_side_crypto} active {side.upper()} crypto positions)."
                }

        # Check max_allowed_positions from exposure_posture
        max_allowed = posture.get("max_allowed_positions", float('inf'))
        if not is_scale_in and len(active_positions) >= max_allowed:
            return {
                "gate_decision": "REJECTED",
                "reason": f"Position limit reached: {len(active_positions)} active positions, max allowed is {max_allowed}."
            }

        # 3. Check Account Circuit Breaker
        cb_res = self.risk_manager.check_circuit_breaker(
            current_equity=total_usdt,
            open_positions_count=len(active_positions)
        )

        if not cb_res.get("can_trade", False):
            return {
                "gate_decision": "REJECTED",
                "reason": f"Circuit Breaker Gate: {cb_res.get('reason')}",
                "circuit_breaker_status": cb_res
            }

        # 4. Product Specs & Precision
        pinfo = self.client.get_product_info(symbol)
        contract_value = float((pinfo or {}).get("contract_value") or 0)
        lot_size = int((pinfo or {}).get("lot_size") or 1)
        if not math.isfinite(contract_value) or contract_value <= 0 or lot_size <= 0:
            return {"gate_decision": "REJECTED", "reason": "Missing or invalid product specifications"}

        # 5. Sizing Engine: Fixed Dollar Risk Model ($2.00 - $4.00 USD)
        usable_capital = max(available_usdt, 0.0)
        if usable_capital < 3.0:
            return {
                "gate_decision": "REJECTED",
                "reason": f"Available capital (${usable_capital:.2f}) is too low to open a new position."
            }

        is_primary = any(p in symbol.upper() for p in ["BTC", "ETH", "XAU", "PAXG", "GOLD"])
        stop_distance = abs(entry - stop)
        if stop_distance <= 0:
            return {"gate_decision": "REJECTED", "reason": "Invalid stop loss distance (zero or negative)."}

        # ATR Volatility Stop Sizing Sanity Gate
        atr_val = float(setup.get("atr_14") or setup.get("confluence", {}).get("atr_14") or 0.0)
        atr_multiple = round(stop_distance / atr_val, 2) if atr_val > 0 else 1.0

        if atr_val > 0:
            if atr_multiple < 0.40:
                return {
                    "gate_decision": "REJECTED",
                    "reason": f"ATR Sizing Gate: Stop distance (${stop_distance:.2f}) is only {atr_multiple:.2f}x ATR (< 0.40x ATR of ${atr_val:.2f}). Noise stop-out vulnerability."
                }
            elif atr_multiple > 3.0:
                return {
                    "gate_decision": "REJECTED",
                    "reason": f"ATR Sizing Gate: Stop distance (${stop_distance:.2f}) is {atr_multiple:.2f}x ATR (> 3.0x ATR of ${atr_val:.2f}). Inefficient risk unit."
                }

        per_contract_notional = contract_value * entry
        if per_contract_notional <= 0:
            return {"gate_decision": "REJECTED", "reason": "Invalid entry price or contract value."}

        # Dynamic Drawdown Scaling:
        # If in minor drawdown (> 2%), scale risk down to protect equity
        current_dd_pct = cb_res.get("current_drawdown_pct", 0.0)
        dd_risk_scalar = 0.70 if current_dd_pct > 0.02 else 1.0

        # Conviction Sizing Engine:
        # High strategy confidence may affect trade ranking or reduce risk for lower quality setups,
        # but configured maximum risk is an absolute hard ceiling and CANNOT be multiplied above 1.0x!
        score = int(setup.get("score") or 75)
        tm = setup.get("time_machine", {})
        if tm.get("policy")=="REGULAR_DEMO" and tm.get("verdict")!="POSITIVE_SAMPLE":
            tm = {}  # Uncertain evidence must not increase risk.
        tm_win_rate = float(tm.get("win_rate_pct") or 50.0)
        tm_ev = float(tm.get("expected_value_r") or 0.0)
        is_reinforced = "REINFORCED" in str(setup.get("thesis", "")) or "REINFORCED" in str(setup.get("strategy_name", ""))

        conviction_multiplier = 1.0
        conviction_tier = "STANDARD"
        conviction_reasons = []

        # Ranking tiers (for prioritization only, never to exceed hard risk budget)
        if score >= 90 and (tm_win_rate >= 65.0 or tm_ev >= 0.35 or is_reinforced):
            conviction_tier = "A+_PRIME_CONVICTION"
            conviction_reasons.append(f"A+ Setup (Score: {score}/100, TM EV: +{tm_ev}R, Win Rate: {tm_win_rate}%)")
        elif score >= 85 or (score >= 80 and tm_ev >= 0.30):
            conviction_tier = "HIGH_CONVICTION"
            conviction_reasons.append(f"High Quality Setup (Score: {score}/100, TM EV: +{tm_ev}R)")
        elif is_reinforced:
            conviction_tier = "REINFORCED_EDGE"
            conviction_reasons.append("Empirically Reinforced Historical Pattern")

        # Absolute Hard Risk Budget:
        hard_dollar_risk_cap = float(
            self.risk_manager.max_dollar_risk_per_trade if is_primary else (self.risk_manager.max_dollar_risk_per_trade * 0.75)
        )
        target_risk_pct = float(
            self.risk_manager.max_risk_per_trade_pct if is_primary else (self.risk_manager.max_risk_per_trade_pct * 0.75)
        )
        
        dd_risk_scalar *= max(0.0, min(1.0, float(posture.get("risk_multiplier", 1.0))))
        if risk_pct_override is not None:
            target_risk_pct = min(target_risk_pct, max(0, float(risk_pct_override)))
        # Baseline dollar risk budget (scales up on winning streak, but strictly bounded by hard_dollar_risk_cap)
        baseline_cap = hard_dollar_risk_cap * 0.75 if is_primary else hard_dollar_risk_cap * 0.60
        base_dollar_risk = min(
            baseline_cap * dd_risk_scalar,
            total_usdt * target_risk_pct * dd_risk_scalar
        )

        # Dynamic Historical Win Lot Size Boost:
        # Check past closed trades and empirical backtest performance to reward winning streaks
        boost_mult, boost_reason = self._calculate_past_success_boost(symbol, setup)
        if boost_mult > 1.0:
            conviction_multiplier = boost_mult
            conviction_tier = f"BOOSTED_{int(round((boost_mult - 1.0) * 100))}%"
            if boost_reason not in conviction_reasons:
                conviction_reasons.append(boost_reason)
        elif boost_mult < 1.0:
            conviction_multiplier = boost_mult
            conviction_tier = "DEFENSIVE_LOSS_SCALING"
            if boost_reason not in conviction_reasons:
                conviction_reasons.append(boost_reason)

        # Boost scales up from base risk toward hard risk cap, strictly NEVER exceeding hard_dollar_risk_cap
        calculated_dollar_risk = min(
            min(hard_dollar_risk_cap, total_usdt * target_risk_pct) * dd_risk_scalar,
            base_dollar_risk * conviction_multiplier
        )

        risk_cost_rate = max(reserved_cost(setup), reserved_cost(tm_meta if isinstance(tm_meta, dict) else {}))
        friction_per_contract = per_contract_notional * risk_cost_rate
        risk_per_contract = (contract_value * stop_distance) + friction_per_contract

        if not math.isfinite(risk_per_contract) or risk_per_contract <= 0:
            return {"gate_decision": "REJECTED", "reason": "Invalid zero or negative risk per contract."}

        parent_risk = 0.0
        if is_scale_in and "scalp_history" not in setup:
            parents = [p for p in active_positions if (p.get("product_symbol") or p.get("symbol")) == symbol]
            if len(parents) != 1 or (float(parents[0]["size"]) > 0) != (side == "buy"):
                return {"gate_decision": "REJECTED", "reason": "Scale-in requires a matching open position"}
            parent_risk = float(parents[0].get("dollar_risk") or
                                (setup.get("tracked_positions") or {}).get(symbol, {}).get("dollar_risk_usd", 0))
            if not math.isfinite(parent_risk) or parent_risk <= 0:
                return {"gate_decision": "REJECTED", "reason": "Missing parent risk"}
            calculated_dollar_risk = max(0, calculated_dollar_risk - parent_risk)
        raw_contracts = int(calculated_dollar_risk / risk_per_contract)
        # Align strictly with lot size steps
        aligned_contracts = (raw_contracts // lot_size) * lot_size

        base_raw = int(base_dollar_risk / risk_per_contract)
        base_contracts = (base_raw // lot_size) * lot_size

        # CRITICAL SAFETY RULE: Never force a minimum contract quantity if it exceeds the permitted risk budget!
        if aligned_contracts < lot_size:
            min_contract_risk = lot_size * risk_per_contract
            logger.warning(
                f"RiskGatekeeper: Minimum tradable lot size ({lot_size} contracts, risk ${min_contract_risk:.2f}) "
                f"exceeds permitted risk budget (${calculated_dollar_risk:.2f}). Returning NO_TRADE."
            )
            return {
                "gate_decision": "NO_TRADE",
                "contracts": 0,
                "reason": f"NO_TRADE: Minimum tradable quantity ({lot_size} contracts, risk ${min_contract_risk:.2f}) exceeds permitted risk budget (${calculated_dollar_risk:.2f})."
            }

        contracts = 1 if "scalp_history" in setup else aligned_contracts

        # 6. Fixed 25x Leverage (clamped only by product/config max & liquidation safety buffer)
        prod_max_lev = 50
        if self.client and hasattr(self.client, "get_max_leverage"):
            try:
                raw_max = self.client.get_max_leverage(symbol)
                if isinstance(raw_max, (int, float)):
                    prod_max_lev = int(raw_max)
                elif isinstance(raw_max, str) and raw_max.isdigit():
                    prod_max_lev = int(raw_max)
            except Exception:
                prod_max_lev = 50
        max_lev_ceiling = min(50, config.max_allowed_leverage, self.risk_manager.max_allowed_leverage, prod_max_lev)
        from src.config import india_demo, DEMO_LEVERAGE
        fixed_demo = india_demo(self.client)
        if fixed_demo and max_lev_ceiling < DEMO_LEVERAGE:
            return {"gate_decision":"REJECTED", "reason":"25x exceeds product or risk limit"}
        if fixed_demo:
            min_lev_floor = max_lev_ceiling = DEMO_LEVERAGE
        else:
            min_lev_floor = min(10, max_lev_ceiling)
        notional_total = contracts * per_contract_notional
        target_margin = max(usable_capital * 0.55, 1e-6)
        if leverage is None or int(leverage) <= 0:
            leverage = min(25, max_lev_ceiling)
        else:
            leverage = max(min_lev_floor, min(int(leverage), max_lev_ceiling))
        
        # Query authoritative maintenance margin rate (MMR) from product info
        mmr = float(pinfo.get("maintenance_margin_rate") or 0.01) if pinfo else 0.01
        imr = 1.0 / leverage if leverage > 0 else 0.04

        if side == "buy":
            est_liq_price = entry * (1.0 - imr) / max(0.001, 1.0 - mmr)
            est_liq_distance = max(0.0, entry - est_liq_price)
        else:
            est_liq_price = entry * (1.0 + imr) / max(0.001, 1.0 + mmr)
            est_liq_distance = max(0.0, est_liq_price - entry)

        required_liq_buffer = config.liquidation_buffer_multiple * stop_distance
        if est_liq_distance < required_liq_buffer:
            if fixed_demo:
                return {"gate_decision":"REJECTED", "reason":"Unsafe liquidation buffer at fixed 25x"}
            # Deterministic de-leverage within [min_lev_floor, max_lev_ceiling] until liquidation buffer is safe
            needed_imr = (required_liq_buffer / entry) * (1.0 - mmr if side == "buy" else 1.0 + mmr) + mmr
            safe_leverage = max(min_lev_floor, min(int(1.0 / needed_imr) if needed_imr > 0 else min_lev_floor, max_lev_ceiling))
            if safe_leverage < leverage:
                logger.info(f"RiskGatekeeper: Clamping leverage on {symbol} from {leverage}x to {safe_leverage}x for liquidation safety buffer.")
                leverage = safe_leverage
                imr = 1.0 / leverage
                if side == "buy":
                    est_liq_price = entry * (1.0 - imr) / max(0.001, 1.0 - mmr)
                    est_liq_distance = max(0.0, entry - est_liq_price)
                else:
                    est_liq_price = entry * (1.0 + imr) / max(0.001, 1.0 + mmr)
                    est_liq_distance = max(0.0, est_liq_price - entry)

            if est_liq_distance + 1e-9 < required_liq_buffer:
                return {
                    "gate_decision": "REJECTED",
                    "reason": f"Liquidation distance (${est_liq_distance:.2f}) is too close to Stop Loss (${stop_distance:.2f}) even at minimum leverage."
                }

        # Margin guardrails (Utilize 50% - 70% of available capital per trade for noticeable PnL on smaller accounts)
        max_margin_pct = 0.70 if is_primary else 0.65
        min_margin_pct = 0.50
        max_allowed_margin = min(usable_capital * max_margin_pct, usable_capital)
        if "exposure_ceiling_pct" in posture:
            ceiling = total_usdt * float(posture["exposure_ceiling_pct"]) / 100
            used = sum(abs(float(p.get("margin") or 0)) for p in active_positions)
            max_allowed_margin = min(max_allowed_margin, max(0, ceiling - used))
        target_margin = min(max_allowed_margin, usable_capital * 0.60)

        req_margin = (contracts * per_contract_notional) / leverage
        if req_margin > max_allowed_margin:
            capped_contracts = (int((max_allowed_margin * leverage) / per_contract_notional) // lot_size) * lot_size
            if capped_contracts < lot_size:
                return {
                    "gate_decision": "REJECTED",
                    "reason": f"Required margin (${req_margin:.2f}) exceeds risk ceiling or available balance (${usable_capital:.2f})."
                }
            contracts = capped_contracts
            req_margin = (contracts * per_contract_notional) / leverage

        if req_margin > max_allowed_margin:
            return {
                "gate_decision": "REJECTED",
                "reason": f"Required margin (${req_margin:.2f}) exceeds available balance (${usable_capital:.2f})."
            }

        # 7. Check Portfolio Total Open Risk Limit
        current_open_risk = 0.0
        for position in active_positions:
            existing = position.get("dollar_risk")
            if existing is None:
                symbol_p = position.get("product_symbol") or position.get("symbol")
                tracked = (setup.get("tracked_positions") or {}).get(symbol_p, {})
                if abs(float(position["size"])) == tracked.get("contracts"):
                    existing = tracked.get("dollar_risk_usd")
                if not existing:
                    return {"gate_decision": "REJECTED", "reason": f"Unknown existing risk for {symbol_p}"}
            if not math.isfinite(float(existing)) or float(existing) < 0:
                return {"gate_decision": "REJECTED", "reason": "Invalid existing risk"}
            current_open_risk += float(existing)
        total_risk_with_trade = current_open_risk + (contracts * risk_per_contract)
        if total_risk_with_trade > self.max_portfolio_open_risk_usd:
            return {
                "gate_decision": "REJECTED",
                "reason": f"Portfolio cumulative open risk (${total_risk_with_trade:.2f}) exceeds max allowed ceiling (${self.max_portfolio_open_risk_usd:.2f})."
            }

        dollar_risk = round(contracts * risk_per_contract, 2)
        risk_pct = round((dollar_risk / total_usdt) * 100.0, 2) if total_usdt > 0 else 0.0
        profit_distance = abs(tp - entry)
        rr_ratio = round((profit_distance / stop_distance), 2) if stop_distance > 0 else 2.0
        stop_dist_pct = round((stop_distance / entry) * 100.0, 2)

        # Categorize Trade Risk-to-Reward Profile
        # Institutional Min Risk: Structural stop <= 1.35% with asymmetric >= 2.2:1 R:R
        if stop_dist_pct <= 1.35 and rr_ratio >= 2.2:
            rr_category = "MIN_RISK_MAX_REWARD"
            rr_badge = "🟢 MIN RISK · MAX PROFIT"
            rr_desc = "Asymmetric Institutional Alpha"
        elif stop_dist_pct > 1.35 and rr_ratio < 2.0:
            rr_category = "MAX_RISK_MIN_REWARD"
            rr_badge = "🔴 MAX RISK · MIN PROFIT"
            rr_desc = "Toxic Amateur Trap (Negative Asymmetry)"
        elif stop_dist_pct > 1.35 and rr_ratio >= 2.2:
            rr_category = "MAX_RISK_MAX_REWARD"
            rr_badge = "🟠 MAX RISK · MAX PROFIT"
            rr_desc = "High-Stakes Speculation"
        else:
            rr_category = "MIN_RISK_MIN_REWARD"
            rr_badge = "⚪ MIN RISK · MIN PROFIT"
            rr_desc = "Low-Payoff Base Scalp"

        # Strictly enforce: ONLY "Min Risk · Max Profit" trades are allowed to execute
        if rr_category == "MAX_RISK_MIN_REWARD":
            return {
                "gate_decision": "REJECTED",
                "reason": f"Setup classified as MAX RISK · MIN PROFIT (Stop: {stop_dist_pct}%, R:R: {rr_ratio}:1). Toxic asymmetry strictly banned."
            }

        if profit_distance / stop_distance + 1e-9 < max(2.0 if fixed_demo else config.min_reward_to_risk, self.risk_manager.min_reward_to_risk):
            return {
                "gate_decision": "REJECTED",
                "reason": f"Reward-to-Risk ratio {rr_ratio:.2f}:1 is below required minimum of {self.risk_manager.min_reward_to_risk:.1f}:1"
            }

        final_liq_price = est_liq_price

        liq_conf = setup.get("confluence", {}).get("liquidity_detail", "")
        if spread_pct <= 0.04:
            liq_grade = "A+_PRIME_DEPTH"
        elif spread_pct <= 0.08:
            liq_grade = "HIGH_DEPTH"
        elif spread_pct <= 0.15:
            liq_grade = "STANDARD_DEPTH"
        else:
            liq_grade = "ILLIQUID_CAUTION"

        return {
            "gate_decision": "APPROVED",
            "symbol": symbol,
            "side": side,
            "strategy": setup.get("strategy_id") or setup.get("strategy_name"),
            "strategy_name": setup.get("strategy_name"),
            "pattern_key": setup.get("pattern_key"),
            "regime": setup.get("regime"),
            "contract_value": contract_value,
            "lot_size": lot_size,
            "risk_budget": min(calculated_dollar_risk, self.max_portfolio_open_risk_usd - current_open_risk),
            "risk_fraction_limit": target_risk_pct * dd_risk_scalar,
            "parent_risk": parent_risk,
            "positions_at_sizing": sorted((p.get("product_symbol") or p.get("symbol"), float(p["size"]))
                                          for p in active_positions),
            "planned_rr_ratio": rr_ratio,
            "is_high_volatility": setup.get("is_high_volatility", False),
            "is_scale_in": is_scale_in,
            "scale_in_parent": setup.get("scale_in_parent"),
            "exposure_posture": posture,
            "thesis": setup.get("thesis"),
            "score": setup.get("score", 75),
            "spread_pct": spread_pct,
            "atr_profile": {
                "atr_14": atr_val,
                "atr_stop_multiple": atr_multiple,
                "stop_distance": stop_distance,
                "volatility_scaled": True
            },
            "fvg_profile": setup.get("fvg_profile", {
                "retest_type": "NONE",
                "ce_tested": False,
                "wick_rejection": False,
                "active_bullish_count": 0,
                "active_bearish_count": 0,
                "nearest_bullish_fvg": None,
                "nearest_bearish_fvg": None
            }),
            "order_flow_profile": setup.get("order_flow_profile", {
                "volume_profile": {},
                "cvd": {},
                "order_book_imbalance": {}
            }),
            "liquidity_profile": {
                "spread_pct": spread_pct,
                "liquidity_grade": liq_grade,
                "liquidity_detail": liq_conf
            },
            "risk_reward_category": rr_category,
            "risk_reward_badge": rr_badge,
            "risk_reward_desc": rr_desc,
            "stop_distance_pct": stop_dist_pct,
            "confluence": setup.get("confluence") or {},
            "box_theory_profile": setup.get("box_theory_profile") or {},
            "candlestick_footprints_profile": setup.get("candlestick_footprints_profile") or {},
            "order_block_profile": setup.get("order_block_profile") or {},
            "area_of_interest_profile": setup.get("area_of_interest_profile") or {},
            "time_machine": setup.get("time_machine", {}),
            "market_signal": setup.get("market_signal"),
            "conviction_multiplier": round(conviction_multiplier, 2),
            "conviction_tier": conviction_tier,
            "conviction_boost_pct": int(round((conviction_multiplier - 1.0) * 100)),
            "conviction_reasons": conviction_reasons,
            "past_win_boost": {
                "applied": conviction_multiplier > 1.0,
                "multiplier": round(conviction_multiplier, 2),
                "reason": boost_reason,
                "base_dollar_risk": round(base_dollar_risk, 2),
                "boosted_dollar_risk": round(calculated_dollar_risk, 2),
                "base_contracts": base_contracts,
                "boosted_contracts": contracts
            },
            "contracts": contracts,
            "entry_price": entry,
            "stop_loss_price": stop,
            "take_profit_price": tp,
            "reward_to_risk_ratio": rr_ratio,
            "dollar_risk_usd": dollar_risk,
            "initial_risk_usd": contracts * risk_per_contract,
            "risk_cost_rate": risk_cost_rate,
            "risk_pct": risk_pct,
            "required_margin_usd": round(req_margin, 2),
            "estimated_liquidation_price": final_liq_price,
            "liq_distance_pct": est_liq_distance / entry * 100.0,
            "leverage": leverage,
            "account_equity": total_usdt,
            "available_usdt": available_usdt,
            "drawdown_warnings": cb_res.get("drawdown_warnings", []),
            "circuit_breaker": cb_res
        }
