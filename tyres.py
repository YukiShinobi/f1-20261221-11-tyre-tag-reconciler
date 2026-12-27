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


def make_dispatch(data, report, car, plan):
    """Record the exact four barcodes chosen for each stint."""
    _, sets = allocation(data)
    fitments = []
    for row in pick(report, car, plan):
        tyres = sets[car, row["set"]]["tyres"]
        fitments.append(dict(row, barcodes={corner: tyres[corner]["barcode"]
                                           for corner in CORNERS}))
    return dict(version=1, car=car, allocation_sha256=report["allocation_sha256"],
                scans_sha256=report["scans_sha256"], fitments=fitments)


def verify_dispatch(data, report, dispatch):
    """Recheck the original sets at handover without silently picking substitutes."""
    if (not isinstance(dispatch, dict) or type(dispatch.get("version")) is not int
            or dispatch["version"] != 1 or not isinstance(dispatch.get("car"), str)
            or not isinstance(dispatch.get("fitments"), list)
            or not 1 <= len(dispatch["fitments"]) <= 3
            or any(not isinstance(dispatch.get(key), str)
                   or not re.fullmatch(r"[0-9a-f]{64}", dispatch[key])
                   for key in ("allocation_sha256", "scans_sha256"))):
        raise ValueError("invalid dispatch receipt")
    car = dispatch["car"]
    _, allocation_sets = allocation(data)
    by_set = {entry["set"]: entry for entry in report["sets"] if entry["car"] == car}
    seen = set()
    last_lap = 0
    checks = []
    for row in dispatch["fitments"]:
        if not isinstance(row, dict):
            raise ValueError("invalid dispatch fitment")
        kit, lap, barcodes = (row.get(key) for key in ("set", "first_lap", "barcodes"))
        if (not isinstance(kit, str) or kit in seen or type(lap) is not int
                or not last_lap < lap <= 200 or (not checks and lap != 1)
                or not isinstance(row.get("compound"), str) or type(row.get("age")) is not int
                or not 0 <= row["age"] <= 199 or (checks and row["age"] != 0)
                or not isinstance(barcodes, dict) or barcodes.keys() != set(CORNERS)
                or any(not isinstance(tag, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tag)
                       for tag in barcodes.values())
                or len(set(barcodes.values())) != len(CORNERS)):
            raise ValueError("invalid dispatch fitment")
        seen.add(kit)
        last_lap = lap
        current = by_set.get(kit)
        reasons = []
        if current is None:
            reasons.append("set_removed")
        else:
            tyres = allocation_sets[car, kit]["tyres"]
            if any(tyres[corner]["barcode"] != barcodes[corner] for corner in CORNERS):
                reasons.append("barcodes_changed")
            if any(row[k] != current[k] for k in ("age", "compound")):
                reasons.append("set_metadata_changed")
            if current["category"] == "blocked":
                reasons.append("scan_blocked")
        checks.append(dict(first_lap=lap, set=kit, reasons=reasons,
                           scan_issues=current["issues"] if current else {}))
    return dict(car=car, ready=all(not c["reasons"] for c in checks),
                allocation_changed=dispatch["allocation_sha256"] != report["allocation_sha256"],
                scan_content_changed=dispatch["scans_sha256"] != report["scans_sha256"],
                fitments=checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("allocation", type=Path)
    parser.add_argument("scans", type=Path)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--car")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scenario", type=Path)
    mode.add_argument("--plans", type=Path)
    mode.add_argument("--dispatch", type=Path, help="make a dispatch receipt from ranked plans")
    mode.add_argument("--verify-dispatch", type=Path, help="check a receipt using the supplied scans")
    args = parser.parse_args()
    if bool(args.car) != bool(args.scenario or args.plans or args.dispatch):
        parser.error("use --car with --scenario, --plans or --dispatch")
    if args.previous and (args.car or args.verify_dispatch):
        parser.error("--previous is a standalone comparison mode")
    try:
        data = args.allocation.read_bytes()
        result = reconcile(data, args.scans.read_bytes())
        if args.previous:
            result["changes"] = changes(reconcile(data, args.previous.read_bytes()), result)
        if args.scenario:
            result = constrain(result, args.car, json.loads(args.scenario.read_text("utf-8")))
        plans_path = args.plans or args.dispatch
        if plans_path:
            plans = json.loads(plans_path.read_text("utf-8"))
            if not isinstance(plans, list) or not plans:
                raise ValueError("supply ranked simulator output")
            result = (make_dispatch(data, result, args.car, plans[0]) if args.dispatch
                      else pick(result, args.car, plans[0]))
        if args.verify_dispatch:
            receipt = json.loads(args.verify_dispatch.read_text("utf-8"))
            result = verify_dispatch(data, result, receipt)
        print(json.dumps(result, indent=2, allow_nan=False))
        return int(bool(args.verify_dispatch and not result["ready"]))
    except (ValueError, csv.Error, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
