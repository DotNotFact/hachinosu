"""Run real doctor probes using a synthetic checkout and an empty bare remote."""

import argparse
import errno
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile


DOCTOR = Path(__file__).resolve().parents[1] / "tools" / "orchestrate.py"
REPO = "DotNotFact/hachinosu"
URL = f"https://github.com/{REPO}.git"
NO_ROUTE_IP = "192.0.2.1"
MARKER = "synthetic-h02-private-marker.invalid"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def check_namespace(runner_namespace):
    require(os.readlink("/proc/self/ns/net") != runner_namespace,
            "Network namespace matches the runner")
    require({name for _, name in socket.if_nameindex()} == {"lo"},
            "Isolated namespace contains a non-loopback interface")
    with socket.socket() as connection:
        connection.settimeout(2)
        require(connection.connect_ex((NO_ROUTE_IP, 443)) == errno.ENETUNREACH,
                "Isolated namespace has an unexpected IPv4 route")


def smoke(root, offline_network):
    home = root / "home"
    home.mkdir()
    # Allowlist the subprocess environment. Git and gh never read the runner's configuration.
    env = {key: os.environ[key] for key in ("PATH", "SystemRoot") if key in os.environ}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home), XDG_CACHE_HOME=str(home),
               GH_CONFIG_DIR=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1",
               GH_NO_EXTENSION_UPDATE_NOTIFIER="1", LC_ALL="C")

    def run(*argv, expected=0):
        result = subprocess.run(argv, cwd=root, env=env, capture_output=True, timeout=40)
        require(result.returncode == expected, f"Unexpected {Path(argv[0]).name} exit: {result.returncode}")
        return result

    def doctor(*options):
        result = run(sys.executable, "-B", str(DOCTOR), "doctor", "synthetic", "58",
                     "--profile", str(profile), *options)
        require(MARKER.encode() not in result.stdout + result.stderr and not result.stderr,
                "Doctor emitted raw diagnostic details")
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise RuntimeError("Doctor did not emit JSON") from None

    source = root / "source"
    bare = root / "empty.git"
    profile = root / "profile.json"
    run("git", "init", "-b", "main", str(source))
    run("git", "-C", str(source), "-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "synthetic")
    run("git", "init", "--bare", "-b", "main", str(bare))
    run("git", "-C", str(source), "remote", "add", "origin", str(bare))
    missing_main = run("git", "-C", str(source), "ls-remote", "--exit-code", "origin",
                       "refs/heads/main", expected=2)
    require(not missing_main.stdout, "Empty bare origin advertised main")

    with socket.socket() as closed_port:
        closed_port.bind(("127.0.0.1", 0))
        port = closed_port.getsockname()[1]
        profile.write_text(json.dumps({"synthetic": dict(
            canonical=str(source), active=str(source), mode="write", repo=REPO,
            local_model_port=port, store=str(root / "runs"),
        )}), encoding="utf-8")
        require(doctor()["origin"] == {"error": "origin-mismatch"},
                "Doctor accepted a local origin as GitHub")
        run("git", "-C", str(source), "remote", "remove", "origin")
        report = doctor()
        require(report["origin"] == {"error": "origin-missing"}, "Missing origin was not distinguished")
        require(report["local_model_port"] == {"error": "local-port-unavailable"},
                "Closed loopback port was not distinguished")

        if offline_network:
            run("git", "-C", str(source), "remote", "add", "origin", URL)
            # Seed libcurl's DNS cache so the network error tests the kernel route, not DNS.
            # The second cache entry puts a synthetic marker in actual Git stderr.
            env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="http.curloptResolve",
                       GIT_CONFIG_VALUE_0=f"github.com:443:{NO_ROUTE_IP}",
                       GIT_CONFIG_KEY_1="http.curloptResolve",
                       GIT_CONFIG_VALUE_1=f"{MARKER}:443:{NO_ROUTE_IP}", GIT_TRACE_CURL="1")
            raw_git = run("git", "-C", str(source), "ls-remote", "--exit-code", URL,
                          "refs/heads/main", expected=128)
            require(MARKER.encode() in raw_git.stderr and b"failed to connect" in raw_git.stderr.lower(),
                    "Git did not emit the expected real transport error and trace marker")
            report = doctor("--online")
            require(report["upstream"] == {"error": "network"}, "Upstream network error was not distinguished")
            require(report["local_model_port"] == {"error": "local-port-unavailable"},
                    "Closed loopback port was not distinguished alongside an upstream failure")
            print("GitHub upstream: network; raw Git trace marker absent from doctor output")

    require(not (root / "runs").exists(), "Doctor created orchestration state")
    print("Empty bare origin: no main (Git exit 2); missing origin: origin-missing; loopback: local-port-unavailable")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner-namespace", help="Network namespace of the runner outside unshare")
    args = parser.parse_args()
    if args.runner_namespace:
        check_namespace(args.runner_namespace)
    with tempfile.TemporaryDirectory() as directory:
        smoke(Path(directory).resolve(), offline_network=bool(args.runner_namespace))
