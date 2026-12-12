"""Offline check of the global block list (no network; uses a throwaway DB)."""
import os
import tempfile
os.environ["TRACKER_SKIP_POLLER"] = "1"
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "blocks_test.db")
os.environ["APP_PASSWORD"] = ""
import app

app.init_db()
bad = 0


def check(ok, label):
    global bad
    bad += not ok
    print("PASS" if ok else "FAIL", label)


vintage = [{"id": 1, "label": "Vintage", "terms": ["vintage"], "exclude": [], "max_price": None}]
check(bool(app.watch_hits("[WTS] Vintage Seiko 6139", "", vintage)), "no blocks: vintage Seiko matches")
check(not app.watch_hits("[WTS] Vintage Seiko 6139", "", vintage, ["seiko"]), "block 'seiko' stops it")
check(bool(app.watch_hits("[WTS] Vintage Omega", "", vintage, ["seiko"])), "block 'seiko' leaves other posts alone")
check(not app.watch_hits("[WTS] Vintage, seller notes: Seiko box", "seiko box incl.", vintage, ["seiko"]),
      "block also checks the post body")
check(bool(app.watch_hits("[WTS] Vintage SALE, le petit cadran", "", vintage, ["=LE"])),
      "=LE block ignores lowercase/embedded")
check(not app.watch_hits("[WTS] Vintage Tudor LE", "", vintage, ["=LE"]), "=LE block hits exact LE")

cl = app.app.test_client()
r = cl.post("/api/blocks", json={"term": "-seiko"})
check(r.status_code == 200, "POST /api/blocks strips leading '-'")
r = cl.post("/api/blocks", json={"term": "seiko"})
check(r.status_code == 400, "duplicate block rejected")
r = cl.post("/api/blocks", json={"term": "  - "})
check(r.status_code == 400, "empty block rejected")
state = cl.get("/api/state").get_json()
check([b["term"] for b in state["blocks"]] == ["seiko"], "state lists the block")
r = cl.delete(f"/api/blocks/{state['blocks'][0]['id']}")
check(r.status_code == 200 and cl.get("/api/state").get_json()["blocks"] == [], "DELETE removes it")

print("ALL PASS" if not bad else f"{bad} FAIL")
raise SystemExit(bad)
