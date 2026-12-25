"""Reading SQL text the way MySQL does: strings, comments, statements. No database needed.

Pattern matching on raw SQL gets this wrong: '#FFF' is not a comment, ';' in a string does not end
a statement, and /*! ... */ is not a comment at all, MySQL runs what is inside it.
"""
import datetime
import decimal
import re

QUOTES = "'\"`"


def scan(sql):
	"""[(kind, text)] with kind code | string | comment. Raises ValueError on an open string or comment,
	and on /*! ... */, which MySQL executes."""
	parts, i, start = [], 0, 0

	def flush(end):
		if end > start:
			parts.append(("code", sql[start:end]))

	while i < len(sql):
		ch, two = sql[i], sql[i:i + 2]
		if ch in QUOTES:
			end = i + 1
			while True:
				if end >= len(sql):
					raise ValueError("a string is never closed")
				if sql[end] == "\\" and ch != "`":
					end += 2
				elif sql[end] == ch and sql[end + 1:end + 2] == ch:
					end += 2
				elif sql[end] == ch:
					end += 1
					break
				else:
					end += 1
			kind = "string"
		elif ch == "#" or (two == "--" and (i + 2 == len(sql) or sql[i + 2].isspace())):
			end = sql.find("\n", i)
			end, kind = (len(sql) if end < 0 else end), "comment"
		elif two == "/*":
			if re.match(r"/\*M?!", sql[i:i + 4]):
				raise ValueError("/*! ... */ is executed by MySQL, it is not a comment")
			end = sql.find("*/", i + 2)
			if end < 0:
				raise ValueError("a comment is never closed")
			end, kind = end + 2, "comment"
		else:
			i += 1
			continue
		flush(i)
		parts.append((kind, sql[i:end]))
		i = start = end
	flush(len(sql))
	return parts


def blank(sql):
	"""The SQL with comments as a space and the inside of quoted text removed (names in backticks stay)."""
	return "".join(t if k == "code" or t[0] == "`" else " " if k == "comment" else "''" for k, t in scan(sql))


def split_statements(text):
	"""The statements of a file, without their comments, each ending in ';'."""
	out, current = [], ""
	for kind, part in scan(text):
		if kind == "string":
			current += part
		elif kind == "comment":
			current += " "
		else:
			*ended, rest = part.split(";")
			for piece in ended:
				out.append(current + piece)
				current = ""
			current += rest
	out.append(current)
	return [s.strip() + ";" for s in out if s.strip()]


def is_select_only(sql):
	"""One statement, a SELECT (or WITH ... SELECT), that takes no locks and writes no file or variable."""
	try:
		body = blank(sql).strip().rstrip(";").strip()
	except ValueError:
		return False
	body = re.sub(r"`[^`]*`", "``", body)
	if ";" in body or not re.match(r"(?i)(select|with)\b", body):
		return False
	if re.search(r"(?i)\binto\b|\bfor\s+(update|share)\b|\block\s+in\s+share\s+mode\b|:=", body):
		return False
	return not re.search(r"(?i)^with\b.*\b(insert|update|delete)\b", body, re.S)


def literal(v):
	"""A Python value as a MySQL literal."""
	if v is None:
		return "NULL"
	if isinstance(v, bool):
		return str(int(v))
	if isinstance(v, (int, decimal.Decimal)):
		return format(v, "f") if isinstance(v, decimal.Decimal) else str(v)
	if isinstance(v, float):
		return repr(v)
	if isinstance(v, (bytes, bytearray)):
		return f"X'{bytes(v).hex()}'"
	if isinstance(v, datetime.datetime):
		return f"'{v.isoformat(sep=' ')}'"
	if isinstance(v, datetime.date):
		return f"'{v.isoformat()}'"
	if isinstance(v, datetime.timedelta):
		us = v // datetime.timedelta(microseconds=1)
		sign, us = ("-" if us < 0 else ""), abs(us)
		sec, frac = divmod(us, 1_000_000)
		return f"'{sign}{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}{f'.{frac:06d}' if frac else ''}'"
	table = {"\\": "\\\\", "'": "\\'", "\0": "\\0", "\n": "\\n", "\r": "\\r", "\x1a": "\\Z"}
	return "'" + "".join(table.get(c, c) for c in str(v)) + "'"
