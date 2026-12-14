"""Compare frozen Time Machine decisions with subsequent minute bars, offline only."""
import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from multiagent_team.paper_review import outcomes, paper_score
from src.trade_policy import execution_costs


def index(path):
    records = {}
    with path.open(encoding="utf8", newline="") as f:
        for row in csv.DictReader(f):
            key = (int(row["signal_timestamp"]), row["symbol"], row["strategy_id"], row["side"])
            if key in records:
                raise ValueError(f"Duplicate decision {key}")
            records[key] = row
    return records


def compare(before, after, archive):
    original, revised = index(before), index(after)
    if not original or original.keys() != revised.keys():
        raise ValueError("Expected matching nonempty sets of decisions")
    data = {}
    for key, row in sorted(original.items()):
        ts, symbol, strategy, side = key
        update = revised[key]
        for field in ("entry_price", "stop_loss_price", "take_profit_price", "spread_pct", "is_high_volatility"):
            if row[field] != update[field]:
                raise ValueError(f"Changed {field} at {key}")
        if symbol not in data:
            def read(suffix):
                return json.loads((archive / f"{symbol}_{suffix}.json").read_text(encoding="utf8"))
            data[symbol] = (read("1_review"), {int(t): float(v) for t, v in read("rates_review").items()},
                            read("product"))
        minutes, rates, product = data[symbol]
        costs = execution_costs(symbol, float(row["spread_pct"]), product)
        score = paper_score(row, float(row["win_rate_pct"]), costs)
        fixed, net = outcomes(row, minutes, rates, costs)
        yield dict(signal_ist=datetime.fromtimestamp(ts, timezone(timedelta(hours=5, minutes=30))).isoformat(),
                   symbol=symbol, strategy=strategy, side=side, fixed=fixed, paper_score=score,
                   managed_net_r=round(net, 6) if net is not None else None,
                   before=row["verdict"], after=update["verdict"], trigger=update.get("trend_trigger"),
                   original_ev=row["expected_value_r"], revised_ev=update["expected_value_r"],
                   original_n=row["sample_size"], revised_n=update["sample_size"],
                   original_reason=row["reason"], revised_reason=update["reason"])


def paired(rows):
    """Select one reject per ranking per candle before looking at its outcome."""
    groups = defaultdict(list)
    for row in rows:
        if row["before"] in ("REJECTED", "INSUFFICIENT_SAMPLE") and int(row["original_n"]) > 0:
            groups[row["signal_ist"]].append(row)
    for group in groups.values():
        if len({r["symbol"] for r in group}) < 2:
            continue
        ev, rank = (min(group, key=lambda r: (-float(r[k]), r["symbol"]))
                    for k in ("original_ev", "paper_score"))
        if ev["managed_net_r"] is not None and rank["managed_net_r"] is not None:
            yield ev, rank


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("before", "after", "archive", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    rows = list(compare(args.before, args.after, args.archive))
    with args.output.open("x", encoding="utf8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print("Decision changes", Counter((r["before"], r["after"]) for r in rows))
    for label in ("target_first", "stop_first", "neither", "incomplete"):
        group = [r for r in rows if r["fixed"] == label]
        values = [r["managed_net_r"] for r in group if r["managed_net_r"] is not None]
        print(label, len(group), "managed positive", sum(v > 0 for v in values),
              "managed negative", sum(v < 0 for v in values), "missing", len(group) - len(values))
    added = [r for r in rows if r["before"] != "APPROVED" and r["after"] == "APPROVED"]
    print("Additional approvals", len(added), "without a verified positive paper outcome",
          sum(r["managed_net_r"] is None or r["managed_net_r"] <= 0 for r in added))
    pairs = list(paired(rows))
    for i, name in enumerate(("EV", "paper score")):
        values = [pair[i]["managed_net_r"] for pair in pairs]
        print(name, "paired", len(values), "wins", sum(v > 0 for v in values),
              "losses", sum(v < 0 for v in values), "total R", round(sum(values), 3))


if __name__ == "__main__":
    main()
