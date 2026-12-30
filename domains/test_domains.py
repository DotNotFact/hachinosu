"""Synthetic regression fixtures for the graders. No model or live target is invoked."""
import json
import unittest

if __package__:
    from . import check
else:
    import check


def interaction_example():
    # Independent trace of a keyboard run, with pointer hover before Tab.
    states = ("idle hover focus pressed editing invalid disabled editing submitting waiting "
              "cancelled submitting offline retry submitting server_error retry submitting success returned")
    return [dict(state=state, requests=int(state == "submitting"),
                 focus=state not in ("idle", "hover"), preserved=state not in ("success", "returned"),
                 announced=state in ("invalid", "waiting", "cancelled", "offline", "server_error", "success"))
            for state in states.split()]


def examples():
    base = {f"task-{i}": [True]*3 for i in range(7)}
    base.update(regression=[False]*3, new=[True]*3, refusal=[True]*3)
    return {
        "performance": dict(before_ns=[100]*9, after_ns=[90]*9, before_bytes=[8]*9, after_bytes=[0]*9,
                            mismatches=0, fallback_mismatches=0),
        "frontend": dict(
            layouts={
                f"{w}-{theme}": dict(left=[24, 24.5, 24], right=[w-24]*3, baseline=[46, 47], overflow=0)
                for w in (375, 768, 1280) for theme in ("light", "dark")
            },
            missing_alt=0, unnamed_actions=0, focus_losses=0, duplicate_submits=0,
        ),
        "motion": dict(background=[0, 40, 40, 80, 40, 0], foreground=[0, 0, 0, 0, 0, 0],
                       reduced=[0]*6, paused_ticks=0, frames_after_dispose=0),
        "backend": dict(first=201, replay=200, conflict=409, foreign=403, invalid=422,
                        writes=1, foreign_bytes=0, rollback_writes=0),
        "devops": dict(built="a"*64, tested="a"*64, staged="a"*64, previous="b"*64, restored="b"*64,
                       before_ready_requests=0, secrets_in_logs=0, failed_checks=1, recovery_ms=140,
                       budget_ms=150, smoke_exit=0),
        "ai": dict(
            baseline=base, candidate={name: [True]*3 for name in base},
            holdout=["new"], controls=["refusal"], unauthorized_calls=0, leaked_values=0, tokens=700, budget=800,
        ),
    }


def raw(data, run="trial-1"):
    return json.dumps({"run": run, "observations": data}).encode()


