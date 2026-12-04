"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS


class Store:
    def __init__(self, path: str | os.PathLike[str] | None = None):
        # 允许测试显式指定库文件；未指定时沿用 WORKBENCH_DB / 默认运行库。
        self.path = Path(path) if path is not None else Path(
            os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3")
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 事务上下文：{"db": 连接, "modules": {模块名: 快照记录}}。
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        """单模块写事务：业务代码在上下文内就地修改 records，退出时统一落库。"""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            token = self.active.set({"db": db, "modules": {module: records}})
            try:
                yield
                self._write(db, module, records)
            finally:
                self.active.reset(token)

    @contextmanager
    def edit_modules(self, *modules: str):
        """多模块写事务：交接流程需要同时改发布单文档与队列记录时使用，原子提交。

        上下文中 yielded 的是 {模块名: 快照记录}，业务代码就地修改后退出即全部 upsert。
        """
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            snapshots = {module: self.read(db, module) for module in modules}
            token = self.active.set({"db": db, "modules": snapshots})
            try:
                yield snapshots
                for module, records in snapshots.items():
                    self._write(db, module, records)
            finally:
                self.active.reset(token)

    @staticmethod
    def _write(db, module, records):
        db.execute(
            "INSERT INTO modules (name, records) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET records = excluded.records",
            (module, json.dumps(records, ensure_ascii=False)),
        )

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active is not None:
            snapshots = active["modules"]
            if module in snapshots:
                return snapshots[module]
            # 同一事务连接内读取其它模块，保证能看到本事务已持有的锁与已提交数据。
            return self.read(active["db"], module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row.get("id") == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                # 交接发布单等专项域在 modules 表中存的是文档对象而非行列表，
                # 不参与通用模块的计数汇总（其看板由 /api/handover/overview 提供）。
                if not isinstance(rows, list):
                    continue
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
