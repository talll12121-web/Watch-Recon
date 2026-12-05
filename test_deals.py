"""Offline tests for price-model matching, price parsing, and robust medians.

Does not import/start the Flask app or touch the network.
"""
import re
import sys
from pathlib import Path

src = Path(__file__).resolve().parent.joinpath("app.py").read_text()

# Pull the pure price helpers (no Flask / DB / network).
start = src.index("SELL_RE = re.compile")
end = src.index("def market_price(")
ns = {"re": re, "html": __import__("html")}
# listing_price references no extra globals besides the regexes defined in this block.
exec(src[start:end], ns)

match = ns["match_price_models"]
price = ns["listing_price"]
robust = ns["robust_market_price"]
# Temporarily override min sample by passing min_n.

def expect(title, body, want, label):
    got = match(title, body)
    ok = got == want
    print(("PASS" if ok else "FAIL"), label)
    if not ok:
        print("  title:", title)
        print("  got:  ", got, "want:", want)
    return ok


def expect_price(title, body, flair, want, label):
    got = price(title, body, flair)
    ok = got == want
    print(("PASS" if ok else "FAIL"), label)
    if not ok:
        print("  got:", got, "want:", want)
    return ok


bad = 0

# ---- 16610 vs 16600 / 116610 ----
cases = [
    ("[WTS] Rolex Submariner 16610 - $8,500", "", ["submariner_16610"], "16610 basic"),
    ("[WTS] Rolex Submariner Date 16610 black bezel $7999", "", ["submariner_16610"], "16610 date"),
    ("[WTS] 16610LN Submariner", "", ["submariner_16610"], "16610LN is still 16610 (not 116610)"),
    ("[WTS] Rolex Submariner 16610LV Kermit full set $12,000", "", ["submariner_16610lv"], "16610LV Kermit"),
    ("[WTS] Rolex 16610 Kermit", "", ["submariner_16610lv"], "16610 + Kermit word"),
    ("[WTS] 1996 Rolex Sea-Dweller Ref. 16600 | Tritium Dial | Full Set", "", [], "16600 Sea-Dweller is not 16610"),
    ("[WTS] Rolex Sea-Dweller 16600 — T-Serial (1996/1997) $9,800", "", [], "16600 again"),
    ("[WTS] Rolex Submariner 116610LN $10,500", "", ["submariner_116610ln"], "116610LN must not also match 16610"),
    ("[WTS] Rolex Submariner 116610 $10,500", "", ["submariner_116610ln"], "bare 116610 is LN bucket, not 16610"),
    ("[WTS] Rolex Submariner 116610LV Hulk $18,000", "", ["submariner_116610lv"], "116610LV must not match 16610"),
    ("[WTS] Rolex 126610LN Submariner 41mm", "", [], "126610 is not 116610 or 16610"),
    ("[WTS] Rolex Submariner 14060", "", [], "14060 no-date is not 16610"),
    ("[WTS] Rolex Submariner 16613LB Bluesy $11,000", "", [], "16613 is not 16610"),
]

# ---- 116610 LN vs LV ----
cases += [
    ("[WTS] Rolex Submariner Date 41 wait no 116610LN", "", ["submariner_116610ln"], "116610LN explicit"),
    ("[WTS] Submariner 116610 LN ceramic $11,200", "", ["submariner_116610ln"], "116610 LN spaced"),
    ("[WTS] Rolex 116610LV", "", ["submariner_116610lv"], "116610LV explicit"),
    ("[WTS] Rolex Submariner 116610 Hulk full kit", "", ["submariner_116610lv"], "116610 + Hulk"),
    ("[WTS] Hulk 116610 green bezel", "", ["submariner_116610lv"], "Hulk before ref"),
    ("[WTS] Rolex 116610-LV", "", ["submariner_116610lv"], "116610-LV dashed"),
    ("[WTS] 116610LN and 116610LV both available", "", [], "combo LN+LV listing is left unmatched"),
    ("[WTS] ref 116610lv $19k", "", ["submariner_116610lv"], "lowercase compact lv"),
]

