"""Single-writer GPU lease backed by a lock-protected JSON file.

Only one heavy GPU consumer (LLM, vision, ComfyUI) may hold the lease at a
time. The lease records owner, purpose, pid, timestamp and ttl. A lease whose
process is gone or whose age exceeds the limit is treated as stale and is
replaced on the next acquire. Acquire can wait in a polling queue (--wait).
No real GPU is touched.

CLI:
  python tools\\gpu_lease.py status  [--dir DIR] [--stale-after N] [--json]
  python tools\\gpu_lease.py acquire --owner NAME --purpose TEXT [--pid N]
      [--ttl N] [--wait N] [--poll N] [--dir DIR] [--stale-after N] [--json]
  python tools\\gpu_lease.py release [--owner NAME] [--pid N] [--token T]
      [--force] [--dir DIR] [--json]
Exit: 0 ok/status/released, 1 busy or release refused, 2 input/lock error.
"""
import argparse
import ctypes
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIR = ROOT / "state" / "gpu-lease"
LEASE_FILE = "lease.json"
LOCK_FILE = "lease.lock"
DEFAULT_STALE_AFTER = 3600.0
LOCK_TIMEOUT = 5.0
LOCK_STALE_AFTER = 30.0


class GpuLeaseError(RuntimeError):
    """Input or lock error (CLI exit 2)."""


class LeaseBusyError(RuntimeError):
    """Lease is held by another live holder (CLI exit 1)."""

    def __init__(self, holder):
        self.holder = holder if isinstance(holder, dict) else {}
        super().__init__(
            "GPU busy: "
            f"owner={self.holder.get('owner')} "
            f"purpose={self.holder.get('purpose')} "
            f"pid={self.holder.get('pid')} "
            f"since={self.holder.get('acquired_at')}")


def pid_alive(pid):
    """Best-effort liveness check for a process id."""
    if type(pid) is not int or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int,
                                           ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.GetExitCodeProcess.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            # ERROR_ACCESS_DENIED means the process exists but belongs to someone else.
            return ctypes.get_last_error() == 5
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _parse_timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def stale_reason(record, stale_after=None, now=None):
    """Return why a lease record is stale, or None if it is still live."""
    if not isinstance(record, dict):
        return "invalid lease record"
    now = time.time() if now is None else now
    pid = record.get("pid")
    if type(pid) is int and pid > 0 and not pid_alive(pid):
        return f"pid {pid} is not running"
    acquired_ts = record.get("acquired_ts")
    if not isinstance(acquired_ts, (int, float)) or isinstance(acquired_ts, bool):
        acquired_ts = _parse_timestamp(record.get("acquired_at"))
    if acquired_ts is None:
        return "missing acquired timestamp"
    limits = []
    for value in (stale_after, record.get("ttl_seconds")):
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and value > 0):
            limits.append(float(value))
    if limits:
        limit = min(limits)
        age = now - float(acquired_ts)
        if age > limit:
            return f"expired after {limit:g}s (age {max(age, 0):.0f}s)"
    return None


def _validate_text(name, value, max_len=300):
    if not isinstance(value, str) or not value.strip():
        raise GpuLeaseError(f"{name} must be a non-empty string")
    value = value.strip()
    if len(value) > max_len:
        raise GpuLeaseError(f"{name} is too long (max {max_len})")
    return value