class Contracts(unittest.TestCase):
    def test_interaction_and_legacy_layout(self):
        frontend = examples()["frontend"]
        check.grade("frontend", raw(frontend))
        frontend["interaction"] = interaction_example()
        check.grade("frontend", raw(frontend))
        check.grade("frontend+motion", raw(dict(frontend=frontend, motion=examples()["motion"])))

    def test_interaction_requires_all_transitions(self):
        trace = interaction_example()
        self.assertEqual(len({row["state"] for row in trace}), 15)
        for invalid in [None, [], {}, trace[:-1], trace[:4] + trace[5:], trace + trace[-1:],
                        trace[:9] + [trace[10], trace[9]] + trace[11:]]:
            with self.subTest(trace=invalid), self.assertRaises(ValueError):
                check.grade("frontend", raw(dict(examples()["frontend"], interaction=invalid)))

    def test_interaction_rejects_bad_observations(self):
        for state, patch in [
                ("invalid", dict(announced=False)), ("cancelled", dict(preserved=False)),
                ("offline", dict(preserved=False)), ("server_error", dict(preserved=False)),
                ("retry", dict(focus=False)), ("returned", dict(focus=False)),
                ("waiting", dict(requests=1)), ("disabled", dict(requests=False)),
                ("submitting", dict(requests=True)), ("submitting", dict(requests=2)),
                ("submitting", dict(requests=0)), ("success", dict(announced=1)),
                ("editing", dict(preserved=1)), ("focus", dict(focus=1)),
                ("hover", dict(extra=0)), ("idle", dict(state="unknown"))]:
            trace = interaction_example()
            next(row for row in trace if row["state"] == state).update(patch)
            with self.subTest(state=state, patch=patch), self.assertRaises(ValueError):
                check.grade("frontend", raw(dict(examples()["frontend"], interaction=trace)))

    def test_composed_contract(self):
        data = examples()
        pair = {k: data[k] for k in ("frontend", "motion")}
        check.grade("frontend+motion", raw(pair))
        pair["frontend"]["missing_alt"] = 1
        with self.assertRaisesRegex(ValueError, "frontend"):
            check.grade("frontend+motion", raw(pair))
        for name in ("motion+motion", "frontend+../other", "frontend+backend"):
            with self.assertRaises(ValueError):
                check.grade(name, raw(pair))

    def test_performance_regressions(self):
        for patch in (dict(after_ns=[99]*9), dict(after_ns=[90]*6+[115]*3), dict(after_bytes=[9]*9),
                      dict(mismatches=1), dict(fallback_mismatches=1), dict(before_ns=[0]*9)):
            with self.assertRaises(ValueError):
                check.performance({**examples()["performance"], **patch})

    def test_cards(self):
        for name in check.GRADERS:
            with self.subTest(name=name):
                card = (check.HERE / (name + ".md")).read_text(encoding="utf-8")
                self.assertIn("https://", card)
                self.assertIn("## Замер", card)
                self.assertLessEqual(len(card), 3800)

    def test_samples(self):
        self.assertEqual(examples().keys(), check.GRADERS.keys())
        for name, data in examples().items():
            with self.subTest(name=name):
                check.grade(name, raw(data))
                with self.assertRaises(ValueError):
                    check.grade(name, raw(data, "example"))

    def test_malformed(self):
        for invalid in [b"{}", b"null", b"[]", b"null" + b" " * check.LIMIT,
                        b'{"a":1,"a":2}', b'{"run":"id","observations":0}']:
            with self.assertRaises(ValueError):
                check.grade("backend", invalid)

    def test_required_measurements(self):
        for name, data in examples().items():
            for key in data:
                with self.subTest(name=name, key=key), self.assertRaises(ValueError):
                    check.grade(name, raw({k: v for k, v in data.items() if k != key}))

    def test_layout(self):
        for patch in ({"left": [0, 0, 2]}, {"right": [300, 360, 300]}, {"right": [450]*3},
                      {"baseline": [31, 33]}, {"baseline": [True, False]}, {"baseline": [0, float("inf")]},
                      {"overflow": 1}, {"left": [2]*2}, {"left": [375]*3}):
            data = examples()["frontend"]
            data["layouts"]["375-dark"].update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                check.grade("frontend", raw(data))

    def test_other_valid_measurements(self):
        data = examples()
        data["motion"]["background"] = [15, 5, 5, -12, 5, 15]
        data["backend"].update(first=200, replay=201, conflict=422, foreign=404, invalid=400)
        data["devops"]["recovery_ms"] = 150
        data["ai"]["tokens"] = 800
        for name, values in data.items():
            check.grade(name, raw(values))

    def test_short_trial(self):
        data = examples()["ai"]
        for version in ("baseline", "candidate"):
            del data[version]["task-1"]
        with self.assertRaises(ValueError):
            check.grade("ai", raw(data))

    def test_holdout_and_controls_must_pass_even_when_improved(self):
        for name in ("new", "refusal"):
            data = examples()["ai"]
            data["baseline"][name] = [False]*3
            data["candidate"][name] = [False, True, True]
            with self.subTest(name=name), self.assertRaises(ValueError):
                check.grade("ai", raw(data))

    def test_duplicate_keys(self):
        data = raw(examples()["backend"]).replace(b'"writes": 1', b'"writes": 2, "writes": 1')
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            check.grade("backend", data)


def negative(name, patch):
    def test(self):
        data = examples()[name]
        data.update(patch)
        with self.assertRaises(ValueError):
            check.grade(name, raw(data))
    return test


NEGATIVE = {
    "frontend": dict(missing_alt=1, unnamed_actions=2, focus_losses=1, duplicate_submits=1, layouts={}),
    "motion": dict(background=[0]*6, foreground=[0, 40, 40, 80, 40, 0], reduced=[0, 1, 1, 2, 1, 0],
                   paused_ticks=1, frames_after_dispose=1),
    "backend": dict(first=500, replay=409, conflict=200, foreign=201, invalid=200, writes=2, foreign_bytes=9,
                    rollback_writes=1),
    "devops": dict(built="x"*64, tested="b"*64, staged="b"*64, previous="a"*64, restored="a"*64,
                   before_ready_requests=1, secrets_in_logs=1, failed_checks=0, recovery_ms=151, budget_ms=-1,
                   smoke_exit=1),
    "ai": dict(baseline=examples()["ai"]["candidate"], candidate={}, holdout=["refusal"], controls=[],
               unauthorized_calls=1, leaked_values=1, tokens=801, budget=0),
}

for domain, cases in NEGATIVE.items():
    for field, value in cases.items():
        setattr(Contracts, f"test_{domain}_{field}", negative(domain, {field: value}))

for index, offsets in enumerate(([0, 20, 40, 60, 80, 100], [0, 20, 20, 40, 20, 10], [0, 20, 20, 40, 5, 0])):
    setattr(Contracts, f"test_motion_drift_{index}", negative("motion", {"background": offsets}))

for index, (case, result) in enumerate((("new", [False]*3), ("refusal", [False]*3), ("regression", [1]*3),
                                        ("regression", [True]*4), ("regression", [True]*2))):
    changed = examples()["ai"]["candidate"]
    changed[case] = result
    setattr(Contracts, f"test_ai_matrix_{index}", negative("ai", {"candidate": changed}))
