"""
Monitoring & Observability System for Multi-Agent Trading Architecture.
Tracks agent execution latency, API error rates, trade rejection reasons,
exchange connectivity health, and Telegram alert delivery.
"""

import time
import json
import os
import logging
import threading
from datetime import datetime, timezone, timedelta
from copy import deepcopy
from typing import Dict, Any, List, Optional
from collections import defaultdict

logger = logging.getLogger("monitoring")


class SystemMonitor:
    """Central observability metrics collector and health reporter."""

    def __init__(self, metrics_file: Optional[str] = None):
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        state_dir = os.path.join(base_dir, "state")
        os.makedirs(state_dir, exist_ok=True)
        self.metrics_file = metrics_file or os.path.join(state_dir, "system_metrics.json")
        self.start_time = time.time()
        
        # Operational counters
        self.agent_latencies = defaultdict(list)
        self.api_call_counts = defaultdict(int)
        self.api_error_counts = defaultdict(int)
        self.api_latencies = defaultdict(list)
        self.rejection_reasons = defaultdict(int)
        self.cycles_completed = 0
        self.telegram_deliveries = {"success": 0, "failure": 0}
        self.recent_events: List[Dict[str, Any]] = []

        self._lock = threading.RLock()
        self._daily = {}
        self._paper = {}
        try:
            with open(self.metrics_file, encoding="utf-8") as f:
                saved = json.load(f)
                self._daily = saved.get("daily", {})
                self._paper = saved.get("paper_review", {})
        except (OSError, ValueError, AttributeError):
            pass
        self._roll_day()

    def _roll_day(self):
        day = datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat()
        if not isinstance(self._daily, dict) or self._daily.get("date_ist") != day:
            if self._daily:
                logger.info("Scanner daily report %s", self._daily)
            self._daily = {"date_ist": day, "completed": 0, "errors": 0,
                           "results": {}, "rejections": {}, "by_symbol": {}}

    def daily_report(self):
        with self._lock:
            self._roll_day()
            return deepcopy(self._daily)

    def record_history_screen(self, result):
        """Count evaluations separately from scans (one scan can test several setups)."""
        with self._lock:
            self._roll_day()
            counts = self._daily.setdefault("history", {"tested": 0, "passed": 0,
                                                        "negative_ev": 0, "insufficient_sample": 0})
            counts["tested"] += 1
            counts["passed"] += int(bool(result.get("passed")))
            counts["negative_ev"] += int((result.get("expected_value_r") or 0) < 0)
            counts["insufficient_sample"] += int(result.get("verdict") == "INSUFFICIENT_SAMPLE")
            for check in result.get("failed_checks", []):
                failures = counts.setdefault("failed_checks", {})
                failures[check] = failures.get(check, 0) + 1

    def review_rejected(self, candidates, machine):
        """Evaluate paper selections using cached data. Failures cannot affect approval."""
        try:
            from multiagent_team.paper_review import observe
            with self._lock:
                self._roll_day()
                state = deepcopy(self._paper)
                summary = observe(state, candidates, machine, int(time.time()))
                self._paper = state
                self._daily["paper_since_start"] = summary
        except Exception as exc:
            logger.warning("Skipped paper comparison (%s)", type(exc).__name__)

    def scan_summary(self):
        report = self.daily_report()
        results = report["results"]
        history = report.get("history", {})
        summary = (f"Recorded today (IST): {report['completed']} automatic scans, "
                   f"{results.get('NO_SETUPS_FOUND', 0)} without a qualifying setup, "
                   f"{results.get('TIME_MACHINE_VETO', 0)} blocked by historical validation.")
        if history:
            summary += (f" Time Machine passed {history['passed']}/{history['tested']} evaluations. "
                        f"{history['negative_ev']} had negative net expectancy.")
            checks = history.get("failed_checks", {})
            if checks:
                summary += (f" Failed checks may overlap. Net EV {checks.get('net_ev', 0)}, "
                            f"out of sample {checks.get('out_of_sample', 0)}, "
                            f"confidence {checks.get('confidence', 0)}.")
        paper = report.get("paper_since_start", {})
        if paper.get("reviewed") or paper.get("pending") or paper.get("unresolved"):
            summary += (f" Paper review of rejected setups (6h, cumulative): {paper['positive']} positive, "
                        f"{paper['negative']} negative, {paper['pending']} pending, "
                        f"{paper['unresolved']} incomplete.")
        if paper.get("completed"):
            summary += (f" Across {paper['completed']} paired checks, EV / cost-aware rank had "
                        f"{paper['ev_losses']} / {paper['rank_losses']} losses, "
                        f"net {paper['ev_total_r']:+.2f}R / {paper['rank_total_r']:+.2f}R.")
        return summary

    def finish_cycle(self, result=None):
        with self._lock:
            self._roll_day()
            if result is None:
                self._daily["errors"] += 1
            else:
                self.increment_cycle()
                self._daily["completed"] += 1
                code = result.get("code") or result.get("status") or "UNKNOWN"
                counts = self._daily["results"]
                counts[code] = counts.get(code, 0) + 1
            self.save_metrics()

    def record_agent_duration(self, agent_name: str, duration_ms: float, status: str = "SUCCESS"):
        """Record the execution duration of an agent."""
        self.agent_latencies[agent_name].append(duration_ms)
        # Keep recent 100 entries
        if len(self.agent_latencies[agent_name]) > 100:
            self.agent_latencies[agent_name].pop(0)

        self._add_event("AGENT_EXECUTION", {
            "agent": agent_name,
            "duration_ms": round(duration_ms, 2),
            "status": status
        })

    def record_api_call(self, endpoint: str, latency_ms: float, success: bool = True, error: Optional[str] = None):
        """Track Delta Exchange API performance."""
        self.api_call_counts[endpoint] += 1
        if not success:
            self.api_error_counts[endpoint] += 1
        self.api_latencies[endpoint].append(latency_ms)
        if len(self.api_latencies[endpoint]) > 100:
            self.api_latencies[endpoint].pop(0)

        if not success:
            self._add_event("API_ERROR", {
                "endpoint": endpoint,
                "latency_ms": round(latency_ms, 2),
                "error": error
            })

    def record_trade_rejection(self, code: str, symbol: str, reason: str, *, quote_issue: Optional[str] = None):
        """Categorize and count candidate rejections."""
        with self._lock:
            self._roll_day()
            self.rejection_reasons[code] += 1
            for counts in (self._daily["rejections"], self._daily["by_symbol"].setdefault(symbol, {})):
                counts[code] = counts.get(code, 0) + 1
            if code == "QUOTE_VETO" and quote_issue:
                issues = self._daily.setdefault("quote_issues", {})
                issues[quote_issue] = issues.get(quote_issue, 0) + 1
        self._add_event("TRADE_REJECTION", {
            "code": code,
            "symbol": symbol,
            "reason": reason
        })

    def record_telegram_delivery(self, success: bool, message_type: str = "alert"):
        """Track Telegram notification delivery reliability."""
        if success:
            self.telegram_deliveries["success"] += 1
        else:
            self.telegram_deliveries["failure"] += 1
            self._add_event("TELEGRAM_FAILURE", {"type": message_type})

    def increment_cycle(self):
        """Track completed trading scans."""
        self.cycles_completed += 1

    def _add_event(self, event_type: str, details: Dict[str, Any]):
        event = {
            "timestamp": time.time(),
            "type": event_type,
            "details": details
        }
        self.recent_events.append(event)
        if len(self.recent_events) > 200:
            self.recent_events.pop(0)

    def get_health_report(self) -> Dict[str, Any]:
        """Generate high-level operational health report."""
        uptime_seconds = time.time() - self.start_time
        
        # Calculate average agent durations
        avg_agent_durations = {}
        for agent, times in self.agent_latencies.items():
            if times:
                avg_agent_durations[agent] = round(sum(times) / len(times), 2)

        # Calculate API error rate
        total_api = sum(self.api_call_counts.values())
        total_err = sum(self.api_error_counts.values())
        api_error_rate_pct = round((total_err / total_api * 100), 2) if total_api > 0 else 0.0

        telegram_total = self.telegram_deliveries["success"] + self.telegram_deliveries["failure"]
        tg_success_rate = round((self.telegram_deliveries["success"] / telegram_total * 100), 1) if telegram_total > 0 else 100.0

        report = {
            "status": "HEALTHY" if api_error_rate_pct < 5.0 and tg_success_rate > 90.0 else "DEGRADED",
            "uptime_seconds": round(uptime_seconds, 1),
            "cycles_completed": self.cycles_completed,
            "api_metrics": {
                "total_calls": total_api,
                "total_errors": total_err,
                "error_rate_pct": api_error_rate_pct,
                "calls_by_endpoint": dict(self.api_call_counts)
            },
            "telegram_metrics": {
                "success": self.telegram_deliveries["success"],
                "failure": self.telegram_deliveries["failure"],
                "success_rate_pct": tg_success_rate
            },
            "agent_performance_ms": avg_agent_durations,
            "daily": self.daily_report(),
            "top_rejection_reasons": dict(sorted(self.rejection_reasons.items(), key=lambda x: x[1], reverse=True)[:5]),
            "recent_events_count": len(self.recent_events)
        }
        return report

    def save_metrics(self):
        """Dump current metrics to disk for persistent observability."""
        try:
            with self._lock:
                report = self.get_health_report()
                report["paper_review"] = self._paper
                temp = str(self.metrics_file) + ".tmp"
                with open(temp, "w", encoding="utf-8") as f:
                    json.dump(report, f, indent=2)
                os.replace(temp, self.metrics_file)
        except Exception as e:
            logger.error(f"Failed to save system metrics: {e}")

