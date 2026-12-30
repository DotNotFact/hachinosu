import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "gpu_lease.py"
sys.path.insert(0, str(ROOT / "tools"))
import gpu_lease


class GpuLeaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name) / "gpu"

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), *args],
            capture_output=True, text=True, encoding="utf-8", check=False)

    def test_acquire_status_release(self):
        lease = gpu_lease.GpuLease(self.dir)
        self.assertEqual(lease.status()["state"], "free")
        record = lease.acquire("llm", "chat", pid=os.getpid())
        self.assertEqual(record["owner"], "llm")
        self.assertEqual(record["purpose"], "chat")
        self.assertEqual(record["pid"], os.getpid())
        self.assertTrue(record["token"])
        self.assertTrue(lease.lease_path.is_file())
        self.assertFalse(lease.lock_path.exists())
        status = lease.status()
        self.assertEqual(status["state"], "busy")
        self.assertEqual(status["lease"]["owner"], "llm")
        released = lease.release()
        self.assertTrue(released["released"])
        self.assertEqual(lease.status()["state"], "free")
        self.assertFalse(lease.lease_path.exists())

    def test_second_acquire_is_blocked(self):
        first = gpu_lease.GpuLease(self.dir)
        second = gpu_lease.GpuLease(self.dir)
        held = first.acquire("llm", "ответы", pid=os.getpid())
        with self.assertRaises(gpu_lease.LeaseBusyError) as ctx:
            second.acquire("vision", "скрин", pid=os.getpid())
        self.assertEqual(ctx.exception.holder["owner"], "llm")
        self.assertEqual(first.status()["lease"]["token"], held["token"])
        with self.assertRaises(gpu_lease.LeaseBusyError):
            second.acquire("vision", "скрин", pid=os.getpid(),
                            wait=0.2, poll=0.05)

    def test_pid_alive_detects_current_and_dead(self):
        self.assertTrue(gpu_lease.pid_alive(os.getpid()))
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        self.assertFalse(gpu_lease.pid_alive(dead.pid))

    def test_stale_lock_by_dead_pid_is_replaced(self):
        first = gpu_lease.GpuLease(self.dir)
        first.acquire("llm", "old", pid=os.getpid())
        record = json.loads(first.lease_path.read_text(encoding="utf-8"))
        record["pid"] = 999999999
        first.lease_path.write_text(json.dumps(record, ensure_ascii=False),
                                     encoding="utf-8")
        with mock.patch.object(gpu_lease, "pid_alive", return_value=False):
            self.assertEqual(first.status()["state"], "stale")
            second = gpu_lease.GpuLease(self.dir)
            acquired = second.acquire("vision", "new", pid=os.getpid())
        self.assertEqual(acquired["owner"], "vision")
        self.assertEqual(acquired["replaced_stale"]["owner"], "llm")
        self.assertEqual(second.status()["state"], "busy")
        self.assertEqual(second.status()["lease"]["owner"], "vision")

    def test_stale_lock_by_age_is_replaced(self):
        lease = gpu_lease.GpuLease(self.dir, stale_after=60)
        lease.acquire("comfyui", "render", pid=os.getpid(), ttl=60)
        record = json.loads(lease.lease_path.read_text(encoding="utf-8"))
        record["acquired_ts"] = time.time() - 3600
        lease.lease_path.write_text(json.dumps(record, ensure_ascii=False),
                                     encoding="utf-8")
        status = lease.status()
        self.assertEqual(status["state"], "stale")
        self.assertIn("expired", status["stale_reason"])
        acquired = lease.acquire("llm", "new", pid=os.getpid())
        self.assertEqual(acquired["owner"], "llm")
        self.assertEqual(acquired["replaced_stale"]["owner"], "comfyui")
        self.assertEqual(lease.status()["state"], "busy")

    def test_release_checks_owner_and_force(self):
        lease = gpu_lease.GpuLease(self.dir)
        lease.acquire("llm", "chat", pid=os.getpid())
        refused = lease.release(owner="vision")
        self.assertFalse(refused["released"])
        self.assertIn("owner", refused["mismatch"])
        self.assertEqual(lease.status()["state"], "busy")
        self.assertTrue(lease.release(owner="llm")["released"])
        self.assertEqual(lease.release()["reason"], "no active lease")
        lease.acquire("llm", "chat", pid=os.getpid())
        self.assertTrue(lease.release(owner="other", force=True)["released"])

    def test_corrupt_lease_is_replaced(self):
        lease = gpu_lease.GpuLease(self.dir)
        lease.dir.mkdir(parents=True, exist_ok=True)
        lease.lease_path.write_text("{not json", encoding="utf-8")
        status = lease.status()
        self.assertEqual(status["state"], "stale")
        self.assertIn("corrupt", status["stale_reason"])
        record = lease.acquire("llm", "chat", pid=os.getpid())
        self.assertEqual(record["owner"], "llm")
        self.assertIn("corrupt", record["replaced_stale"])

    def test_wait_acquires_after_release(self):
        first = gpu_lease.GpuLease(self.dir)
        second = gpu_lease.GpuLease(self.dir)
        first.acquire("llm", "first", pid=os.getpid())
        seen = []

        def release_later():
            time.sleep(0.3)
            seen.append(first.release(owner="llm"))

        worker = threading.Thread(target=release_later)
        worker.start()
        try:
            record = second.acquire("vision", "second", pid=os.getpid(),
                                     wait=5.0, poll=0.05)
        finally:
            worker.join(timeout=5)
        self.assertEqual(record["owner"], "vision")
        self.assertTrue(seen and seen[0]["released"])
        self.assertTrue(second.release(owner="vision")["released"])

    def test_cli_acquire_busy_status_release(self):
        first = self.run_cli(
            "acquire", "--dir", str(self.dir), "--owner", "llm",
            "--purpose", "chat", "--pid", str(os.getpid()), "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        record = json.loads(first.stdout)
        self.assertEqual(record["owner"], "llm")
        busy = self.run_cli(
            "acquire", "--dir", str(self.dir), "--owner", "vision",
            "--purpose", "img", "--pid", str(os.getpid()))
        self.assertEqual(busy.returncode, 1)
        self.assertIn("llm", busy.stderr)
        status = self.run_cli("status", "--dir", str(self.dir), "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["state"], "busy")
        released = self.run_cli(
            "release", "--dir", str(self.dir), "--owner", "llm", "--json")
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertTrue(json.loads(released.stdout)["released"])
        free = self.run_cli("status", "--dir", str(self.dir), "--json")
        self.assertEqual(json.loads(free.stdout)["state"], "free")
        no_lease = self.run_cli("release", "--dir", str(self.dir))
        self.assertEqual(no_lease.returncode, 0)
        self.assertIn("no active lease", no_lease.stdout)
        bad = self.run_cli(
            "acquire", "--dir", str(self.dir), "--owner", "llm",
            "--purpose", "chat", "--ttl", "0")
        self.assertEqual(bad.returncode, 2)

    def test_cli_stale_lock_taken_over(self):
        lease = gpu_lease.GpuLease(self.dir)
        lease.acquire("llm", "old", pid=os.getpid(), ttl=60)
        record = json.loads(lease.lease_path.read_text(encoding="utf-8"))
        record["acquired_ts"] = time.time() - 3600
        lease.lease_path.write_text(json.dumps(record, ensure_ascii=False),
                                     encoding="utf-8")
        proc = self.run_cli(
            "acquire", "--dir", str(self.dir), "--stale-after", "60",
            "--owner", "vision", "--purpose", "new",
            "--pid", str(os.getpid()), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["owner"], "vision")
        self.assertEqual(result["replaced_stale"]["owner"], "llm")


if __name__ == "__main__":
    unittest.main()
