"""Run fixed paper windows against archived decisions and Delta candle files."""
import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from multiagent_team.time_machine_agent import TimeMachineAgent


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def compare(decisions):
    folder = decisions.parent
    machine = TimeMachineAgent()
    grouped = defaultdict(list)
    for row in read(decisions):
        grouped[row["symbol"]].append(row)
    for symbol, setups in sorted(grouped.items()):
        candles = [read(folder / f"hist_{symbol}_{step}.json") for step in (15, 60)]
        product = read(folder / f"product_{symbol}.json")
        rates = read(folder / f"funding_{symbol}.json")
        minute_file = folder / f"minute_{symbol}.json"
        minutes = None
        if minute_file.exists():
            bars = sorted(read(minute_file), key=lambda bar: bar["time"])
            minutes = {field[0]: [b[field] for b in bars]
                       for field in ("time", "open", "high", "low", "close", "volume")}
        for row in setups:
            result = machine.paper_windows(row, *candles, product=product, funding_rates=rates,
                                           candles_1m=minutes)
            primary = result["windows"][1]
            for days, report in result["reports"].items():
                yield dict(ts=row["ts"], days=days, primary=days == primary,
                           all_windows_pass=result["would_pass"], **report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("decisions", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    reports = list(compare(args.decisions))
    with args.output.open("x", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(dict.fromkeys(k for r in reports for k in r)))
        writer.writeheader()
        writer.writerows(reports)
    groups = defaultdict(list)
    for r in reports:
        groups[r["symbol"], r["side"], r["days"]].append(r)
    for key, rows in sorted(groups.items()):
        ev = [r["expected_value_r"] for r in rows if r.get("total_matches")
              and r["verdict"] != "INSUFFICIENT_DATA"]
        print(*key, "candidates", len(rows), "passed", sum(r["would_pass"] for r in rows),
              "insufficient", sum(r["verdict"].startswith("INSUFFICIENT") for r in rows),
              "descriptive median R", statistics.median(ev) if ev else None)


if __name__ == "__main__":
    main()
