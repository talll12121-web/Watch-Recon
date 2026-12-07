"""Offline check of the =WORD exact-case, whole-word watch syntax (no network)."""
import os
os.environ["TRACKER_SKIP_POLLER"] = "1"
import app

cases = [
    ("=LE", "[WTS] Tudor Black Bay LE 2024", True),
    ("=LE", "[WTS] Big SALE on this Rolex", False),            # wrong case, not a standalone word
    ("=LE", "[WTS] Something for sale, cable included", False), # lowercase substring only
    ("=LE", "[WTS] le petit omega", False),                     # lowercase 'le'
    ("=LE", "[WTS] LE", True),                                  # exact standalone match
    ("=LE", "[WTS] 116610LE no space ref", False),              # glued to digits, not a whole word
    ("le", "[WTS] Big SALE on this Rolex", True),                # no '=' -> old case-insensitive substring behavior
]
bad = 0
for term, title, want in cases:
    got = app._term_matches(term, title.lower(), title)
    ok = got == want
    bad += not ok
    print("PASS" if ok else "FAIL", got, repr(term), "->", title)

# watch_hits integration: =LE as a positive term
watches = [{"id": 1, "label": "LE", "terms": ["=LE"], "exclude": [], "max_price": None}]
hit = bool(app.watch_hits("[WTS] Tudor Black Bay LE 2024", "", watches))
miss = bool(app.watch_hits("[WTS] Big SALE on this Rolex", "", watches))
for ok, label in ((hit, "watch_hits matches exact LE"), (not miss, "watch_hits rejects SALE false-positive")):
    bad += not ok
    print("PASS" if ok else "FAIL", label)

# watch_hits integration: =LE as an exclusion
excl_watches = [{"id": 2, "label": "Sub", "terms": ["submariner"], "exclude": ["=LE"], "max_price": None}]
excluded = bool(app.watch_hits("[WTS] Submariner LE special", "", excl_watches))
kept = bool(app.watch_hits("[WTS] Submariner 16610", "", excl_watches))
for ok, label in ((not excluded, "-=LE excludes a title containing exact LE"),
                   (kept, "-=LE still matches a title without LE")):
    bad += not ok
    print("PASS" if ok else "FAIL", label)

print("ALL PASS" if not bad else f"{bad} FAIL")
raise SystemExit(bad)
