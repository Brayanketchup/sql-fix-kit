import datetime
import decimal
import unittest

from sqlfix.sqltext import blank, is_select_only, literal, split_statements


class SelectOnly(unittest.TestCase):
	def test_allowed(self):
		for sql in ("SELECT 1", "select * from t where c = '#FFF';", "SELECT 'a;b' -- note", "WITH x AS (SELECT 1) SELECT * FROM x",
		            "SELECT `update` FROM t WHERE note = 'delete into'", "SELECT 5--1", "/* why */ SELECT 1"):
			self.assertTrue(is_select_only(sql), sql)

	def test_refused(self):
		for sql in ("", "UPDATE t SET a=1", "SELECT 1; DELETE FROM t", "SELECT * FROM t FOR UPDATE", "SELECT * FROM t FOR SHARE",
		            "SELECT * FROM t LOCK IN SHARE MODE", "SELECT 1 INTO OUTFILE '/tmp/x'", "SELECT a INTO @v FROM t", "SELECT @a := 1",
		            "WITH x AS (SELECT 1) DELETE FROM t", "SELECT 'open"):
			self.assertFalse(is_select_only(sql), sql)

	def test_statements_hidden_from_a_pattern_match(self):
		self.assertFalse(is_select_only("SELECT 1 /*! INTO OUTFILE '/tmp/x' */"))
		self.assertFalse(is_select_only("SELECT 1 /*M! INTO OUTFILE '/tmp/x' */"))
		self.assertFalse(is_select_only("SELECT '-- ' ; DELETE FROM t"))
		self.assertFalse(is_select_only("SELECT '#' ; DROP TABLE t"))
		self.assertFalse(is_select_only(r"SELECT 'it\'s' ; DROP TABLE t"))


class Split(unittest.TestCase):
	def test_strings_are_left_alone(self):
		self.assertEqual(split_statements("SELECT '#FFF', 1; -- x\nSELECT 'a;b', '--c';\n# end\n"),
		                 ["SELECT '#FFF', 1;", "SELECT 'a;b', '--c';"])

	def test_blank_keeps_names(self):
		self.assertEqual(blank("a /* x */ 'y''z' `n`"), "a   '' `n`")


class Literal(unittest.TestCase):
	def test_values(self):
		for value, sql in ((None, "NULL"), (True, "1"), (5, "5"), (decimal.Decimal("24.9500"), "24.9500"), (decimal.Decimal("1E+3"), "1000"),
		                   ("O'Neil\\\n", "'O\\'Neil\\\\\\n'"), (b"\x00\xff'", "X'00ff27'"),
		                   (datetime.datetime(2026, 1, 2, 3, 4, 5, 600), "'2026-01-02 03:04:05.000600'"),
		                   (datetime.date(2026, 1, 2), "'2026-01-02'"), (datetime.timedelta(hours=-30, minutes=-5), "'-30:05:00'")):
			self.assertEqual(literal(value), sql)


if __name__ == "__main__":
	unittest.main()
