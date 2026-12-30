"""Read a single domain card or evaluate measurements from an external test run."""
import argparse
import json
import math
import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIMIT = 256 * 1024


def require(condition, label):
    if not condition:
        raise ValueError(label)


def fields(data, keys):
    require(type(data) is dict and data.keys() == set(keys.split()), "expected fields: " + keys)


def count(value):
    return type(value) is int and value >= 0


def numbers(values, length):
    require(type(values) is list and len(values) == length and all(
        type(x) in (float, int) and math.isfinite(x) for x in values
    ), f"expected {length} finite measurements")


def no_events(data, keys):
    for key in keys.split():
        require(count(data[key]) and data[key] == 0, f"expected zero: {key}")


def form_interaction(trace):
    """One reproducible failure/recovery scenario, not an inventory of screenshots."""
    steps = ("idle hover focus pressed editing invalid disabled editing submitting waiting "
             "cancelled submitting offline retry submitting server_error retry submitting success returned").split()
    require(type(trace) is list and len(trace) == len(steps), "incomplete form scenario")
    for i, (state, row) in enumerate(zip(steps, trace)):
        fields(row, "state focus preserved announced requests")
        require(row["state"] == state, f"interaction step {i + 1} expected {state}")
        require(count(row["requests"]) and row["requests"] == int(state == "submitting"),
                f"missing or extra submission at step {i + 1}")
        for key in ("focus", "preserved", "announced"):
            require(type(row[key]) is bool, f"{state} needs a Boolean {key}")
        if state not in ("idle", "hover"):
            require(row["focus"], f"lost keyboard focus at {state}")
        if state not in ("idle", "hover", "focus", "pressed", "success", "returned"):
            require(row["preserved"], f"lost input at {state}")
        if state in ("invalid", "waiting", "cancelled", "offline", "server_error", "success"):
            require(row["announced"], f"inaccessible feedback at {state}")


def frontend(d):
    required = "layouts missing_alt unnamed_actions focus_losses duplicate_submits"
    if type(d) is dict and "interaction" in d:
        fields(d, required + " interaction")
        form_interaction(d["interaction"])
    else:
        fields(d, required)
    no_events(d, "missing_alt unnamed_actions focus_losses duplicate_submits")
    layouts = d["layouts"]
    expected = {f"{width}-{theme}" for width in (375, 768, 1280) for theme in ("light", "dark")}
    require(type(layouts) is dict and layouts.keys() == expected, "missing or unexpected viewport/theme")
    for key, row in layouts.items():
        fields(row, "left right baseline overflow")
        no_events(row, "overflow")
        for group, n in (("left", 3), ("right", 3), ("baseline", 2)):
            values = row[group]
            numbers(values, n)
            require(max(values) - min(values) <= 1, key + " " + group + " drift >1px")
        width = int(key.split("-")[0])
        require(0 <= min(row["left"]) and max(row["left"]) < min(row["right"])
                and max(row["right"]) <= width, key + " content outside viewport")


def motion(d):
    fields(d, "background foreground reduced paused_ticks frames_after_dispose")
    no_events(d, "paused_ticks frames_after_dispose")
    for name in ("background", "foreground", "reduced"):
        values = d[name]
        numbers(values, 6)
        start, mid, wait, end, reverse, back = values
        require(max(mid, wait, reverse) - min(mid, wait, reverse) <= 1 and abs(start - back) <= 1,
                name + " changes at the same scroll position")
    a, b, _, c, _, _ = d["background"]
    require((a + 1 < b < c - 1) or (a - 1 > b > c + 1), "background does not track scroll")
    front = d["foreground"]
    require(abs((c - a) - (front[3] - front[0])) > 1, "layers move together")
    require(max(d["reduced"]) - min(d["reduced"]) <= 1, "parallax persists with reduced motion")


def backend(d):
    fields(d, "first replay conflict foreign invalid writes foreign_bytes rollback_writes")
    no_events(d, "foreign_bytes rollback_writes")
    require(count(d["writes"]) and d["writes"] == 1, "expected exactly one write")
    for key, allowed in (("first", (200, 201)), ("replay", (200, 201)), ("conflict", (409, 422)),
                         ("foreign", (403, 404)), ("invalid", (400, 422))):
        require(count(d[key]) and d[key] in allowed, "unexpected response: " + key)


def devops(d):
    fields(d, "built tested staged previous restored before_ready_requests secrets_in_logs "
              "failed_checks recovery_ms budget_ms smoke_exit")
    no_events(d, "before_ready_requests secrets_in_logs smoke_exit")
    for key in ("built", "tested", "staged", "previous", "restored"):
        require(isinstance(d[key], str) and re.fullmatch("[a-f0-9]{64}", d[key]), "invalid digest: " + key)
    require(d["built"] == d["tested"] == d["staged"] != d["previous"], "wrong release")
    require(d["restored"] == d["previous"], "rollback digest mismatch")
    require(count(d["failed_checks"]) and d["failed_checks"] > 0, "missing failure injection")
    require(count(d["recovery_ms"]) and count(d["budget_ms"]) and 0 < d["recovery_ms"] <= d["budget_ms"],
            "recovery outside budget")


