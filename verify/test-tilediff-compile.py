#!/usr/bin/env python3
"""Self-asserting test for the builder -> SQL compilers in tilediff.py.

    python3 verify/test-tilediff-compile.py

Needs no live target: the source lookup is stubbed. Covers the three ways the compiled query
can quietly stop being the query the live tile runs:

  * `last_value` must rank on the source's own timestamp column, not a literal `Timestamp`;
  * a tile-level `where` on a chart type that forbids one must be reported, never ANDed in;
  * the row-cap check must recognise an aliased time bucket however it is written.

Exits non-zero on failure.
"""
import importlib.util
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
# tilediff derives its window from the live target at import; pin it so none is needed.
os.environ.setdefault("TILEDIFF_WIN_START", "2026-01-01T00:00:00Z")
os.environ.setdefault("TILEDIFF_WIN_END", "2026-01-02T00:00:00Z")
spec = importlib.util.spec_from_file_location("tilediff", os.path.join(HERE, "tilediff.py"))
td = importlib.util.module_from_spec(spec)
spec.loader.exec_module(td)

td._SOURCES = {"src": {"id": "src", "kind": "log", "timestampColumn": "EventTime"}}

fails = []


def check(label, ok):
    print("  %s  %s" % ("ok  " if ok else "FAIL", label))
    if not ok:
        fails.append(label)


def raises(fn):
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    return None


item_last = {"aggFn": "last_value", "valueExpression": "Body"}
cfg = {"sourceId": "src", "displayType": "line"}

print("last_value uses the source timestamp column")
sql = td.builder_sql(cfg, item_last, "ServiceName")
check("grouped query ranks on EventTime", "argMax(Body, EventTime)" in sql)
check("no hardcoded Timestamp", "Timestamp" not in sql)
check("every AGG entry takes (expr, tscol)",
      all(f("x", "T") is not None for f in td.AGG.values()))

print("tile-level where")
for kind in sorted(td.NO_TILE_WHERE):
    msg = raises(lambda: td.builder_sql(dict(cfg, displayType=kind, where="a = 1",
                                             whereLanguage="sql"), item_last))
    check("%s tile with a tile-level where is reported, not compiled" % kind,
          msg is not None and "not supported" in msg)
check("line tile without one compiles",
      raises(lambda: td.builder_sql(cfg, item_last)) is None)
heat = td.builder_sql(dict(cfg, displayType="heatmap", where="a = 1", whereLanguage="sql"),
                      item_last)
check("heatmap (which allows it) still applies it", "(a = 1)" in heat)
check("the terms compiler agrees with builder_sql",
      td.tile_where_error(dict(cfg, where="a = 1")) is not None)

print("row-cap time-series detection")
pat = r"\bAS\s+`?ts`?\b"
for s in ("SELECT t AS ts, c", "select t as ts, c", "SELECT t AS TS, c",
          "SELECT t AS\n  ts, c", "SELECT t AS `ts`, c"):
    check("matches %r" % s, re.search(pat, s, re.I) is not None)
for s in ("SELECT k, count() AS total", "SELECT t AS tsx", "SELECT t AS parts"):
    check("ignores %r" % s, re.search(pat, s, re.I) is None)
src = open(os.path.join(HERE, "tilediff.py")).read()
check("check_row_caps uses that pattern", pat in src and '" AS ts"' not in src)

print()
if fails:
    print("%d FAILED" % len(fails))
    sys.exit(1)
print("all passed")
