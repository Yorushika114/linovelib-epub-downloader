"""Isolated worker for bridge lifecycle tests; never accesses the network."""
import json
import os
import sys
import threading
import time
from pathlib import Path

mode = sys.argv[1]
plan_root = os.environ.get("BRIDGE_CATALOG_PLAN")
if plan_root and mode in ("--catalog", "--comic-catalog", "--resolve", "--resolve-comic"):
    root = Path(plan_root)
    key = mode.lstrip("-") + "-" + sys.argv[2]
    if list(root.glob(key + "-*.json")):
        index = 0
        while True:
            prefix = root / f"{key}-{index}"
            try:
                with Path(str(prefix) + ".claimed").open("x"):
                    pass
                break
            except FileExistsError:
                index += 1
        plan = json.loads(Path(str(prefix) + ".json").read_text(encoding="utf-8"))
        Path(str(prefix) + ".started").touch()
        deadline = time.monotonic() + 8
        while not Path(str(prefix) + ".release").exists():
            if time.monotonic() > deadline:
                sys.exit(8)
            time.sleep(0.02)
        error = plan.get("error", False)
        kind = ("search_error" if "resolve" in mode else "catalog_error") if error else ("search_hit" if "resolve" in mode else "volume")
        print(json.dumps({"kind": kind, "id": "61", "index": 1, "chapters": 1,
                          "title": plan["title"], "message": plan["title"], "exact": True}), flush=True)
        sys.exit(3 if error else 0)

if mode in ("--resolve", "--resolve-comic"):
    query = sys.argv[2]
    if query in ("hits", "partial-crash"):
        print(json.dumps({"kind": "search_hit", "id": "42", "title": "Fixture", "exact": True}), flush=True)
    if query in ("explicit", "explicit-zero"):
        print(json.dumps({"kind": "search_error", "message": "EXPLICIT_SEARCH_FAILURE"}), flush=True)
        sys.exit(3 if query == "explicit" else 0)
    if query in ("empty", "hits"):
        print(json.dumps({"kind": "search_done"}), flush=True)
        sys.exit(0)
    sys.stderr.write("SEARCH_FATAL_TEST_ERROR\n")
    sys.exit(7)
if mode in ("--catalog", "--comic-catalog"):
    if sys.argv[2] == "41":
        print(json.dumps({"kind": "volume", "index": 1, "title": "Previous book", "chapters": 2}), flush=True)
        print(json.dumps({"kind": "catalog_done", "total": 1}), flush=True)
        sys.exit(0)
    print(json.dumps({"kind": "catalog_error", "message": "CATALOG_TEST_FAILURE"}), flush=True)
    sys.exit(1)

if mode == "--comic" and sys.argv[2] == "9001":
    print('@@LINOVELIB_EVENT@@' + json.dumps({"kind": "worker_failed", "message": "FIXTURE_INCOMPLETE: 缺失 1 章"}), flush=True)
    sys.exit(1)

if "--out" in sys.argv:
    print("OUTPUT_PATH " + json.dumps(sys.argv[sys.argv.index("--out") + 1]), flush=True)

# Keep a broken regression from leaving workers alive indefinitely.
timer = threading.Timer(12, lambda: os._exit(9))
timer.daemon = True
timer.start()
print(f"READY {os.getpid()}", flush=True)
for line in sys.stdin:
    if line.strip() == "cancel":
        print('@@LINOVELIB_EVENT@@' + json.dumps({"kind": "cancelled", "message": "FIXTURE_CANCELLED"}), flush=True)
        break
