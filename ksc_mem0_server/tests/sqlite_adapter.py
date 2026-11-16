"""SQLite dialect adapter for exercising the real DAO, not a MySQL compatibility claim."""

import json
import re
import sqlite3


class Pool:
    def __init__(self, path):
        self.path = str(path)

    def connection(self):
        return Connection(self.path)


class Connection:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=5)
        self.db.create_function(
            "JSON_EXTRACT", 2, lambda text, path: json.dumps([r["rule_id"] for r in json.loads(text or "[]")])
        )
        self.db.create_function(
            "JSON_CONTAINS", 2, lambda text, item: int(json.loads(item) in json.loads(text or "[]"))
        )

    def begin(self):
        self.db.execute("BEGIN IMMEDIATE")

    def cursor(self, *args):
        return Cursor(self.db)

    def commit(self):
        self.db.commit()

    def rollback(self):
        self.db.rollback()

    def close(self):
        self.db.close()


class Cursor:
    def __init__(self, db):
        self.db, self.cursor = db, db.cursor()
        self.description, self.rowcount, self.result = (), 0, None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cursor.close()

    def execute(self, sql, args=()):
        self.result = None
        if "INFORMATION_SCHEMA.COLUMNS" in sql:
            rows = self.db.execute(f"PRAGMA table_info(`{args[0]}`)").fetchall()
            self.description = [("COLUMN_NAME",), ("COLUMN_TYPE",), ("IS_NULLABLE",)]
            self.result = [(r[1], r[2].lower(), "NO" if r[3] or r[5] else "YES") for r in rows]
            return
        if sql.startswith("SHOW INDEX"):
            table = re.search(r"`([^`]+)`", sql).group(1)
            result = []
            for row in self.db.execute(f"PRAGMA index_list(`{table}`)").fetchall():
                name = "PRIMARY" if row[3] == "pk" else row[1]
                for item in self.db.execute(f"PRAGMA index_info(`{row[1]}`)").fetchall():
                    result.append((name, item[0] + 1, item[2]))
            self.description = [("Key_name",), ("Seq_in_index",), ("Column_name",)]
            self.result = result
            return
        alter_drop = re.match(r"ALTER TABLE `(\w+)` DROP COLUMN (\w+)", sql)
        if alter_drop:
            # SQLite < 3.35 不支持 DROP COLUMN，用带类型重建-换名方式模拟（仅测试 DAO 用）。
            table, column = alter_drop.groups()
            info = [r for r in self.db.execute(f"PRAGMA table_info(`{table}`)").fetchall() if r[1] != column]
            if not info:
                raise sqlite3.OperationalError("cannot drop the only column")
            tmp = f"{table}__drop_tmp"
            cols = ", ".join(f"`{r[1]}`" for r in info)

            def column_def(r):
                definition = f"`{r[1]}` {r[2]}"
                if r[3]:
                    definition += " NOT NULL"
                if r[4] is not None:
                    definition += f" DEFAULT {r[4]}"
                if r[5]:
                    definition += " PRIMARY KEY"
                return definition

            defs = ", ".join(column_def(r) for r in info)
            self.db.execute(f"CREATE TABLE `{tmp}` ({defs})")
            self.db.execute(f"INSERT INTO `{tmp}` SELECT {cols} FROM `{table}`")
            self.db.execute(f"DROP TABLE `{table}`")
            self.db.execute(f"ALTER TABLE `{tmp}` RENAME TO `{table}`")
            self.description = ()
            return
        if sql.startswith("CREATE TABLE"):
            table = re.search(r"`([^`]+)`", sql).group(1)
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                self.description = ()
                return
            indexes = re.findall(r"INDEX ([a-z_]+) \(([^)]+)\)", sql)
            sql = re.sub(r"^    INDEX[^\n]*\n", "", sql, flags=re.MULTILINE)
            sql = re.sub(r"\s+ON UPDATE CURRENT_TIMESTAMP\(6\)", "", sql)
            sql = sql.replace("CURRENT_TIMESTAMP(6)", "CURRENT_TIMESTAMP")
            sql = re.sub(r",\s*\)", ")", sql)
            sql = re.sub(r"\) ENGINE=.*", ")", sql, flags=re.DOTALL)
            self.cursor.execute(sql)
            for name, cols in indexes:
                self.db.execute(f"CREATE INDEX IF NOT EXISTS `{name}` ON `{table}` ({cols})")
        else:
            sql = sql.replace(" FOR UPDATE", "").replace("INSERT IGNORE", "INSERT OR IGNORE").replace("%s", "?")
            sql = sql.replace("TIMESTAMPADD(DAY,-30,UTC_TIMESTAMP(6))", "datetime('now','-30 days')")
            self.cursor.execute(sql, args)
        self.description, self.rowcount = self.cursor.description, self.cursor.rowcount

    def fetchall(self):
        return self.result if self.result is not None else self.cursor.fetchall()

    def fetchone(self):
        return (self.result[0] if self.result else None) if self.result is not None else self.cursor.fetchone()
