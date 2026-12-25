"""A fake DB connection for offline tests: a tiny SELECT engine over in-memory tables.

FakeConn(tables={"users": [ {row}, ... ]}) understands
  SELECT a, b | * FROM `t` WHERE <cond> AND <cond> ... [LIMIT n]
with conditions  `c` IN (..), `c` IS NULL, `c`=lit, `c` <=> lit, c<>lit  (backticks optional).
Every executed statement is kept in .executed; assert_read_only() fails the test if any is not a SELECT.
"""
import re


def parse_lit(s):
	s = s.strip()
	if s.upper() == "NULL":
		return None
	if s.startswith("'") and s.endswith("'"):
		return s[1:-1].replace("\\'", "'").replace("''", "'").replace("\\\\", "\\")
	try:
		return int(s)
	except ValueError:
		return float(s)


def split_list(s):
	return re.findall(r"'(?:[^'\\]|\\.|'')*'|[^,\s]+", s)


def _eq(a, b):
	if a is None or b is None:
		return a is None and b is None
	try:
		return float(a) == float(b)
	except (TypeError, ValueError):
		return str(a) == str(b)


def make_test(cond):
	cond = cond.strip()
	cond = re.sub(r"^\((.*)\)$", r"\1", cond, flags=re.S).strip()
	m = re.match(r"`?(\w+)`?\s+IN\s*\((.*)\)$", cond, re.I | re.S)
	if m:
		vals = [parse_lit(x) for x in split_list(m.group(2))]
		return lambda r: any(_eq(r.get(m.group(1)), v) for v in vals)
	m = re.match(r"`?(\w+)`?\s+IS\s+NULL$", cond, re.I)
	if m:
		return lambda r: r.get(m.group(1)) is None
	m = re.match(r"`?(\w+)`?\s*(<=>|<>|!=|=)\s*(.+)$", cond, re.S)
	if m:
		col, op, v = m.group(1), m.group(2), parse_lit(m.group(3))
		if op in ("=", "<=>"):
			return lambda r: _eq(r.get(col), v) if (v is not None or op == "<=>") else False
		return lambda r: not _eq(r.get(col), v)
	raise AssertionError(f"FakeConn does not understand condition: {cond}")


class FakeCursor:
	def __init__(self, conn):
		self.conn, self.description, self._rows = conn, None, []

	def __enter__(self):
		return self

	def __exit__(self, *a):
		return False

	def execute(self, sql):
		self.conn.executed.append(sql)
		if sql.strip().upper().startswith("START TRANSACTION"):
			return
		m = re.match(r"(?is)^\s*SELECT\s+(.+?)\s+FROM\s+`?(\w+)`?(?:\s+WHERE\s+(.+?))?(?:\s+LIMIT\s+(\d+))?\s*;?\s*$", sql)
		if not m:
			raise AssertionError(f"FakeConn does not understand: {sql}")
		cols_s, table, where, limit = m.groups()
		rows = self.conn.tables[table]
		if where:
			tests = [make_test(c) for c in re.split(r"\s+AND\s+(?=(?:[^']*'[^']*')*[^']*$)", where, flags=re.I)]
			rows = [r for r in rows if all(t(r) for t in tests)]
		cols = list(rows[0].keys()) if (cols_s.strip() == "*" and rows) else \
			(list(self.conn.tables[table][0].keys()) if cols_s.strip() == "*" else [c.strip().strip("`") for c in cols_s.split(",")])
		if limit:
			rows = rows[:int(limit)]
		self.description = [(c,) for c in cols]
		self._rows = [tuple(r.get(c) for c in cols) for r in rows]

	def fetchmany(self, n):
		return self._rows[:n]


class FakeConn:
	def __init__(self, tables=None):
		self.tables = tables or {}
		self.executed = []

	def cursor(self):
		return FakeCursor(self)

	def rollback(self):
		pass

	def close(self):
		pass

	def assert_read_only(self):
		bad = [s for s in self.executed
		       if not re.match(r"(?is)^\s*(select|start transaction read only)\b", s)]
		assert not bad, f"non-SELECT statement executed: {bad[:3]}"
