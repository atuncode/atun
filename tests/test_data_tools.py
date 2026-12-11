"""sql on SQLite and CSV (read-only) and the deps tool's detection and gating."""
import sqlite3

from atun.runtime.session import Session
from atun.tools.data import COMMANDS, detect
from atun.tools.registry import make_tools


def tools(root, **kw):
    s = Session(root=root, mode="auto", **kw)
    return s, {t.name: t for t in make_tools(s)}


def test_sql_on_sqlite_and_csv_is_read_only(tmp_path):
    con = sqlite3.connect(tmp_path / "d.db")
    con.execute("create table users(id integer, name text)")
    con.executemany("insert into users values(?,?)", [(1, "ana"), (2, "bo")])
    con.commit()
    con.close()
    (tmp_path / "s.csv").write_text("city;pop\nVigo;290\nLugo;98\n")
    s, t = tools(tmp_path)
    out = t["sql"].invoke({"database": "d.db", "query": "select * from users order by id"})
    assert "id | name" in out and "1  | ana" in out
    assert "id | name" in t["sql"].invoke({"database": "d.db", "query": "select * from users where id=99"})        # header, zero rows
    csv_out = t["sql"].invoke({"database": "s.csv", "query": "select city from t where pop > 100"})   # numbers compare as numbers
    assert "table t(city, pop), 2 rows" in csv_out and "Vigo" in csv_out and "Lugo" not in csv_out
    assert "only read-only" in t["sql"].invoke({"database": "d.db", "query": "drop table users"})
    assert "only read-only" in t["sql"].invoke({"database": "d.db", "query": "delete from users"})
    assert "one statement" in t["sql"].invoke({"database": "d.db", "query": "select 1; select 2"})
    assert sqlite3.connect(tmp_path / "d.db").execute("select count(*) from users").fetchone()[0] == 2
    assert "more rows" in t["sql"].invoke({"database": "d.db", "query": "select * from users", "limit": 1})


def test_deps_detects_ecosystems_and_runs_through_the_gate(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    (tmp_path / "package.json").write_text("{}")
    assert detect(tmp_path) == ["python", "node"] and ("rust", "audit") in COMMANDS
    s, t = tools(tmp_path)
    ran = []
    s.confirm = lambda cmd, why: ran.append(cmd) or False                  # asked, declined: nothing runs
    s.mode = "manual"
    out = t["deps"].invoke({"action": "outdated", "ecosystem": "node"})
    assert ran and "npm outdated" in ran[0] and "DECLINED" in out
    assert "action must be" in t["deps"].invoke({"action": "install"})
    bare = tmp_path / "bare"
    bare.mkdir()
    _, t2 = tools(bare)
    assert "no dependency manifest" in t2["deps"].invoke({"action": "list"})
