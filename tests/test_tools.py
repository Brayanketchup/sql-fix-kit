"""Offline tests of the three tools over a fake connection."""
import glob
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fakedb import FakeConn  # noqa: E402
from sqlfix import core as fp  # noqa: E402
from sqlfix import delete_rows, insert_if_missing, set_column  # noqa: E402

EXAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "examples")


def read(path):
	with open(path, encoding="utf-8") as fh:
		return fh.read()


def conn():
	return FakeConn({
		"users": [{"id": 1, "name": "A", "locked": 1, "alt": 7}, {"id": 2, "name": "B", "locked": 0, "alt": 7},
		          {"id": 3, "name": "C", "locked": None, "alt": 8}],
		"settings": [{"id": 10, "user_id": 1, "name": "x", "value": "1"}, {"id": 11, "user_id": 2, "name": "x", "value": "2"}],
		"orders": [{"id": 500, "user_id": 2}]})


def job(**kw):
	return {"ticket": "T1", "folder": "t", "description": "d", **kw}


def setjob(**kw):
	return job(**{"table": "users", "pk": "id", "ids": [1, 2, 3, 99], "set": {"locked": 0}, "label_cols": ["name"], **kw})


class SetColumn(unittest.TestCase):
	def test_guarded_updates_and_skips(self):
		c = conn()
		p = set_column.build_plan(c, setjob())
		self.assertEqual([e.do_sql for e in p.entries], [
			"UPDATE `users` SET `locked`=0 WHERE `id`=1 AND `locked`=1 LIMIT 1;",
			"UPDATE `users` SET `locked`=0 WHERE `id`=3 AND `locked` IS NULL LIMIT 1;"])
		self.assertEqual(dict(p.skipped), {"users id=2": "already at target", "users id=99": "not found in the table"})
		self.assertEqual(p.entries[1].undo_sql, "UPDATE `users` SET `locked`=NULL WHERE `id`=3 AND `locked`=0 LIMIT 1;")
		c.assert_read_only()

	def test_undo_of_now_is_not_guarded_by_now(self):
		p = set_column.build_plan(conn(), setjob(ids=[1], set={"locked": 0, "name": {"raw": "NOW()"}}))
		self.assertIn("`name`=NOW()", p.entries[0].do_sql)
		self.assertEqual(p.entries[0].undo_sql, "UPDATE `users` SET `locked`=1, `name`='A' WHERE `id`=1 AND `locked`=0 LIMIT 1;")

	def test_from_another_column(self):
		p = set_column.build_plan(conn(), setjob(ids=[1], set={"locked": {"from_col": "alt"}}))
		self.assertIn("SET `locked`=7 WHERE `id`=1 AND `locked`=1 AND `alt`=7 LIMIT 1;", p.entries[0].do_sql)

	def test_a_condition_cannot_escape_the_guards(self):
		for bad in ("1=1; DROP TABLE users", "1=1 -- ", "1=1) OR (1=1", "1=1 /*! OR 1 */", "name = 'open"):
			with self.assertRaises(SystemExit, msg=bad):
				set_column.build_plan(conn(), setjob(where=bad))
		self.assertEqual(len(set_column.build_plan(conn(), setjob(where="name='A'")).entries), 1)

	def test_expect_rows(self):
		self.assertTrue(set_column.build_plan(conn(), setjob(expect_rows=5)).warnings)


