"""Reconcile one weekend allocation against independent garage scan rounds."""
import argparse
from collections import defaultdict
import csv
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re


CORNERS = ("FL", "FR", "RL", "RR")


def rows(data, header):
    reader = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    if next(reader, None) != header.split():
        raise ValueError("expected " + header)
    for row in reader:
        if len(row) != len(header.split()) or any(
                not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", field) for field in row):
            raise ValueError(f"invalid fields on line {reader.line_num}")
        if row[2] not in CORNERS:
            raise ValueError(f"invalid corner on line {reader.line_num}")
        yield reader.line_num, row


def allocation(data):
    tags, sets = {}, {}
    for line, row in rows(data, "car set corner barcode compound age status"):
        car, kit, corner, tag, compound, age, status = row
        if not re.fullmatch("[0-9]{1,3}", age) or status not in ("clear", "hold", "returned"):
            raise ValueError(f"invalid age or status on line {line}")
        if tag in tags:
            raise ValueError(f"barcode already allocated on line {line}")
        tags[tag] = (car, kit, corner)
        group = sets.setdefault((car, kit), dict(compound=compound, age=int(age), tyres={}))
        if group["compound"] != compound or group["age"] != int(age) or corner in group["tyres"]:
            raise ValueError(f"inconsistent set or repeated corner on line {line}")
        group["tyres"][corner] = {"barcode": tag, "status": status}
    if not sets:
        raise ValueError("empty allocation")
    for key, group in sets.items():
        if group["tyres"].keys() != set(CORNERS):
            raise ValueError(f"incomplete allocation for {key}")
    return tags, sets


def reconcile(data, scans):
    expected, sets = allocation(data)
    sightings, slots = defaultdict(list), defaultdict(list)
    misplaced = []
    for line, row in rows(scans, "car set corner barcode"):
        car, kit, corner, tag = row
        slot = (car, kit, corner)
        sightings[tag].append(line)
        slots[slot].append(tag)
        if tag in expected and expected[tag] != slot:
            misplaced.append(dict(barcode=tag, line=line, expected=expected[tag], found=slot))

    results, stock = [], {}
    for (car, kit), group in sorted(sets.items()):
        flags = {}
        for corner in CORNERS:
            item = group["tyres"][corner]
            tag = item["barcode"]
            actual = slots.get((car, kit, corner), [])
            reasons = []
            if not sightings.get(tag):
                reasons.append("missing")
            elif len(sightings[tag]) > 1:
                reasons.append("duplicate")
            if sightings.get(tag) and tag not in actual:
                reasons.append("misplaced")
            if any(other != tag for other in actual):
                reasons.append("wrong_tag")
            if item["status"] != "clear":
                reasons.append(item["status"])
            if reasons:
                flags[corner] = dict(expected=tag, scanned=actual, reasons=reasons)
        compound = group["compound"]
        category = "blocked" if flags else "used" if group["age"] else "fresh"
        counts = stock.setdefault(car, {}).setdefault(compound, dict(fresh=0, used=0, blocked=0))
        counts[category] += 1
        results.append(dict(car=car, set=kit, compound=compound, age=group["age"],
                            category=category, issues=flags))
    return dict(allocation_sha256=sha256(data).hexdigest(), scans_sha256=sha256(scans).hexdigest(),
                missing=sorted(expected.keys() - sightings.keys()),
                unknown={tag: lines for tag, lines in sightings.items() if tag not in expected},
                duplicates={tag: lines for tag, lines in sightings.items() if len(lines) > 1},
                misplaced=misplaced, sets=results, stock=stock)


def changes(previous, current):
    if previous["allocation_sha256"] != current["allocation_sha256"]:
        raise ValueError("rounds must share the same allocation")
    result = {"previous_sha256": previous["scans_sha256"], "cleared": [], "new_blocks": [],
              "still_blocked": []}
    for before, after in zip(previous["sets"], current["sets"]):
        was = before["category"] == "blocked"
        now = after["category"] == "blocked"
        if was or now:
            key = "still_blocked" if was and now else "new_blocks" if now else "cleared"
            result[key].append([after["car"], after["set"]])
    for field in ("missing", "duplicates", "unknown"):
        old, new = set(previous[field]), set(current[field])
        result[field] = dict(resolved=sorted(old - new), introduced=sorted(new - old))
    return result


def inventory(report, car):
    if car not in report["stock"]:
        raise ValueError("unknown car")
    return [s for s in report["sets"] if s["car"] == car and s["category"] != "blocked"]


def constrain(report, car, scenario):
    """Apply counts to a fresh copy. One matched used start can supplement fresh stock."""
    stock = inventory(report, car)
    if not isinstance(scenario, dict) or not isinstance(scenario.get("compounds"), dict):
        raise ValueError("expected a scenario with compounds")
    start, age = scenario.get("start"), scenario.get("start_age", 0)
    if type(age) is not int or not 0 <= age <= 199:
        raise ValueError("invalid start_age")
    configs = {}
    for name, model in scenario["compounds"].items():
        if not isinstance(model, dict):
            raise ValueError("expected a model per compound")
        limit = model.get("sets", 3)
        if type(limit) is not int or not 0 <= limit <= 3:
            raise ValueError("invalid scenario stock limit")
        ages = [s["age"] for s in stock if s["compound"] == name]
        count = ages.count(0)
        if name == start and age:
            if age not in ages:
                raise ValueError("no verified start set of that age")
            count += 1
        configs[name] = dict(model, sets=min(limit, count))
    if not any(m["sets"] for m in configs.values()):
        raise ValueError("no eligible stock in scenario")
    if (age and not start) or (start is not None and (
            not isinstance(start, str) or start not in configs or not configs[start]["sets"])):
        raise ValueError("starting compound unavailable")
    return dict(scenario, compounds=configs)


def pick(report, car, plan):
    """Bind a simulator ledger to distinct physical sets, without mutating stock."""
    pool = inventory(report, car)
    if not isinstance(plan, dict):
        raise ValueError("expected a ranked plan")
    stops, names, ledger = (plan.get(k) for k in ("stops", "compounds", "ledger"))
    if (not isinstance(stops, list) or not isinstance(names, list) or not isinstance(ledger, list)
            or not ledger or len(names) != len(stops) + 1 or len(stops) > 2
            or any(type(n) is not int or not 1 <= n < len(ledger) for n in stops)
            or sorted(set(stops)) != stops):
        raise ValueError("invalid plan or missing lap ledger")
    picks = []
    for i, after in enumerate([0] + stops):
        row = ledger[after]
        age = row.get("wear_age") if isinstance(row, dict) else None
        if (type(age) is not int or age < 0 or (i and age) or row.get("lap") != after + 1
                or row.get("compound") != names[i]):
            raise ValueError("ledger does not match planned fitment")
        match = next((s for s in pool if s["compound"] == names[i] and s["age"] == age), None)
        if match is None:
            raise ValueError(f"no eligible {names[i]} set for lap {after + 1}")
        pool.remove(match)
        picks.append(dict(first_lap=after + 1, set=match["set"], compound=names[i], age=age))
    return picks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("allocation", type=Path)
    parser.add_argument("scans", type=Path)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--car")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scenario", type=Path)
    mode.add_argument("--plans", type=Path)
    args = parser.parse_args()
    if bool(args.car) != bool(args.scenario or args.plans) or (args.previous and args.car):
        parser.error("use --previous alone or --car with --scenario or --plans")
    try:
        data = args.allocation.read_bytes()
        result = reconcile(data, args.scans.read_bytes())
        if args.previous:
            result["changes"] = changes(reconcile(data, args.previous.read_bytes()), result)
        if args.scenario:
            result = constrain(result, args.car, json.loads(args.scenario.read_text("utf-8")))
        if args.plans:
            plans = json.loads(args.plans.read_text("utf-8"))
            if not isinstance(plans, list) or not plans:
                raise ValueError("supply ranked simulator output")
            result = pick(result, args.car, plans[0])
        print(json.dumps(result, indent=2, allow_nan=False))
    except (ValueError, csv.Error, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
