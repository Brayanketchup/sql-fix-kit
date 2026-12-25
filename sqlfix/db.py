"""The only code that talks to the database. Every query runs in a READ ONLY transaction that is rolled back."""
import configparser
import os
import sys

DEFAULT_CONFIG = os.path.join(os.path.expanduser("~"), ".sqlfix.ini")


def load_config(path):
	if not os.path.exists(path):
		sys.exit(f"Settings file not found: {path} (see sqlfix.example.ini)")
	cfg = configparser.ConfigParser(interpolation=None)
	cfg.read(path, encoding="utf-8")
	missing = [k for k in ("host", "user", "database") if not cfg.get("db", k, fallback="").strip()]
	if missing:
		sys.exit(f"Missing in {path} [db]: {', '.join(missing)}")
	return cfg


def connect(cfg):
	import pymysql
	db = cfg["db"]
	conn = pymysql.connect(
		host=db["host"].strip(), port=db.getint("port", fallback=3306), user=db["user"].strip(),
		password=os.environ.get("SQLFIX_PASSWORD") or db.get("password", ""), database=db["database"].strip(),
		ssl={"ca": db["ssl_ca"]} if db.get("ssl_ca", "").strip() else None,
		charset="utf8mb4", autocommit=False, connect_timeout=15)
	expected = db.get("expected_hostname", "").strip()
	with conn.cursor() as cur:
		cur.execute("SELECT @@hostname")
		hostname = cur.fetchone()[0]
	if expected and hostname != expected:
		conn.close()
		sys.exit(f"Wrong database server: {hostname}. Expected {expected}.")
	return conn


def fetch(conn, sql, max_rows):
	"""(columns, rows) of one SELECT. Callers check is_select_only first; the transaction is the second barrier."""
	with conn.cursor() as cur:
		cur.execute("START TRANSACTION READ ONLY")
		try:
			cur.execute(sql)
			columns = [d[0] for d in cur.description]
			rows = cur.fetchmany(max_rows + 1)
		finally:
			conn.rollback()
	if len(rows) > max_rows:
		sys.exit(f"More than {max_rows} rows for: {sql}\nNarrow the query or pass --max-rows. Nothing was saved.")
	return columns, [list(r) for r in rows]
