"""Offline check of the active scanner's matching logic (no network; does not fetch any site)."""
import os
os.environ["TRACKER_SKIP_POLLER"] = "1"
import app

cases = [
    (["speedmaster", "311.30.42.30.01.005"], [], None,
     {"title": "OMEGA Speedmaster 311.30.42.30.01.005 Moonwatch Professional", "price_val": 6200.0}, True),
    (["speedmaster", "311.30.42.30.01.005"], [], None,
     {"title": "OMEGA Speedmaster Racing 326.30.40.50.01.001", "price_val": 4000.0}, False),
    (["submariner", "16610"], ["date"], None,
     # substring exclude, consistent with the main watch matcher: "no date" still contains
     # "date", so it's correctly excluded too (same tradeoff as the existing -date watches).
     {"title": "Rolex Submariner 16610 no date", "price_val": 9000.0}, False),
    (["submariner", "16610"], ["date"], None,
     {"title": "Rolex Submariner Date 16610", "price_val": 9000.0}, False),
    (["submariner", "16610"], [], 9000,
     {"title": "Rolex Submariner 16610", "price_val": 9500.0}, False),
    (["submariner", "16610"], [], 9000,
     {"title": "Rolex Submariner 16610", "price_val": 8800.0}, True),
    (["submariner", "16610"], [], 9000,
     {"title": "Rolex Submariner 16610", "price_val": None}, True),  # no price -> don't drop
]

bad = 0
for terms, exclude, max_price, hit, want in cases:
    got = app._scan_match(terms, exclude, max_price, hit)
    ok = got == want
    bad += not ok
    print("PASS" if ok else "FAIL", got, hit["title"])

# price text -> numeric parsing
price_cases = {"$6,200": 6200.0, "$6,200.50": 6200.5, "€8.500": 8500.0, "€8.500,00": 8500.0,
               "€8,500.00": 8500.0, "": None, "Free": None}
for text, want in price_cases.items():
    got = app._scan_price_val(text)
    ok = got == want
    bad += not ok
    print("PASS" if ok else "FAIL", got, repr(text))

print("ALL PASS" if not bad else f"{bad} FAIL")
raise SystemExit(bad)