class Insert(unittest.TestCase):
	def test_only_missing_keys(self):
		p = insert_if_missing.build_plan(conn(), job(table="settings", key=["user_id", "name"], rows=[
			{"user_id": 1, "name": "x", "value": "9"}, {"user_id": 3, "name": "x", "value": "9"}]))
		self.assertEqual(len(p.entries), 1)
		self.assertIn("WHERE NOT EXISTS (SELECT 1 FROM `settings` WHERE `user_id`=3 AND `name`='x');", p.entries[0].do_sql)
		self.assertEqual(p.entries[0].undo_sql, "DELETE FROM `settings` WHERE `user_id`=3 AND `name`='x' LIMIT 1;")

	def test_copy(self):
		p = insert_if_missing.build_plan(conn(), job(table="settings", key=["user_id", "name"], rows=[{"user_id": 3}],
		                                             copy_from={"where": {"id": 10}, "exclude": ["id"]}))
		self.assertIn("SELECT 3, `name`, `value`\nFROM `settings` WHERE `id`=10", p.entries[0].do_sql)

	def test_same_key_twice(self):
		with self.assertRaises(SystemExit):
			insert_if_missing.build_plan(conn(), job(table="settings", key=["user_id"], rows=[{"user_id": 3}, {"user_id": 3}]))


class Delete(unittest.TestCase):
	def target(self, **kw):
		return {"table": "users", "pk": "id", "ids": [1, 2], "guard_cols": ["name"], **kw}

	def test_guarded_deletes(self):
		p = delete_rows.build_plan(conn(), job(targets=[self.target()]))
		self.assertEqual(p.entries[0].do_sql, "DELETE FROM `users` WHERE `id`=1 AND `name`='A' LIMIT 1;")
		self.assertIn("restore.sql", p.entries[0].undo_sql)

	def test_refuse_if(self):
		rule = {"select": "SELECT id FROM orders WHERE user_id = 2", "because": "user 2 has orders"}
		with self.assertRaisesRegex(SystemExit, r"user 2 has orders \(1 rows: 500\)"):
			delete_rows.build_plan(conn(), job(targets=[self.target()], refuse_if=[rule]))

	def test_guards_are_required(self):
		with self.assertRaises(SystemExit):
			delete_rows.build_plan(conn(), job(targets=[self.target(guard_cols=[])]))


class Package(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.addCleanup(setattr, fp, "OUT_ROOT", fp.OUT_ROOT)
		fp.OUT_ROOT = self.dir = tmp.name

	def run_mode(self, mode, c, j=None):
		out = []
		return fp.run(mode, j or setjob(), c, set_column.build_plan, "set-column", out=out.append), out

	def test_plan_backup_verify(self):
		c = conn()
		self.assertEqual(self.run_mode("plan", c)[0], 0)
		self.assertEqual(self.run_mode("backup", c)[0], 0)
		self.assertEqual(self.run_mode("verify", c)[0], 1)
		for r in c.tables["users"]:
			r["locked"] = 0
		self.assertEqual(self.run_mode("verify", c)[0], 0)
		restore = read(glob.glob(os.path.join(self.dir, "t", "*restore.sql"))[0])
		self.assertIn("INSERT INTO `users` (`id`, `name`, `locked`, `alt`) VALUES (3, 'C', NULL, 8);", restore)
		c.assert_read_only()

	def test_planning_again_keeps_the_first_undo(self):
		c = conn()
		self.run_mode("plan", c)
		for r in c.tables["users"]:
			r["locked"] = 0
		self.run_mode("plan", c)
		old = read(os.path.join(self.dir, "t", "previous 1", "T1 - fix.sql"))
		self.assertIn("-- UPDATE `users` SET `locked`=1", old)

	def test_job_names_stay_in_the_output_folder(self):
		for bad in ({"folder": "../x"}, {"folder": "/x"}, {"folder": "\\x"}, {"folder": "C:x"}, {"ticket": "a/b"}, {"ticket": ""}):
			path = os.path.join(self.dir, "j.json")
			with open(path, "w", encoding="utf-8") as fh:
				json.dump(job(**bad), fh)
			with self.assertRaises(SystemExit, msg=bad):
				fp.load_job(path)

	def test_examples_are_valid(self):
		for name, tool in (("set-column", set_column), ("insert-if-missing", insert_if_missing), ("delete-rows", delete_rows)):
			tool.validate_job(fp.load_job(os.path.join(EXAMPLES, name + ".json")))


if __name__ == "__main__":
	unittest.main()
