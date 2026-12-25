"""Save the rows a change is about to touch: an Excel file to look at, and a restore.sql to put them back.

The restore file is built from the database values, not from the Excel cells, so nothing is lost
to Excel's 15-digit numbers or its text limit.
"""
import datetime
import decimal
import os
import re

from .sqltext import blank, literal

EXCEL_MAX_DIGITS = 15
EXCEL_MAX_TEXT = 32767
HEADER_FILL = "C0C0C0"
DATA_BORDER = "C0C0C0"
NULL_TEXT = "NULL"
NULL_FONT_COLOR = "808080"


def unique_path(folder, name):
	name = re.sub(r'[<>:"/\\|?*]', "-", name).strip() or "rows"
	path = os.path.join(folder, name + ".xlsx")
	n = 2
	while os.path.exists(path):
		path = os.path.join(folder, f"{name} ({n}).xlsx")
		n += 1
	return path


def to_cell_value(v):
	"""Returns (value, number_format or None, warning or None)."""
	if v is None:
		return NULL_TEXT, None, None
	if isinstance(v, bool):
		return int(v), None, None
	if isinstance(v, int):
		if len(str(abs(v))) > EXCEL_MAX_DIGITS:
			return str(v), "@", None
		return v, None, None
	if isinstance(v, float):
		return v, None, None
	if isinstance(v, decimal.Decimal):
		digits = len(v.as_tuple().digits)
		if digits <= EXCEL_MAX_DIGITS and decimal.Decimal(repr(float(v))) == v:
			return float(v), None, None
		return str(v), "@", None
	if isinstance(v, datetime.datetime):
		return v, "yyyy-mm-dd hh:mm:ss", None
	if isinstance(v, datetime.date):
		return v, "yyyy-mm-dd", None
	if isinstance(v, datetime.timedelta):
		total = int(v.total_seconds())
		sign = "-" if total < 0 else ""
		total = abs(total)
		return f"{sign}{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}", "@", None
	if isinstance(v, (bytes, bytearray)):
		try:
			v = bytes(v).decode("utf-8")
		except UnicodeDecodeError:
			return "0x" + bytes(v).hex(), "@", "binary value saved as hex"
	v = str(v)
	from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
	warning = None
	if ILLEGAL_CHARACTERS_RE.search(v):
		v = ILLEGAL_CHARACTERS_RE.sub("", v)
		warning = "control characters removed"
	if len(v) > EXCEL_MAX_TEXT:
		v = v[:EXCEL_MAX_TEXT]
		warning = f"text cut to {EXCEL_MAX_TEXT} characters"
	return v, "@", warning


def write_workbook(path, blocks):
	"""blocks: list of dicts {sql, columns, rows}. Returns a list of warnings."""
	from openpyxl import Workbook
	from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

	null_font = Font(color=NULL_FONT_COLOR, italic=True)
	header_fill = PatternFill("solid", fgColor=HEADER_FILL)
	header_side = Side(style="thin", color="000000")
	data_side = Side(style="thin", color=DATA_BORDER)
	header_border = Border(left=header_side, right=header_side, top=header_side, bottom=header_side)
	data_border = Border(left=data_side, right=data_side, top=data_side, bottom=data_side)
	center = Alignment(horizontal="center")

	wb = Workbook()
	ws = wb.active
	ws.title = "Sheet1"
	warnings = []
	r = 1
	for block in blocks:
		ws.cell(row=r, column=1, value=block["sql"]).data_type = "s"
		r += 1
		for c, name in enumerate(block["columns"], start=1):
			cell = ws.cell(row=r, column=c, value=name)
			cell.data_type = "s"
			cell.fill = header_fill
			cell.border = header_border
			cell.alignment = center
		r += 1
		if not block["rows"]:
			ws.cell(row=r, column=1, value="(no rows)")
			r += 1
		for row in block["rows"]:
			for c, raw in enumerate(row, start=1):
				value, fmt, warning = to_cell_value(raw)
				cell = ws.cell(row=r, column=c)
				cell.border = data_border
				if raw is None:
					cell.font = null_font
				if value is None or value == "":
					continue
				cell.value = value
				if isinstance(value, str):
					cell.data_type = "s"
				if fmt:
					cell.number_format = fmt
				if warning:
					warnings.append(f"{cell.coordinate} ({block['columns'][c - 1]}): {warning}")
			r += 1
		r += 2
	wb.save(path)
	return warnings


def table_of(sql):
	"""The table of a plain SELECT * query, quoted, or None when the rows can't become INSERTs."""
	m = re.match(r"(?is)^\s*select\s+\*\s+from\s+`?(\w+)`?(?:\.`?(\w+)`?)?(?=\s|;|$)(?!\s*,)", blank(sql))
	if not m or re.search(r"(?i)\b(join|union|group\s+by)\b", blank(sql)):
		return None
	return f"`{m.group(1)}`.`{m.group(2)}`" if m.group(2) else f"`{m.group(1)}`"


def write_restore_sql(path, blocks, stamp, xlsx_name):
	"""One INSERT per saved row, for SELECT * blocks. Returns the number of INSERTs written."""
	out = [f"-- Restore file for {xlsx_name} (rows saved {stamp}).",
	       "-- Puts the rows back exactly as they were. Use it only if they were deleted;",
	       "-- run the check first: it must return no rows, or the INSERTs would fail on duplicate keys.", ""]
	written = 0
	for block in blocks:
		table = table_of(block["query"])
		if not table:
			out += [f"-- skipped (not a SELECT * query): {block['query']}", ""]
			continue
		if not block["rows"]:
			out += [f"-- no rows saved for: {block['query']}", ""]
			continue
		cols = ", ".join(f"`{c}`" for c in block["columns"])
		key = block["columns"][0]
		keys = ", ".join(literal(r[0]) for r in block["rows"])
		out += [f"-- {block['query']}",
		        f"-- check: SELECT `{key}` FROM {table} WHERE `{key}` IN ({keys});"]
		for row in block["rows"]:
			out.append(f"INSERT INTO {table} ({cols}) VALUES ({', '.join(literal(v) for v in row)});")
			written += 1
		out.append("")
	with open(path, "w", encoding="utf-8", newline="\n") as fh:
		fh.write("\n".join(out))
	return written