class _FileLock:
    """Short-lived cross-process lock based on atomic O_CREAT|O_EXCL."""

    def __init__(self, path, timeout=LOCK_TIMEOUT, stale_after=LOCK_STALE_AFTER):
        self.path = Path(path)
        self.timeout = timeout
        self.stale_after = stale_after
        self.token = uuid.uuid4().hex
        self.acquired = False

    def _break_stale(self):
        try:
            st = self.path.stat()
        except OSError:
            return True
        info = {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                info = raw
        except (OSError, ValueError):
            info = {}
        pid = info.get("pid")
        dead = type(pid) is int and pid > 0 and not pid_alive(pid)
        expired = (time.time() - st.st_mtime) > self.stale_after
        if dead or expired:
            try:
                self.path.unlink()
                return True
            except OSError:
                return False
        return False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + max(0.0, float(self.timeout))
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._break_stale():
                    continue
                if time.monotonic() >= deadline:
                    raise GpuLeaseError(f"lock timeout: {self.path}")
                time.sleep(0.05)
                continue
            try:
                payload = json.dumps({"pid": os.getpid(), "token": self.token,
                                       "ts": time.time()}).encode("utf-8")
                os.write(fd, payload)
            finally:
                os.close(fd)
            self.acquired = True
            return self

    def __exit__(self, *exc):
        if not self.acquired:
            return False
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("token") == self.token:
                self.path.unlink()
        except (OSError, ValueError) as exc:
            print(f"gpu_lease: release cleanup failed: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
        self.acquired = False
        return False


class GpuLease:
    def __init__(self, directory=None, stale_after=DEFAULT_STALE_AFTER,
                 lock_timeout=LOCK_TIMEOUT):
        self.dir = Path(directory) if directory is not None else DEFAULT_DIR
        self.lease_path = self.dir / LEASE_FILE
        self.lock_path = self.dir / LOCK_FILE
        self.stale_after = stale_after
        self.lock_timeout = lock_timeout

    def _lock(self):
        return _FileLock(self.lock_path, timeout=self.lock_timeout)

    def _load_lease(self):
        try:
            text = self.lease_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None, None
        except OSError as exc:
            raise GpuLeaseError(
                f"cannot read lease file {self.lease_path}: {type(exc).__name__}: {exc}")
        try:
            record = json.loads(text)
        except ValueError as exc:
            return None, f"invalid JSON: {exc}"
        if not isinstance(record, dict):
            return None, "lease record is not a JSON object"
        return record, None

    def _write_lease(self, record):
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / f".{LEASE_FILE}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, indent=1))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.lease_path)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise

    def _remove_lease(self):
        self.lease_path.unlink(missing_ok=True)

    def status(self, stale_after=None):
        effective = self.stale_after if stale_after is None else stale_after
        record, corrupt = self._load_lease()
        if corrupt is not None:
            return {"state": "stale", "lease": None,
                    "stale_reason": f"corrupt lease file: {corrupt}",
                    "path": str(self.lease_path)}
        if record is None:
            return {"state": "free", "lease": None, "stale_reason": None,
                    "path": str(self.lease_path)}
        reason = stale_reason(record, effective)
        return {"state": "stale" if reason else "busy", "lease": record,
                "stale_reason": reason, "path": str(self.lease_path)}

    def acquire(self, owner, purpose, pid=None, ttl=None, wait=0.0, poll=0.1,
                stale_after=None):
        owner = _validate_text("owner", owner)
        purpose = _validate_text("purpose", purpose)
        if pid is None:
            pid = os.getpid()
        if type(pid) is not int or pid <= 0:
            raise GpuLeaseError("pid must be a positive integer")
        if ttl is not None and (not isinstance(ttl, (int, float))
                                 or isinstance(ttl, bool) or ttl <= 0):
            raise GpuLeaseError("ttl must be a positive number")
        if (not isinstance(wait, (int, float)) or isinstance(wait, bool)
                or wait < 0):
            raise GpuLeaseError("wait must be >= 0")
        if (not isinstance(poll, (int, float)) or isinstance(poll, bool)
                or poll <= 0):
            raise GpuLeaseError("poll must be > 0")
        effective = self.stale_after if stale_after is None else stale_after
        deadline = time.monotonic() + float(wait)
        while True:
            holder = None
            with self._lock():
                record, corrupt = self._load_lease()
                replaced = None
                if corrupt is not None:
                    replaced = {"corrupt": corrupt}
                    self._remove_lease()
                elif record is not None:
                    reason = stale_reason(record, effective)
                    if reason is None:
                        holder = record
                    else:
                        replaced = record
                        self._remove_lease()
                if holder is None:
                    now = time.time()
                    lease = {
                        "owner": owner,
                        "purpose": purpose,
                        "pid": pid,
                        "token": uuid.uuid4().hex,
                        "acquired_at": datetime.fromtimestamp(
                            now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "acquired_ts": now,
                        "ttl_seconds": float(ttl) if ttl is not None else None,
                    }
                    self._write_lease(lease)
                    result = dict(lease)
                    if replaced is not None:
                        result["replaced_stale"] = replaced
                    return result
            if time.monotonic() >= deadline:
                raise LeaseBusyError(holder)
            time.sleep(min(float(poll),
                           max(0.001, deadline - time.monotonic())))

    def release(self, owner=None, pid=None, token=None, force=False):
        if not self.dir.exists():
            return {"released": False, "reason": "no active lease"}
        with self._lock():
            record, corrupt = self._load_lease()
            if corrupt is not None:
                if force:
                    self._remove_lease()
                    return {"released": True, "lease": None,
                            "removed": "corrupt"}
                return {"released": False,
                        "reason": f"corrupt lease file: {corrupt}"}
            if record is None:
                return {"released": False, "reason": "no active lease"}
            mismatches = []
            if owner is not None and record.get("owner") != owner:
                mismatches.append("owner")
            if pid is not None and record.get("pid") != pid:
                mismatches.append("pid")
            if token is not None and record.get("token") != token:
                mismatches.append("token")
            if mismatches and not force:
                return {"released": False,
                        "reason": "lease belongs to another holder",
                        "mismatch": mismatches, "lease": record}
            self._remove_lease()
            return {"released": True, "lease": record}


def _human_status(result):
    if result["state"] == "free":
        return f"free: no active lease ({result['path']})"
    lease = result.get("lease") or {}
    prefix = result["state"]
    if result.get("stale_reason"):
        prefix += f" ({result['stale_reason']})"
    return (
        f"{prefix}: owner={lease.get('owner')} purpose={lease.get('purpose')} "
        f"pid={lease.get('pid')} since={lease.get('acquired_at')} "
        f"token={lease.get('token')}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status")
    status.add_argument("--dir", default=str(DEFAULT_DIR))
    status.add_argument("--stale-after", type=float,
                         default=DEFAULT_STALE_AFTER)
    status.add_argument("--json", action="store_true")

    acquire = sub.add_parser("acquire")
    acquire.add_argument("--owner", required=True)
    acquire.add_argument("--purpose", required=True)
    acquire.add_argument("--pid", type=int)
    acquire.add_argument("--ttl", type=float)
    acquire.add_argument("--wait", type=float, default=0.0)
    acquire.add_argument("--poll", type=float, default=0.1)
    acquire.add_argument("--dir", default=str(DEFAULT_DIR))
    acquire.add_argument("--stale-after", type=float,
                          default=DEFAULT_STALE_AFTER)
    acquire.add_argument("--json", action="store_true")

    release = sub.add_parser("release")
    release.add_argument("--owner")
    release.add_argument("--pid", type=int)
    release.add_argument("--token")
    release.add_argument("--force", action="store_true")
    release.add_argument("--dir", default=str(DEFAULT_DIR))
    release.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            result = GpuLease(args.dir, stale_after=args.stale_after).status()
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(_human_status(result))
            return 0
        if args.command == "acquire":
            lease = GpuLease(args.dir, stale_after=args.stale_after)
            record = lease.acquire(
                args.owner, args.purpose, pid=args.pid, ttl=args.ttl,
                wait=args.wait, poll=args.poll)
            if args.json:
                print(json.dumps(record, ensure_ascii=False))
            else:
                stale = record.get("replaced_stale")
                if stale:
                    print(f"stale lease removed: owner={stale.get('owner')} "
                          f"pid={stale.get('pid')}")
                print(f"acquired: owner={record['owner']} "
                      f"purpose={record['purpose']} pid={record['pid']} "
                      f"token={record['token']} path={lease.lease_path}")
            return 0
        result = GpuLease(args.dir).release(
            owner=args.owner, pid=args.pid, token=args.token,
            force=args.force)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        elif result["released"]:
            print(f"released: owner={(result.get('lease') or {}).get('owner')}")
        else:
            print(f"not released: {result['reason']}")
        if result["released"] or result.get("reason") == "no active lease":
            return 0
        return 1
    except LeaseBusyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (GpuLeaseError, OSError, ValueError) as exc:
        print(f"gpu-lease failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
