"""The example jobs against a real MySQL: plan, backup, run the SQL, verify, run it again, undo.
Skipped unless SQLFIX_TEST_INI names a settings file. It DROPS and recreates the demo tables there."""
import contextlib
import glob
import io
import os
import re
import tempfile
import unittest

from sqlfix import __main__ as cli
from sqlfix import db
from sqlfix.sqltext import split_statements

INI = os.environ.get("SQLFIX_TEST_INI")
EXAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "examples")
TABLES = {"users": "id", "user_settings": "id", "orders": "id"}


def read(path):
	with open(path, encoding="utf-8") as fh:
		return fh.read()


@unittest.skipUnless(INI, "set SQLFIX_TEST_INI to run against MySQL")
class RealDatabase(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.out = tmp.name
		self.conn = db.connect(db.load_config(INI))
		self.addCleanup(self.conn.close)
		self.execute([f"DROP TABLE IF EXISTS {t};" for t in TABLES] + split_statements(read(os.path.join(EXAMPLES, "schema.sql"))))

	def execute(self, statements):
		counts = []
		with self.conn.cursor() as cur:
			for sql in statements:
				counts.append(cur.execute(sql))
		self.conn.commit()
		return counts

	def snapshot(self):
		with self.conn.cursor() as cur:
			rows = {}
			for table, pk in TABLES.items():
				cur.execute(f"SELECT * FROM {table} ORDER BY {pk}")
				rows[table] = cur.fetchall()
		self.conn.commit()
		return rows

	def sqlfix(self, tool, mode):
		with contextlib.redirect_stdout(io.StringIO()):
			return cli.main([tool, os.path.join(EXAMPLES, tool + ".json"), mode, "--config", INI, "--out", self.out])

	def package(self):
		text = read(glob.glob(os.path.join(self.out, "*", "* - fix.sql"))[0])
		do, undo = text.split("-- ===== U. UNDO")
		writes = [s for s in split_statements(do) if not s.startswith("SELECT")]
		undo_lines = "\n".join(line[3:] for line in undo.splitlines() if re.match(r"-- (UPDATE|DELETE) ", line))
		return writes, split_statements(undo_lines)

	def round_trip(self, tool, expected):
		before = self.snapshot()
		self.assertEqual(self.sqlfix(tool, "plan"), 0)
		self.assertEqual(self.sqlfix(tool, "backup"), 0)
		self.assertEqual(self.snapshot(), before, "plan and backup must not write")
		self.assertEqual(self.sqlfix(tool, "verify"), 1, "verify must fail before the SQL runs")
		writes, undo = self.package()
		self.assertEqual(self.execute(writes), [1] * expected)
		self.assertEqual(self.sqlfix(tool, "verify"), 0)
		self.assertEqual(self.execute(writes), [0] * expected, "a second run must change nothing")
		return before, undo

	def test_set_column(self):
		before, undo = self.round_trip("set-column", 2)
		self.assertEqual(self.execute(undo), [1, 1])
		self.assertEqual(self.snapshot(), before)

	def test_insert_if_missing(self):
		before, undo = self.round_trip("insert-if-missing", 1)
		self.assertEqual(self.execute(undo), [1])
		self.assertEqual(self.snapshot(), before)

	def test_delete_rows_and_restore(self):
		before, _ = self.round_trip("delete-rows", 3)
		self.execute(split_statements(read(glob.glob(os.path.join(self.out, "*", "*restore.sql"))[0])))
		self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
	unittest.main()
