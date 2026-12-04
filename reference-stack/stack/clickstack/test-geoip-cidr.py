#!/usr/bin/env python3
"""Self-asserting test for the range -> CIDR decomposition in geoip.sql.

    python3 reference-stack/stack/clickstack/test-geoip-cidr.py

Runs the REAL `INSERT INTO geo.dbip_city ...` statement from geoip.sql (lifted out of the file,
with only the `url(...)` source swapped for a fixture table) in a throwaway clickhouse-local,
so what is tested is what loads. Needs `docker`; image override: CLICKHOUSE_IMAGE.

For every range it asserts the emitted blocks are CIDR-aligned, tile the range EXACTLY (no gap,
no spill past either end) and that no block of any range overlaps a block of another -- the
property that makes ip_trie's longest-prefix match unable to pick the wrong country. Ranges
include the ones that broke earlier versions: 1.0.0.0-1.0.0.1 (was /32), 1.0.1.0-1.0.2.255
next to 1.0.3.0-1.0.4.255 (covering blocks overlapped), and the extremes of the address space.

Exits non-zero on failure.
"""
import ipaddress
import os
import random
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
IMAGE = os.environ.get("CLICKHOUSE_IMAGE", "clickhouse/clickhouse-server:latest")

sql = open(os.path.join(HERE, "geoip.sql")).read()
m = re.search(r"INSERT INTO geo\.dbip_city\b.*?;\n", sql, re.S)
if not m:
    sys.exit("FAIL: no INSERT INTO geo.dbip_city in geoip.sql")
insert = m.group(0)
insert, n = re.subn(r"url\(.*?\n    \)", "dbip_fixture", insert, count=1, flags=re.S)
if n != 1:
    sys.exit("FAIL: could not find the url(...) source to swap for the fixture")
insert = re.sub(r"\n\s*SETTINGS[^;]*;", ";", insert)

# Deterministic fixture: hand-picked edge cases, then random non-overlapping ranges.
S = lambda a: int(ipaddress.IPv4Address(a))
ranges = [("1.0.0.0", "1.0.0.1"), ("1.0.0.0", "1.0.0.255"), ("1.0.1.0", "1.0.2.255"),
          ("1.0.3.0", "1.0.4.255"), ("10.0.0.5", "10.0.0.5"), ("192.168.0.3", "192.168.1.10"),
          ("0.0.0.0", "0.0.0.0"), ("0.0.0.0", "255.255.255.255"), ("255.255.255.255", "255.255.255.255"),
          ("128.0.0.0", "255.255.255.255"), ("0.0.0.1", "0.0.0.2"), ("0.0.0.1", "127.255.255.254")]
rng = random.Random(7)
pos = S("20.0.0.0")
for _ in range(400):
    pos += rng.choice([0, 1, 2, 255, 256, 65535, rng.randrange(1, 5_000_000)])
    length = rng.choice([1, 2, 3, 255, 256, 257, 4095, 65536, rng.randrange(1, 2_000_000)])
    ranges.append((str(ipaddress.IPv4Address(pos)), str(ipaddress.IPv4Address(pos + length - 1))))
    pos += length
for k in range(1, 32):  # boundaries of every power of two
    base = 2 ** k
    ranges.append((str(ipaddress.IPv4Address(base - 1)), str(ipaddress.IPv4Address(base))))
    ranges.append((str(ipaddress.IPv4Address(max(0, base - 3))), str(ipaddress.IPv4Address(base + 5))))

rows = ",".join("('%s','%s','C%d')" % (a, b, i) for i, (a, b) in enumerate(ranges))
script = """
CREATE DATABASE geo;
CREATE TABLE geo.dbip_city (cidr String, country_code String, state String, city String,
                            latitude Float64, longitude Float64) ENGINE = Memory;
CREATE TABLE dbip_fixture (ip_range_start String, ip_range_end String, country_code String,
                           state String DEFAULT '', city String DEFAULT '',
                           latitude Float64 DEFAULT 0, longitude Float64 DEFAULT 0)
    ENGINE = Memory;
INSERT INTO dbip_fixture (ip_range_start, ip_range_end, country_code) VALUES %s;
%s
SELECT country_code, cidr FROM geo.dbip_city FORMAT TSV;
""" % (rows, insert)

try:
    out = subprocess.run(["docker", "run", "--rm", "-i", IMAGE, "clickhouse-local", "--multiquery"],
                         input=script, capture_output=True, text=True, timeout=300)
except FileNotFoundError:
    sys.exit("SKIP: docker not available")
if out.returncode != 0:
    sys.exit("FAIL: clickhouse-local errored:\n" + out.stderr[-2000:])

blocks = {}
for line in out.stdout.splitlines():
    cc, cidr = line.split("\t")
    blocks.setdefault(cc, []).append(ipaddress.IPv4Network(cidr))

fails = []
every = []
for i, (a, b) in enumerate(ranges):
    got = sorted(blocks.get("C%d" % i, []), key=lambda n: int(n.network_address))
    lo, hi = S(a), S(b)
    if not got:
        fails.append("%s-%s: no blocks" % (a, b))
        continue
    pos = lo
    for n in got:
        if int(n.network_address) != pos:
            fails.append("%s-%s: gap or overlap at %s (expected start %s)"
                         % (a, b, n, ipaddress.IPv4Address(pos)))
            break
        pos += n.num_addresses
    else:
        if pos != hi + 1:
            fails.append("%s-%s: tiles up to %s, not %s" % (a, b, ipaddress.IPv4Address(pos - 1), b))
    every += [(int(n.network_address), int(n.broadcast_address), i) for n in got]

# Different ranges in the fixture are allowed to overlap by construction only where the
# hand-picked ones do (they deliberately repeat addresses), so check the random tail strictly.
tail = {i for i in range(12 + 0, 12 + 400)}
spans = sorted(s for s in every if s[2] in tail)
for (s1, e1, i1), (s2, e2, i2) in zip(spans, spans[1:]):
    if s2 <= e1:
        fails.append("blocks of C%d and C%d overlap" % (i1, i2))

print("%d ranges -> %d blocks" % (len(ranges), sum(len(v) for v in blocks.values())))
for f in fails[:20]:
    print("  FAIL", f)
if fails:
    print("%d FAILED" % len(fails))
    sys.exit(1)
print("all passed")
