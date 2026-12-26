import subprocess
import time
import sys
import os
import urllib.request
import json
import argparse

root = os.path.dirname(os.path.abspath(__file__))

# Clean up any orphaned ports before starting.
# NOTE: psutil.net_connections() requires root on macOS (raises
# AccessDenied) and is unreliable cross-platform, so we shell out to
# lsof/netstat instead, which works unprivileged on macOS/Linux/WSL.
parser = argparse.ArgumentParser(description="Run all services for Nexus Loop")
parser.add_argument("--kit", default=os.path.join(root, "Nexus-Loop", "kit"), help="Path to the kit directory")
args = parser.parse_args()
kit_path = os.path.abspath(args.kit)

# Clean up any orphaned ports before starting
ports = [8719, 8802, 8801, 5173]
print(f"Killing existing processes on ports {ports}...")
for port in ports:
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["netstat", "-ano"], capture_output=True, text=True
            ).stdout
            pids = {
                line.split()[-1]
                for line in out.splitlines()
                if f":{port} " in line and "LISTENING" in line
            }
            for pid in pids:
                subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True)
        else:
            out = subprocess.run(
                ["lsof", "-ti", f"tcp:{port}"], capture_output=True, text=True
            ).stdout
            for pid in out.split():
                subprocess.run(["kill", "-9", pid], capture_output=True)
    except Exception as e:
        print(f"  (could not clean port {port}: {e})")
time.sleep(1)

env = os.environ.copy()
env["NEXUS_DATA_DIR"] = os.path.join(kit_path, "corpus")
env["NEXUS_CATALOG_PATH"] = os.path.join(kit_path, "catalog.json")
env["NEXUS_LABELS_PATH"] = os.path.join(kit_path, "labels", "rubric_scores.jsonl")

# The frontend proxy and the calls below expect the backend on 127.0.0.1:8801.
env["NEXUS_BACKEND_HOST"] = "127.0.0.1"
env["NEXUS_BACKEND_PORT"] = "8801"

# Talk to the local backend directly, even if HTTP_PROXY is set.
local = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Outlast the backend's own timeout for the AI/ML call.
report_timeout = float(env.get("NEXUS_AIML_TIMEOUT_S", "120")) + 60


def wait_for_backend(proc, timeout=600):
    """Poll /health until the backend answers. It only starts listening once it
    has finished loading the corpus, which takes far longer on some machines."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"backend exited with code {proc.returncode}")
        try:
            with local.open("http://127.0.0.1:8801/health", timeout=5):
                return
        except OSError:
            time.sleep(1)
    raise RuntimeError(f"backend not ready after {timeout} seconds")


def shut_down(procs):
    for proc in procs:
        if proc.poll() is not None:
            continue
        if os.name == "nt":
            # /T also ends grandchildren, such as vite under the npm shell.
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        proc.kill()


procs = []
try:
    print("[1/4] Starting Replay Service (Port 8719)...")
    p1 = subprocess.Popen([sys.executable, "replay/serve.py", "--kit", kit_path, "--ground-truth", "../../../flaggingLogic/pipeline/ground_truth.json", "--port", "8719"], 
                          cwd=os.path.join(root, "Nexus-Loop", "tools", "nexus-loop-kit"))
    procs.append(p1)
    time.sleep(2)

    print("[2/4] Starting AI/ML Service (Port 8802)...")
    p2 = subprocess.Popen([sys.executable, "run_aiml.py"], cwd=os.path.join(root, "Nexus-Loop"))
    procs.append(p2)
    time.sleep(3)

    print("[3/4] Starting Backend Server (Port 8801)...")
    p3 = subprocess.Popen([sys.executable, "run_backend.py"], cwd=os.path.join(root, "flaggingLogic"), env=env)
    procs.append(p3)

    print("Waiting for the backend to finish loading the corpus...")
    backend_ready = False
    try:
        wait_for_backend(p3)
        backend_ready = True
        if p1.poll() is not None:
            print("WARNING: the Replay service has exited; the report will lack verifications.")
        print("Calling backend to generate report and trigger Replay service...")
        req = urllib.request.Request("http://127.0.0.1:8801/report")
        with local.open(req, timeout=report_timeout) as response:
            report_data = json.loads(response.read().decode())
            out_path = os.path.join(root, "flaggingLogic", "output", "loop-report.json")
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            with open(out_path, "w") as f:
                json.dump(report_data, f, indent=2)
            print(f"Report generated successfully to {out_path}!")
    except Exception as e:
        print(f"Failed to generate report automatically: {e}")

    print("[4/4] Starting Frontend (Port 5173)...")
    # use shell=True for npm to work properly on windows
    p4 = subprocess.Popen("npm run dev", shell=True, cwd=os.path.join(root, "frontend"))
    procs.append(p4)

    if backend_ready and p3.poll() is None:
        print("\nAll services are running! Press Ctrl+C to shut everything down.")
    else:
        print("\nThe frontend started, but the backend is NOT ready. Check the errors above. "
              "Press Ctrl+C to shut everything down.")
    p4.wait()
except KeyboardInterrupt:
    print("\nShutting down all services...")
finally:
    shut_down(procs)
