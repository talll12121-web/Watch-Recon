"""Offline tests for quoted-phrase query parsing.

Does not import/start the Flask app or touch the network.
"""
import re
from pathlib import Path

src = Path(__file__).resolve().parent.joinpath("app.py").read_text()
start = src.index("def parse_watch_query")
end = src.index("def watch_hits")
ns = {"re": re}
exec(src[start:end], ns)
parse = ns["parse_watch_query"]


def expect(raw, terms, exclude=None, max_price=None, label=None):
    got = parse(raw)
    want_ex = exclude or []
    ok = got["terms"] == terms and got["exclude"] == want_ex and got["max_price"] == max_price
    print("PASS" if ok else "FAIL", label or raw)
    if not ok:
        print("  raw: ", raw)
        print("  got: ", got)
        print("  want:", {"terms": terms, "exclude": want_ex, "max_price": max_price})
    return ok


bad = 0

# The motivating example
if not expect('"jump hour" -quartz <3k', ["jump hour"], ["quartz"], 3000.0,
              'quoted phrase + exclusion + budget'):
    bad += 1

# Unquoted words stay split (old behavior)
if not expect("jump hour", ["jump", "hour"], label="unquoted words split"):
    bad += 1
if not expect("submariner 16610", ["submariner", "16610"], label="unquoted ref"):
    bad += 1
if not expect("submariner -date", ["submariner"], ["date"], label="unquoted exclusion"):
    bad += 1
if not expect("submariner 16610 <9k", ["submariner", "16610"], max_price=9000.0,
              label="unquoted + <9k budget"):
    bad += 1
if not expect("submariner <9000", ["submariner"], max_price=9000.0, label="<9000 budget"):
    bad += 1
if not expect("submariner <$3,000", ["submariner"], max_price=3000.0, label="<$3,000 budget"):
    bad += 1
if not expect("foo <9K", ["foo"], max_price=9000.0, label="<9K case-insensitive"):
    bad += 1

# Quoted exclusions
if not expect('-"pvd coated"', [], ["pvd coated"], label="quoted exclusion"):
    bad += 1
if not expect('"jump hour" -"pvd coated" <3k', ["jump hour"], ["pvd coated"], 3000.0,
              label="phrase + quoted exclusion + budget"):
    bad += 1

# Curly quotes
if not expect("\u201cjump hour\u201d", ["jump hour"], label="curly double quotes"):
    bad += 1
if not expect("\u201cjump hour\"", ["jump hour"], label="mixed curly open + straight close"):
    bad += 1
if not expect("\"jump hour\u201d", ["jump hour"], label="mixed straight open + curly close"):
    bad += 1

# Mixing phrase and loose words
if not expect('"jump hour" vintage', ["jump hour", "vintage"], label="phrase then unquoted word"):
    bad += 1
if not expect('omega "jump hour"', ["omega", "jump hour"], label="unquoted word then phrase"):
    bad += 1
if not expect('"foo bar" "baz qux"', ["foo bar", "baz qux"], label="two phrases"):
    bad += 1

# Whitespace and empties
if not expect('  "  jump hour  "  ', ["jump hour"], label="trim inside and around quotes"):
    bad += 1
if not expect('foo "" bar', ["foo", "bar"], label="empty quotes ignored"):
    bad += 1
if not expect("", [], label="empty string"):
    bad += 1
if not expect("   ", [], label="whitespace only"):
    bad += 1

# Unclosed quote takes the rest of the query as the phrase
if not expect('"jump hour leftover', ["jump hour leftover"], label="unclosed quote"):
    bad += 1

# Lone minus stays a term (old behavior: length-1 '-' is not an exclusion)
if not expect("-", ["-"], label="lone minus is a term"):
    bad += 1

# Last budget wins
if not expect("foo <2k <5k", ["foo"], max_price=5000.0, label="last budget wins"):
    bad += 1

# Budget is not treated as a term
if not expect("<9k", [], max_price=9000.0, label="budget-only query"):
    bad += 1

# Single quotes are not phrase delimiters (don't break men's, 116610's, etc.)
if not expect("men's dress", ["men's", "dress"], label="apostrophe / single quote untouched"):
    bad += 1

# Zero / invalid budgets ignored
if not expect("foo <0", ["foo"], label="zero budget ignored"):
    bad += 1

print("ALL PASS" if not bad else f"{bad} FAIL")
raise SystemExit(bad)