# ---- Speedmaster Moonwatch vs other Speedmasters ----
cases += [
    ("[WTS] Omega Speedmaster Professional 3570.50 $6,200", "", ["speedmaster_moonwatch"], "3570.50"),
    ("[WTS] Omega Speedmaster 3570.50.00 hesalite", "", ["speedmaster_moonwatch"], "3570.50.00"),
    ("[WTS] Speedmaster Professional 357250 sapphire", "", ["speedmaster_moonwatch"], "3572.50 compact"),
    ("[WTS] Omega Speedmaster Professional 311.30.42.30.01.005", "", ["speedmaster_moonwatch"], "311.30.42.30.01.005"),
    ("[WTS] Moonwatch 311-30-42-30-01-006 sapphire sandwich", "", ["speedmaster_moonwatch"], "311 dashed .006"),
    ("[WTS] Omega 310.30.42.50.01.001 Speedmaster Professional", "", ["speedmaster_moonwatch"], "310.30.42.50.01.001"),
    ("[WTS] Omega Speedmaster 310.30.42.50.01.002", "", ["speedmaster_moonwatch"], "310.30.42.50.01.002"),
    ("[WTS] 31130423001005 Speedmaster", "", ["speedmaster_moonwatch"], "311 compact no dots"),
    ("[WTS] Omega Speedmaster Professional Moonwatch 42mm cal 1861 hesalite $5800",
     "", ["speedmaster_moonwatch"], "text fallback professional+42mm+1861"),
    ("[WTS] 2024 Omega Speedmaster Racing 40mm Blue Dial | Ref. 326.30.40.50.03.001 | Full Set",
     "", [], "Racing must not match Moonwatch"),
    ("[WTS] Omega Speedmaster Reduced II Ref. 3539.50.00 39mm | $3700",
     "", [], "Reduced must not match Moonwatch"),
    ("[WTS] Omega Speedmaster Racing Co-Axial Reverse Panda – 3800 + Shipping",
     "", [], "Racing name, no moonwatch ref"),
    ("[WTS] Omega Speedmaster Broad Arrow 42mm", "", [], "Broad Arrow excluded"),
    ("[WTS] Omega Speedmaster Dark Side of the Moon", "", [], "DSOTM excluded"),
    ("[WTS] Omega Speedmaster Professional Snoopy award 50th", "", [], "Snoopy excluded even if Professional"),
    ("[WTS] 1996 Rolex Sea-Dweller 16600 and also an Omega Speedmaster Racing",
     "", [], "neither 16600 nor Racing"),
    ("[WTS] Vintage Omega Speedmaster Professional 145.022", "", [], "vintage 145.022 not in modern bucket"),
    ("[WTS] Omega Speedmaster '57 39mm", "", [], "Speedmaster 57 excluded"),
    ("[WTS] Omega Seamaster 300", "", [], "Seamaster is not a Speedmaster"),
    ("[WTS] Omega Speedmaster", "", [], "bare Speedmaster, no pro/moonwatch/ref — unmatched"),
]

for title, body, want, label in cases:
    if not expect(title, body, want, label):
        bad += 1

# Body-only ref (title generic)
if not expect("[WTS] Omega for sale $6000", "This is a Speedmaster Professional 3570.50.00 full set",
              ["speedmaster_moonwatch"], "Moonwatch ref in body only"):
    bad += 1

# ---- price parsing ----
price_cases = [
    ("[WTS] Rolex Submariner 16610 - $8,500", "", None, 8500.0, "title exact price"),
    ("[WTS] Rolex 16610 $8,500 shipped, $50 shipping already included", "", None, 8500.0, "ignore $50 when no flair, take max"),
    ("[WTS] Rolex 16610", "", "$7000-$9999", 8499.5, "flair midpoint when no title price"),
    ("[WTS] Rolex 16610 - $8,200", "", "$7000-$9999", 8200.0, "title price corroborated by flair"),
    ("[WTS] Rolex 16610, $50 shipping", "", "$7000-$9999", 8499.5, "$50 rejected against flair, use midpoint"),
    ("[WTB] I pay $100", "", None, None, "too-small amount dropped"),
]
for title, body, flair, want, label in price_cases:
    if not expect_price(title, body, flair, want, label):
        bad += 1

# ---- robust median ----
# 5 values around 8k + one $800 typo → typo dropped, median of the rest
r = robust([8000, 8100, 7900, 8200, 8000, 800], min_n=5)
ok = r and r["median"] == 8000 and r["n"] == 5 and r["trimmed"] == 1
print("PASS" if ok else "FAIL", "outlier 0.5x–2.0x trim", r)
bad += not ok

# fewer than 5 → None
r = robust([8000, 8100, 7900, 8200], min_n=5)
ok = r is None
print("PASS" if ok else "FAIL", "below min sample is None", r)
bad += not ok

# even number median
r = robust([8000, 9000, 8000, 9000, 8500, 8500], min_n=5)
ok = r and r["median"] == 8500
print("PASS" if ok else "FAIL", "even count median", r)
bad += not ok

print("ALL PASS" if not bad else f"{bad} FAIL")
raise SystemExit(bad)
