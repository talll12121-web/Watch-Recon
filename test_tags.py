"""Offline check of the title-tag filter (no network; does not import/start the app)."""
import re
src = open("app.py").read()
ns = {"re": re}
for name in ("TAG_RE", "TAG_SPLIT_RE"):
    exec(next(l for l in src.splitlines() if l.startswith(name + " =")), ns)
exec(src[src.index("def tags_of"):src.index("def price_of")], ns)
REQUIRE = ["WTS", "WTT"]
ok = lambda t: any(x in ns["tags_of"](t) for x in REQUIRE)
cases = {"[WTS/WTT] $435!! Seiko Speedtimer SSC813": True, "[WTS] Rolex Submariner 16610": True,
         "[WTB] Submariner": False, "[wts/wtt] Speedmaster": True, "[WTT/WTS] Omega": True,
         "[WTS / WTT] Tudor": True, "[WTS-WTT] Seiko": True, "[wts] lower": True, "[WTT] trade": True,
         "[META] rules": False, "[PSA] scam": False, "No tag Submariner": False,
         "[WTB] [Request] Speedy": False, "[WTS] 2x Seiko [Price drop]": True}
bad = 0
for t, want in cases.items():
    got = ok(t); bad += got != want
    print("PASS" if got == want else "FAIL", got, ns["tags_of"](t), t)
print("ALL PASS" if not bad else f"{bad} FAIL"); raise SystemExit(bad)
