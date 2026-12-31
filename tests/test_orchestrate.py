import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import orchestrate as flow


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test Worker")
        self.git("config", "user.email", "test-worker")
        self.canonical = self.root / "canonical"
        self.canonical.mkdir()
        flow.git(self.canonical, "init", "-b", "main")
        flow.git(self.canonical, "-c", "user.name=Test Worker", "-c", "user.email=test-worker",
                 "commit", "--allow-empty", "-m", "canonical")
        self.git("commit", "--allow-empty", "-m", "active")
        self.repo = "demo/sample"
        remote = f"https://github.com/{self.repo}.git"
        self.git("remote", "add", "origin", remote)
        flow.git(self.canonical, "remote", "add", "origin", remote)
        self.sha = flow.value(flow.git(self.source, "rev-parse", "HEAD"))
        self.profile = {"demo": dict(mode="write", repo=self.repo, active=str(self.source),
                                     canonical=str(self.canonical))}
        self.store = self.root / "runs"
        self.profile["demo"]["store"] = str(self.store)
        self.profile_path = self.root / "profile.json"
        self.profile_path.write_text(json.dumps(self.profile), encoding="utf-8")

    def git(self, *args):
        return flow.git(self.source, *args)

    def plan(self, number=12):
        with patch.object(flow, "remote_ref", return_value=self.sha), patch.object(
                flow, "gh", side_effect=["operator", "OPEN"]):
            return flow.project_plan(self.profile, "demo", number, online=True)

    def run_for(self, number=12, worker="writer"):
        return flow.Run(self.plan(number), self.store, worker)

    def prepare(self):
        run = self.run_for()
        with flow.writer(run.project):
            run.load(write=True)
            run.prepare(["src"], "implementation")
        return run

    def test_plan_distinguishes_clones_without_creating_state(self):
        plan = self.plan()
        self.assertFalse(plan["canonical"]["same_commit_as_main"])
        self.assertTrue(plan["active"]["same_commit_as_main"])
        self.assertEqual(plan["upstream"], self.sha)
        self.assertFalse(self.store.exists())

    def test_read_only_rejected_before_path_or_store(self):
        self.profile_path.write_text('{"demo":{"mode":"read-only"}}', encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = flow.main(["prepare", "demo", "12", "--profile", str(self.profile_path),
                                "--store", str(self.store), "--worker", "writer"])
        self.assertEqual(result, 2)
        self.assertEqual(json.loads(output.getvalue())["error"], "project-read-only")
        self.assertFalse(self.store.exists())

    def test_network_failures_redact_output_and_differ_from_empty_origin(self):
        for error, kind in [
            ("proxyconnect tcp: 127.0.0.1; private-value", "proxy"),
            ("fatal: Could not resolve host: example.invalid", "dns"),
            ("HTTP 401: private-value", "account"),
            ("fatal: failed to connect", "network"),
        ]:
            with self.subTest(kind=kind), patch("subprocess.run", return_value=
                    subprocess.CompletedProcess([], 1, b"", error.encode())):
                with self.assertRaisesRegex(flow.Blocked, f"^{kind}$"):
                    flow.gh(self.source, "api", "user")
        self.git("remote", "remove", "origin")
        with self.assertRaisesRegex(flow.Blocked, "^origin-missing$"):
            flow.project_plan(self.profile, "demo", 12)

    def test_writer_and_scope_refuse_second_assignment(self):
        first = self.prepare()
        script = ("import sys; sys.path.insert(0, sys.argv[1]); "
                  "import orchestrate as o; from pathlib import Path; "
                  "c=o.writer(Path(sys.argv[2])); c.__enter__()")
        with flow.writer(first.project):
            result = subprocess.run([sys.executable, "-B", "-c", script, str(TOOLS), str(first.project)],
                                    capture_output=True, timeout=15, check=False)
        self.assertIn(b"writer-busy", result.stderr)
        second = self.run_for(number=13, worker="other")
        with flow.writer(second.project):
            second.load(write=True)
            with self.assertRaisesRegex(flow.Blocked, "^scope-already-assigned$"):
                second.prepare(["src/part"], "implementation")
            second.prepare(["docs"], "implementation")

    def test_namespace_cannot_overlap_checkout(self):
        plan = self.plan()
        plan["active"]["path"] = str(self.root / "demo" / "sample")
        with self.assertRaisesRegex(flow.Blocked, "^state-inside-target$"):
            flow.Run(plan, self.root, "writer")

    def test_config_cannot_redirect_github(self):
        key = "url.https://example.invalid/.pushInsteadOf"
        for prefix in ("https://github.com/", ""):
            with self.subTest(prefix=prefix):
                self.git("config", key, prefix)
                with self.assertRaisesRegex(flow.Blocked, "^github-url-rewrite$"):
                    flow.github_url(self.source, self.repo)
        self.git("config", "--unset", key)
        url = f"https://github.com/{self.repo}.git"
        self.git("config", f"remote.{url}.url", "https://example.invalid/")
        with self.assertRaisesRegex(flow.Blocked, "^github-url-rewrite$"):
            flow.github_url(self.source, self.repo)

    def test_merged_ci_needs_proven_main_and_passed_main_check(self):
        ci = dict(pr={"state": "MERGED"}, run={"conclusion": "success"},
                  merged_into_main=True, main_run={"conclusion": "failure"})
        self.assertFalse(flow.ci_passed(ci))
        ci["main_run"]["conclusion"] = "success"
        self.assertTrue(flow.ci_passed(ci))
        ci["merged_into_main"] = False
        self.assertFalse(flow.ci_passed(ci))

    def test_recovers_registered_worktree_after_process_exits(self):
        run = self.run_for()
        script = (
            "import json, os, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "import orchestrate as o; r=o.Run(json.loads(sys.argv[2]), Path(sys.argv[3]), 'writer'); "
            "c=o.writer(r.project); c.__enter__(); r.load(write=True); "
            "r.reserve(['src'], 'implementation'); "
            "o.git(r.source, 'worktree', 'add', '-b', r.branch, str(r.path), r.state['base']); "
            "os._exit(73)"
        )
        child = subprocess.run([sys.executable, "-B", "-c", script, str(TOOLS), json.dumps(run.plan),
                                str(self.store)], capture_output=True, timeout=25, check=False)
        self.assertEqual(child.returncode, 73, child.stderr.decode())
        with flow.writer(run.project):
            self.assertEqual(run.load(write=True)["event"], "prepare-intent")
            self.assertEqual(run.recover_worktree()["event"], "worktree-ready")
            self.assertEqual(run.head(), self.sha)

    def change(self, run, contents):
        destination = run.path / "src"
        destination.mkdir(exist_ok=True)
        (destination / "feature.txt").write_text(contents, encoding="utf-8")
        flow.git(run.path, "add", "src")
        flow.git(run.path, "commit", "-m", contents)
        return run.head()

    def test_attempt_circuit_breaker_and_review_bound_to_sha(self):
        run = self.prepare()
        with flow.writer(run.project):
            head = self.change(run, "first")
            command = [sys.executable, "-B", "-c", "raise SystemExit(4)"]
            for attempt in (1, 2):
                record = run.test(command, 10)["attempts"][-1]
                self.assertEqual(record["attempt"], attempt)
                self.assertEqual(record["failure_signature"], "exit-4")
                self.assertEqual(record["commit"], head)
                self.assertRegex(record["diff_sha256"], r"^[a-f0-9]{64}$")
            with self.assertRaisesRegex(flow.Blocked, "^repeated-test-failure$"):
                run.test(command, 10)
            run.test([sys.executable, "-B", "-c", "print('pass')"], 10)
            with self.assertRaisesRegex(flow.Blocked, "^invalid-review$"):
                run.review("writer", head, "self report", "pass")
            run.review("other", head, "independent report", "pass")
            self.change(run, "second")
            with self.assertRaisesRegex(flow.Blocked, "^test-and-review-required$"):
                run.publish("demo")

    def test_pr_lost_acknowledgement_is_reconciled_without_second_create(self):
        run = self.prepare()
        with flow.writer(run.project):
            head = self.change(run, "feature")
            run.test([sys.executable, "-B", "-c", "print('pass')"], 10)
            run.review("other", head, "independent report", "pass")
            pr = dict(number=17, state="OPEN", headRefOid=head)
            with patch.object(run, "pr", return_value=None), patch.object(
                    flow, "remote_ref", return_value=head), patch.object(
                    flow, "gh", side_effect=flow.Blocked("github-timeout")) as create:
                with self.assertRaisesRegex(flow.Blocked, "^github-timeout$"):
                    run.publish("demo")
                self.assertEqual(create.call_count, 1)
            self.assertEqual(run.load(write=True)["pr_intent"], head)
            with patch.object(run, "pr", return_value=None), patch.object(flow, "gh") as create:
                with self.assertRaisesRegex(flow.Blocked, "^pr-effect-uncertain$"):
                    run.publish("demo")
                create.assert_not_called()
            with patch.object(run, "pr", return_value=pr), patch.object(flow, "gh") as create:
                self.assertEqual(run.publish("demo")["pr"], pr)
                create.assert_not_called()

    def test_push_intent_blocks_release_until_resolved(self):
        run = self.prepare()
        with flow.writer(run.project):
            head = self.change(run, "feature")
            run.test([sys.executable, "-B", "-c", "print('pass')"], 10)
            run.review("other", head, "independent report", "pass")
            git = flow.git

            def lost_push(*args, **kwargs):
                if args[1] == "push":
                    raise flow.Blocked("git-ref-timeout")
                return git(*args, **kwargs)

            with patch.object(run, "pr", return_value=None), patch.object(
                    flow, "remote_ref", return_value=None), patch.object(flow, "git", side_effect=lost_push):
                with self.assertRaisesRegex(flow.Blocked, "^git-ref-timeout$"):
                    run.publish("demo")
            self.assertEqual(run.load(write=True)["push_intent"], head)
            with self.assertRaisesRegex(flow.Blocked, "^unresolved-effect$"):
                run.release()
            run.plan["upstream"] = "1" * 40
            with patch.object(run, "pr", return_value=None), patch.object(
                    flow, "remote_ref", return_value=head):
                with self.assertRaisesRegex(flow.Blocked, "^upstream-advanced$"):
                    run.publish("demo")
            self.assertIsNone(run.state["push_intent"])
            self.assertEqual(run.state["pushed_head"], head)
            self.assertTrue(run.release()["released"])

    def test_absent_push_can_be_resolved_after_confirmed_process_exit(self):
        run = self.prepare()
        with flow.writer(run.project):
            run.record("push-intent", push_intent=self.sha)
            with patch.object(flow, "remote_ref", return_value=None):
                result = run.resolve_push("process exited before invoking Git")
            self.assertEqual(result["event"], "push-resolved-without-change")
            self.assertIsNone(result["push_intent"])
            self.assertTrue(run.release()["released"])

    def test_corrected_commit_updates_same_pr_only_after_new_evidence(self):
        run = self.prepare()
        with flow.writer(run.project):
            old_head = self.change(run, "first")
            old_pr = dict(number=17, state="OPEN", headRefOid=old_head)
            run.record("pr-observed", pr=old_pr)
            head = self.change(run, "fix")
            new_pr = dict(old_pr, headRefOid=head)
            with self.assertRaisesRegex(flow.Blocked, "^test-and-review-required$"):
                run.publish("demo")
            run.test([sys.executable, "-B", "-c", "print('pass')"], 10)
            run.review("other", head, "independent report", "pass")
            with patch.object(run, "pr", side_effect=[old_pr, new_pr]), patch.object(
                    run, "push") as push, patch.object(flow, "gh") as create:
                self.assertEqual(run.publish("demo")["pr"], new_pr)
                push.assert_called_once_with(head, expected=old_head)
                create.assert_not_called()

    def test_reconciled_update_clears_previous_commit_ci(self):
        run = self.prepare()
        with flow.writer(run.project):
            old_head = self.change(run, "first")
            old_pr = dict(number=17, state="OPEN", headRefOid=old_head)
            run.record("ci-observed", pr=old_pr, ci={"pr": old_pr, "run": {"headSha": old_head}})
            head = self.change(run, "fix")
            run.test([sys.executable, "-B", "-c", "print('pass')"], 10)
            run.review("other", head, "independent report", "pass")
            run.record("push-intent", push_intent=head, push_expected=old_head)
            mismatched = dict(old_pr, number=18, headRefOid=head)
            with patch.object(run, "pr", return_value=mismatched), patch.object(
                    flow, "remote_ref", return_value=head):
                with self.assertRaisesRegex(flow.Blocked, "^pr-identity-mismatch$"):
                    run.publish("demo")
            new_pr = dict(old_pr, headRefOid=head)
            with patch.object(run, "pr", return_value=new_pr):
                result = run.publish("demo")
            self.assertEqual(result["pr"], new_pr)
            self.assertIsNone(result["ci"])

    def test_ci_does_not_consume_unresolved_push(self):
        run = self.prepare()
        with flow.writer(run.project):
            pending = "1" * 40
            run.record("push-intent", push_intent=pending)
            with patch.object(run, "pr") as lookup:
                with self.assertRaisesRegex(flow.Blocked, "^publish-reconciliation-required$"):
                    run.ci("ci.yml")
                lookup.assert_not_called()
            self.assertEqual(run.state["push_intent"], pending)


if __name__ == "__main__":
    unittest.main()
