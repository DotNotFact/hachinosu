import contextlib
import hashlib
import io
import json
import os
import socket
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

    def prepare(self, role="implementation"):
        run = self.run_for()
        with flow.writer(run.project):
            run.load(write=True)
            run.prepare(["src"], role)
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
            ("Get https://api.github.com: dial tcp 127.0.0.1:443: i/o timeout", "network"),
            ("dial tcp 127.0.0.1:443: connectex: No connection could be made because the "
             "target machine actively refused it.", "network"),
            ("fatal: unable to access URL: Recv failure: Connection was reset", "network"),
            ("HTTP 403: dial tcp 127.0.0.1:443: i/o timeout", "account"),
            ("Permission denied: Recv failure: Connection was reset", "filesystem-access"),
        ]:
            with self.subTest(kind=kind), patch("subprocess.run", return_value=
                    subprocess.CompletedProcess([], 1, b"", error.encode())):
                with self.assertRaisesRegex(flow.Blocked, f"^{kind}$"):
                    flow.gh(self.source, "api", "user")
        self.git("remote", "remove", "origin")
        with self.assertRaisesRegex(flow.Blocked, "^origin-missing$"):
            flow.project_plan(self.profile, "demo", 12)

    def test_delivery_unreachable_remote_reports_local_only(self):
        # A bound socket with no listener refuses Git's connection to the proxy.
        with socket.socket() as proxy:
            proxy.bind(("127.0.0.1", 0))
            env = dict(flow._git_env(), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.proxy",
                       GIT_CONFIG_VALUE_0=f"http://127.0.0.1:{proxy.getsockname()[1]}",
                       NO_PROXY="", no_proxy="")
            code = None
            for action, options in (("plan", ["--online"]), ("publish", ["--title", "demo"]),
                                    ("ci", [])):
                with self.subTest(action=action):
                    result = subprocess.run(
                        [sys.executable, "-B", str(TOOLS / "orchestrate.py"), action, "demo", "12",
                         "--profile", str(self.profile_path), "--worker", "writer", *options],
                        env=env, cwd=self.root, capture_output=True, timeout=15, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr.decode())
                    report = json.loads(result.stdout)
                    if action == "plan":
                        code = report["error"]
                        self.assertIn(code, ("network", "proxy"))
                        self.assertEqual(report, {"error": code})
                    else:
                        self.assertEqual(report, {
                            "error": code, "evidence_scope": "local-only", "remote_outcome": "unverified",
                        })
                    self.assertFalse(self.store.exists())

        self.git("remote", "remove", "origin")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(flow.main(["ci", "demo", "12", "--profile", str(self.profile_path)]), 2)
        self.assertEqual(json.loads(output.getvalue()), {"error": "origin-missing"})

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

    def dispatch_args(self, commit):
        prompt = self.root / "task.txt"
        prompt.write_text("synthetic input", encoding="utf-8")
        return ["dispatch", "demo", "12", "--profile", str(self.profile_path), "--worker", "writer",
                "--commit", commit, "--prompt-file", str(prompt), "--timeout", "10"]

    def dispatch(self, args):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = flow.main(args)
        return code, json.loads(stdout.getvalue())

    def test_dispatch_requires_reserved_supported_role_and_exact_clean_head(self):
        args = self.dispatch_args(self.sha)
        with patch.object(flow.codex_worker, "preflight") as preflight:
            self.assertEqual(self.dispatch(args), (2, {"error": "run-not-active"}))
            self.assertFalse(self.store.exists())
            self.prepare()
            self.assertEqual(self.dispatch(args), (2, {"error": "codex-read-only-role-required"}))
            run = self.run_for()
            with flow.writer(run.project):
                run.load(write=True)
                run.record("fixture", role="research")
                head = self.change(run, "feature")
            self.assertEqual(self.dispatch(args), (2, {"error": "codex-commit-mismatch"}))
            (run.path / "untracked").write_text("dirty", encoding="utf-8")
            self.assertEqual(self.dispatch(self.dispatch_args(head)), (2, {"error": "worktree-dirty"}))
            preflight.assert_not_called()

    def test_dispatch_records_private_result_without_approving_review_or_repeating(self):
        run = self.prepare("review")
        with flow.writer(run.project):
            head = self.change(run, "reviewed change")
            run.record("fixture", model="persisted-model", effort="medium")
            run.test([sys.executable, "-B", "-c", "pass"], 10)

        def finish(exe, cwd, model, effort, prompt, timeout):
            checkpoint = flow.Checkpoint(run.directory).load()["data"]
            attempt = checkpoint["dispatches"][-1]
            self.assertEqual(checkpoint["event"], "codex-dispatch-intent")
            self.assertEqual(attempt["status"], "running")
            self.assertEqual(attempt["prompt_sha256"], hashlib.sha256(prompt).hexdigest())
            self.assertEqual((exe, cwd, model, effort, timeout),
                             ("codex", run.path, "persisted-model", "medium", 10))
            self.assertIn(b"synthetic input", prompt)
            return b"PASS\n", dict(usage={"input_tokens": 9, "output_tokens": 2},
                                   reported_model=None, reported_effort=None, elapsed_ms=1)

        args = self.dispatch_args(head)
        with (patch.object(flow.codex_worker, "preflight", return_value=("codex", "0.180.0")) as preflight,
              patch.object(flow.codex_worker, "run", side_effect=finish) as execute):
            result, state = self.dispatch(args)
            self.assertEqual(result, 0)
            attempt = state["dispatches"][-1]
            self.assertEqual(attempt["status"], "completed")
            self.assertEqual(attempt["commit"], head)
            self.assertEqual(attempt["requested_model"], "persisted-model")
            self.assertIsNone(attempt["reported_model"])
            self.assertEqual(Path(attempt["response_path"]).read_bytes(), b"PASS\n")
            self.assertEqual(attempt["response_sha256"], hashlib.sha256(b"PASS\n").hexdigest())
            self.assertNotIn("review", state)
            journal = (run.directory / "journal.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("synthetic input", journal)
            self.assertNotIn("PASS", journal)
            self.assertEqual(self.dispatch(args), (2, {"error": "codex-already-dispatched"}))
            preflight.assert_called_once()
            execute.assert_called_once()
        with flow.writer(run.project):
            run.load(write=True)
            with self.assertRaisesRegex(flow.Blocked, "^test-and-review-required$"):
                run.publish("demo")

    def test_timed_out_dispatch_blocks_new_head_without_rerunning(self):
        run = self.prepare("research")
        args = self.dispatch_args(self.sha)
        error = flow.codex_worker.WorkerError("codex-timeout", uncertain=True)
        with (patch.object(flow.codex_worker, "preflight", return_value=("codex", "0.180.0")),
              patch.object(flow.codex_worker, "run", side_effect=error) as execute):
            code, state = self.dispatch(args)
            attempt = state["dispatches"][-1]
            self.assertEqual((code, attempt["status"], attempt["error"]), (1, "uncertain", "codex-timeout"))
            self.assertNotIn("response_path", attempt)
            with flow.writer(run.project):
                run.load(write=True)
                head = self.change(run, "new head")
            self.assertEqual(self.dispatch(self.dispatch_args(head)), (2, {"error": "codex-effect-uncertain"}))
            execute.assert_called_once()

    def test_process_crash_preserves_dispatch_intent_without_retry(self):
        run = self.prepare("architecture")
        args = self.dispatch_args(self.sha)
        script = ("import os, sys; sys.path.insert(0, sys.argv[1]); import orchestrate as o; "
                  "o.codex_worker.preflight = lambda cwd: ('codex', '0.180.0'); "
                  "o.codex_worker.run = lambda *args: os._exit(73); sys.exit(o.main(sys.argv[2:]))")
        child = subprocess.run([sys.executable, "-B", "-c", script, str(TOOLS), *args],
                               capture_output=True, timeout=25, check=False)
        self.assertEqual(child.returncode, 73, child.stderr.decode())
        self.assertEqual(run.load()["dispatches"][-1]["status"], "running")
        common = ["demo", "12", "--profile", str(self.profile_path), "--worker", "writer"]
        with patch.object(flow.codex_worker, "preflight") as preflight:
            self.assertEqual(self.dispatch(args), (2, {"error": "codex-effect-uncertain"}))
            self.assertEqual(self.dispatch(["release", *common]), (2, {"error": "unresolved-effect"}))
            resolve = ["resolve-dispatch", *common, "--evidence", "synthetic process exit 73"]
            self.assertEqual(self.dispatch([*resolve, "--commit", "1" * 40]),
                             (2, {"error": "no-unresolved-dispatch"}))
            code, state = self.dispatch([*resolve, "--commit", self.sha])
            self.assertEqual((code, state["dispatches"][-1]["status"]), (0, "interrupted"))
            self.assertEqual(self.dispatch(args), (2, {"error": "codex-already-dispatched"}))
            code, state = self.dispatch(["release", *common])
            self.assertEqual((code, state["released"]), (0, True))
            preflight.assert_not_called()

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

    def test_delivery_transport_failure_after_push_keeps_reconciliation(self):
        run = self.prepare()
        with flow.writer(run.project):
            head = self.change(run, "feature")
            run.test([sys.executable, "-B", "-c", "print('pass')"], 10)
            run.review("other", head, "independent report", "pass")

        git = flow.git

        def fake_push(path, *args, **kwargs):
            if args[0] == "push":
                return subprocess.CompletedProcess(args, 0, b"", b"")
            return git(path, *args, **kwargs)

        args = ["publish", "demo", "12", "--profile", str(self.profile_path),
                "--worker", "writer", "--title", "demo"]
        blocked = flow.Blocked("network", remote_unavailable=True)
        with (contextlib.redirect_stdout(io.StringIO()) as output,
              patch.object(flow, "remote_ref", side_effect=[self.sha, None, blocked]),
              patch.object(flow, "gh", side_effect=["operator", "OPEN", "[]"]) as gh,
              patch.object(flow, "git", side_effect=fake_push)):
            self.assertEqual(flow.main(args), 2)
        self.assertEqual(json.loads(output.getvalue()), {"error": "network"})
        self.assertEqual(gh.call_count, 3)
        self.assertEqual(run.load()["push_intent"], head)

    def test_delivery_preflight_checks_existing_checkpoint_for_unresolved_effects(self):
        run = self.prepare()
        state_path = run.directory / "state.json"
        journal_path = run.directory / "journal.jsonl"
        blocked = flow.Blocked("network", remote_unavailable=True)
        for action, intent in (("publish", None), ("publish", "push_intent"), ("ci", "pr_intent")):
            with self.subTest(action=action, intent=intent):
                if intent:
                    with flow.writer(run.project):
                        intents = dict(push_intent=None, pr_intent=None)
                        intents[intent] = self.sha
                        run.record("pending", **intents)
                before = (state_path.read_bytes(), journal_path.read_bytes())
                with (contextlib.redirect_stdout(io.StringIO()) as output,
                      patch.object(flow, "remote_ref", side_effect=blocked),
                      patch.object(flow, "gh") as gh):
                    self.assertEqual(flow.main([action, "demo", "12", "--profile", str(self.profile_path),
                                                "--worker", "writer", "--title", "demo"]), 2)
                expected = {"error": "network"}
                if intent is None:
                    expected.update(evidence_scope="local-only", remote_outcome="unverified")
                self.assertEqual(json.loads(output.getvalue()), expected)
                self.assertEqual((state_path.read_bytes(), journal_path.read_bytes()), before)
                gh.assert_not_called()

    def test_delivery_preflight_preserves_transport_error_for_invalid_checkpoint(self):
        run = self.run_for()
        run.directory.mkdir(parents=True)
        state = run.directory / "state.json"
        blocked = flow.Blocked("network", remote_unavailable=True)
        for checkpoint in (None, "{}", "unreadable"):
            with self.subTest(checkpoint=checkpoint):
                if checkpoint is not None:
                    state.write_text(checkpoint, encoding="utf-8")
                with (contextlib.redirect_stdout(io.StringIO()) as output,
                      patch.object(flow, "remote_ref", side_effect=blocked)):
                    self.assertEqual(flow.main(["ci", "demo", "12", "--profile", str(self.profile_path)]), 2)
                self.assertEqual(json.loads(output.getvalue()), {"error": "network"})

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
