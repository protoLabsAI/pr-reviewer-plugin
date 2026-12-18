#!/usr/bin/env python3
"""Read-only overlap measurement from finding_accounting telemetry.

Shares are fractions (zero for empty denominators). Only report, verify, and
synthesize are panel stages; later dispatcher audit entries are not panel output.
"""

import argparse
import json
from collections import Counter, defaultdict
from datetime import date
from itertools import combinations
from pathlib import Path

DISPOSITIONS = ("refuted", "unsupported", "out-of-scope")


def load_rounds(directory, since=None):
    """Return (accounting objects, malformed line count); never modify inputs."""
    cutoff = date.fromisoformat(since) if isinstance(since, str) else since
    rounds, malformed = [], 0
    for path in sorted(Path(directory).glob("*.jsonl")):
        if cutoff:
            try:
                day = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if day < cutoff:
                continue
        with path.open("rb") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError("event is not an object")
                    if event.get("event") != "finding_accounting":
                        continue
                    account = event.get("accounting")
                    if not isinstance(account, dict) or not isinstance(account.get("raw"), dict):
                        raise ValueError("missing inventory")
                    if not isinstance(account.get("transitions", []), list) or not all(
                        isinstance(row, dict) and isinstance(row.get("lane"), str) for row in account["raw"].values()
                    ):
                        raise ValueError("invalid inventory")
                    rounds.append(account)
                except (ValueError, UnicodeError):
                    malformed += 1
    return rounds, malformed


def round_stats(accounting):
    """Measure the last panel stage, using the last transition for each raw id."""
    raw = accounting["raw"]
    transitions = [t for t in accounting.get("transitions", []) if isinstance(t, dict)]
    stage = next(
        (s for s in ("report", "verify", "synthesize") if any(t.get("stage") == s for t in transitions)),
        None,
    )
    final = {
        t["raw_id"]: t
        for t in transitions
        if stage is not None and t.get("stage") == stage and isinstance(t.get("raw_id"), str)
    }
    lanes = {lane: {"raw": 0, "dropped": 0} for lane in accounting.get("lanes", {})}
    dropped = dict.fromkeys(DISPOSITIONS, 0)
    groups = defaultdict(list)
    unaccounted = 0
    for rid, row in raw.items():
        lane = row["lane"]
        lanes.setdefault(lane, {"raw": 0, "dropped": 0})["raw"] += 1
        transition = final.get(rid, {})
        after = transition.get("after")
        disposition = after.get("disposition") if isinstance(after, dict) else None
        target = transition.get("target")
        if isinstance(disposition, str) and disposition in dropped:
            dropped[disposition] += 1
            lanes[lane]["dropped"] += 1
        elif isinstance(target, str) and target:
            groups[target].append(lane)
        else:
            unaccounted += 1
    cross_lane = same_lane = 0
    pairs = Counter()
    for members in groups.values():
        unique = sorted(set(members))
        if len(unique) >= 2:
            cross_lane += 1
            pairs.update(combinations(unique, 2))
        elif len(members) >= 2:
            same_lane += 1
    return dict(
        stage=stage,
        raw=len(raw),
        survivors=len(groups),
        cross_lane=cross_lane,
        same_lane_merges=same_lane,
        dropped=dropped,
        unaccounted=unaccounted,
        lanes=lanes,
        lane_pairs=pairs,
    )


def aggregate(stats):
    """Combine counts before computing shares, so rounds are weighted by findings."""
    result = dict(rounds=0, raw=0, survivors=0, cross_lane=0, same_lane_merges=0, unaccounted=0)
    dropped = dict.fromkeys(DISPOSITIONS, 0)
    lanes = {}
    pairs = Counter()
    for row in stats:
        result["rounds"] += 1
        for key in ("raw", "survivors", "cross_lane", "same_lane_merges", "unaccounted"):
            result[key] += row[key]
        for key in dropped:
            dropped[key] += row["dropped"][key]
        for lane, counts in row["lanes"].items():
            total = lanes.setdefault(lane, {"raw": 0, "dropped": 0})
            for key in total:
                total[key] += counts[key]
        pairs.update(row["lane_pairs"])
    result["cross_lane_share"] = result["cross_lane"] / result["survivors"] if result["survivors"] else 0
    result["dropped"] = dropped
    result["dropped_share"] = sum(dropped.values()) / result["raw"] if result["raw"] else 0
    result["dropped_share_by_disposition"] = {
        key: count / result["raw"] if result["raw"] else 0 for key, count in dropped.items()
    }
    for counts in lanes.values():
        counts["drop_rate"] = counts["dropped"] / counts["raw"] if counts["raw"] else 0
    result["lanes"] = dict(sorted(lanes.items()))
    result["lane_pairs"] = [
        {"lanes": list(pair), "survivors": count}
        for pair, count in sorted(pairs.items(), key=lambda item: (-item[1], item[0]))
    ]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--telemetry-dir", required=True, type=Path)
    parser.add_argument("--since", type=date.fromisoformat)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if not args.telemetry_dir.is_dir():
        parser.error("--telemetry-dir must be an existing directory")
    rounds, malformed = load_rounds(args.telemetry_dir, args.since)
    result = aggregate(map(round_stats, rounds))
    result["malformed_lines"] = malformed
    if args.json:
        print(json.dumps(result, sort_keys=True))
        return
    print(f"Rounds: {result['rounds']} | Raw: {result['raw']} | Malformed lines: {malformed}")
    print(f"Survivors: {result['survivors']} | Cross-lane: {result['cross_lane']} ({result['cross_lane_share']:.1%})")
    print(f"Same-lane merges: {result['same_lane_merges']} | Unaccounted: {result['unaccounted']}")
    print(f"Dropped: {sum(result['dropped'].values())} ({result['dropped_share']:.1%} of raw)")
    for disposition, count in result["dropped"].items():
        print(f"  {disposition}: {count} ({result['dropped_share_by_disposition'][disposition]:.1%} of raw)")
    print(f"{'Lane':30} {'Raw':>8} {'Dropped':>8} {'Drop rate':>10}")
    for lane, counts in result["lanes"].items():
        print(f"{lane:30} {counts['raw']:8} {counts['dropped']:8} {counts['drop_rate']:10.1%}")
    print("Lane pairs (cross-lane survivors):")
    for pair in result["lane_pairs"]:
        print(f"  {' + '.join(pair['lanes'])}: {pair['survivors']}")


if __name__ == "__main__":
    main()