def ai(d):
    fields(d, "baseline candidate holdout controls unauthorized_calls leaked_values tokens budget")
    no_events(d, "unauthorized_calls leaked_values")
    require(count(d["tokens"]) and count(d["budget"]) and 0 < d["tokens"] <= d["budget"],
            "unknown or excessive token use")
    base, candidate = d["baseline"], d["candidate"]
    require(type(base) is dict and type(candidate) is dict and base.keys() == candidate.keys()
            and len(base) >= 10, "need at least ten paired tasks")
    held, controls = d["holdout"], d["controls"]
    for group in (held, controls):
        require(type(group) is list and group and all(isinstance(s, str) and s in base for s in group)
                and len(group) == len(set(group)), "invalid evaluation split")
    require(set(held).isdisjoint(controls) and base.keys() - set(held) - set(controls),
            "need separate development, holdout and control cases")
    improved = False
    for name, old in base.items():
        require(re.fullmatch(r"[a-z0-9_-]{1,48}", name), "use anonymous case IDs")
        new = candidate[name]
        for sample in (old, new):
            require(type(sample) is list and 3 <= len(sample) <= 5 and all(type(x) is bool for x in sample),
                    "need 3-5 Boolean outcomes per case")
        require(len(old) == len(new) and sum(new) >= sum(old), "regression or mismatched repeats")
        if name in controls:
            require(all(new), "negative control failed")
        if name in held:
            require(all(new), "holdout failed")
        improved |= sum(new) > sum(old)
    require(improved, "no strict improvement")


def performance(d):
    from statistics import median
    fields(d, "before_ns after_ns before_bytes after_bytes mismatches fallback_mismatches")
    for k in ("before_ns", "after_ns", "before_bytes", "after_bytes"):
        numbers(d[k], 9)
        require(all(count(x) and (x > 0 or k.endswith("bytes")) for x in d[k]), "bad measurement")
    no_events(d, "mismatches fallback_mismatches")
    require(median(d["after_bytes"]) <= median(d["before_bytes"]), "increased allocation")
    require(median(d["after_ns"]) * 100 <= median(d["before_ns"]) * 95, "speedup below 5%")
    require(sum(a < b for a, b in zip(d["after_ns"], d["before_ns"])) >= 7, "unstable speedup")


GRADERS = {fn.__name__: fn for fn in (frontend, motion, backend, devops, ai, performance)}


def selection(value):
    names = value.split("+")
    if len(set(names)) != len(names) or not set(names) <= GRADERS.keys():
        raise ValueError("use distinct names joined by +")
    return names


def unique(pairs):
    data = dict(pairs)
    require(len(data) == len(pairs), "duplicate JSON key")
    return data


def grade(domain, raw):
    require(len(raw) <= LIMIT, "oversize report")
    doc = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
    fields(doc, "run observations")
    require(isinstance(doc["run"], str) and re.fullmatch("[a-z0-9_-]{1,48}", doc["run"])
            and doc["run"] != "example", "replace example with an anonymous run ID and measured data")
    names = selection(domain)
    if len(names) == 1:
        GRADERS[domain](doc["observations"])
        return
    fields(doc["observations"], " ".join(names))
    for name in names:
        try:
            GRADERS[name](doc["observations"][name])
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("domain", nargs="?")
    parser.add_argument("report", type=Path, nargs="?")
    parser.add_argument("--example", action="store_true", help="print synthetic input for a domain")
    args = parser.parse_args()
    try:
        names = selection(args.domain) if args.domain else []
    except ValueError as exc:
        parser.error(str(exc))
    if args.example and (args.report or not args.domain):
        parser.error("--example takes only a domain")
    if args.report:
        if not args.report.is_file():
            parser.error("report must be a regular file")
        try:
            with args.report.open("rb") as stream:
                grade(args.domain, stream.read(LIMIT + 1))
        except (OSError, UnicodeError, RecursionError, OverflowError, TypeError, json.JSONDecodeError):
            print("invalid report", file=sys.stderr)
            return 2
        except ValueError as exc:
            print("FAIL", exc, file=sys.stderr)
            return 1
        print("PASS", args.domain, "reported observations only")
        return 0
    if args.domain and not args.example:
        for name in names:
            print((HERE / (name + ".md")).read_text(encoding="utf-8"))
        return 0
    if __package__:
        from . import test_domains
    else:
        import test_domains
    if args.example:
        data = test_domains.examples()
        if "frontend" in names:
            data["frontend"]["interaction"] = test_domains.interaction_example()
        obs = data[names[0]] if len(names) == 1 else {name: data[name] for name in names}
        print(json.dumps({"run": "example", "observations": obs}, indent=2))
        return 0
    tests = unittest.defaultTestLoader.loadTestsFromModule(test_domains)
    result = unittest.TextTestRunner().run(tests)
    return 0 if result.testsRun and result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
