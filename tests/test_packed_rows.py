import random
import sqlite3
import unittest

from packed_rows import fetch_rows


class PackedRowsTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE t (code TEXT, day TEXT, price REAL, lots INTEGER, note TEXT)")

    def tearDown(self):
        self.db.close()

    def put(self, *rows):
        self.db.executemany("INSERT INTO t VALUES (?,?,?,?,?)", rows)

    def same(self, sql, params=(), by=None):
        plain = self.db.execute(sql, params).fetchall()
        got = fetch_rows(self.db, sql, params, by=by)
        self.assertEqual([tuple(r) for r in got], [tuple(r) for r in plain])
        self.assertEqual([[type(v) for v in r] for r in got], [[type(v) for v in r] for r in plain])
        self.assertEqual([r.keys() for r in got[:3]], [r.keys() for r in plain[:3]])
        return got

    def test_same_rows_same_order_same_types_same_names(self):
        self.put(("9101", "2026-12-23", 188.55, 1234, None), ("9101", "2026-12-24", 190.0, 0, '引號"逗號,換行\n中文'),
                 ("9102", "2026-12-24", None, None, ""), ("9101", "2026-12-22", -0.35, -7, "x"))
        rows = self.same("SELECT * FROM t WHERE code = ? ORDER BY day DESC", ("9101",))
        self.assertEqual([r["price"] for r in rows], [190.0, 188.55, -0.35])
        self.same("SELECT code, substr(day, 1, 7) AS m, price * 2 AS p, lots FROM t ORDER BY day LIMIT 3")

    def test_no_rows(self):
        self.assertEqual(fetch_rows(self.db, "SELECT * FROM t WHERE code = ?", ("9999",)), [])
        self.assertEqual(fetch_rows(self.db, "SELECT * FROM t WHERE code = ?", ("9999",), by="code"), [])

    def test_prices_come_back_exactly(self):
        rng = random.Random(7)
        self.put(*[("9103", str(i), round(rng.uniform(0.01, 9999), rng.choice((1, 2, 3, 4, 6))), i, None) for i in range(20000)])
        self.same("SELECT * FROM t ORDER BY lots")

    def test_long_decimals_come_back_bit_for_bit(self):
        rng = random.Random(11)
        values = [0.1 + 0.2, 1 / 3, -1 / 3, 188.55000000000004, -188.55000000000004, 123456789012.3456, -123456789012.3456, 9007199254740991.0,
                  0.001, 0.0009765625, 0.0, 1e10, 9999999999.9999, 4503599627370497.5] + [rng.choice((-1, 1)) * rng.uniform(0.1, 1) * 10 ** rng.randrange(-1, 15) for _ in range(20000)]
        self.put(*[(f"9{i % 7:03d}", str(i), v, i, None) for i, v in enumerate(values)])
        self.same("SELECT * FROM t ORDER BY lots")
        self.same("SELECT * FROM t ORDER BY code, lots", by="code")
        self.assertNotIn("fetchall", self.plain_reads("SELECT * FROM t"))

    def test_numbers_that_cannot_be_packed_use_the_plain_read(self):
        self.put(*[(f"91{i:02d}", str(i), v, i, None) for i, v in enumerate([1.5, 1e300, 5e-324, 2.0 ** 60, float("inf"), 1e-7])])
        self.same("SELECT * FROM t ORDER BY lots")
        self.same("SELECT * FROM t ORDER BY code, lots", by="code")

    def plain_reads(self, sql):
        seen = []
        self.db.set_trace_callback(seen.append)
        fetch_rows(self.db, sql)
        self.db.set_trace_callback(None)
        return ["fetchall" for s in seen if s == sql]

    def test_grouped_keeps_key_order_and_the_order_inside_each_key(self):
        rng = random.Random(3)
        rows = [(f"9{k:03d}", f"{rng.randrange(400):03d}", round(rng.uniform(5, 900), 2), n, None) for n, k in enumerate(rng.choices(range(300), k=120000))]
        self.put(*rows)
        self.same("SELECT code, day, price, lots FROM t ORDER BY code, day, lots", by="code")          # 量大到排序會寫暫存檔也不能亂
        self.same("SELECT code, day, price, lots FROM t WHERE lots < 5000 ORDER BY code, lots DESC", by="code")

    def test_duplicate_or_odd_names(self):
        self.put(("9108", "d", 1.5, 3, None))
        self.assertEqual([tuple(r) for r in fetch_rows(self.db, "SELECT price AS a, lots AS a, price + 1, count(*) FROM t")], [(1.5, 3, 2.5, 1)])

    def test_plain_tuples_without_row_factory(self):
        self.db.row_factory = None
        self.put(("9107", "d", 2.25, 1, None))
        self.assertEqual(fetch_rows(self.db, "SELECT price, lots FROM t"), [(2.25, 1)])


if __name__ == "__main__":
    unittest.main()
