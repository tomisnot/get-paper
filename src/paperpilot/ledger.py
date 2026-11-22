"""事件账：唯一日志，mecha `LogSink` 的实现。

事件与业务状态共用 SQLite，可通过 transaction() 参与同一提交。
收藏与草稿试点由 History.transaction 管理业务和事件，其他独立调用仍自行提交。
这里既是 mecha 的 History 落地，
也是项目自己的账本（信号、扫描、投递），两边共用同一个 seq 序列。

记录形状就是 mecha 的 `Event`：`seq / kind / op / target / after / before / actor /
reason / call_id / undoable / operation_id / role`。
"""

from __future__ import annotations

import json
from typing import Any, Iterable

from . import db


class EventLog:
    """只追加的事件表。`append` 是唯一写口。"""

    def __init__(self, conn):
        self.conn = conn

    def transaction(self):
        return self.conn.transaction()

    # ---------------------------------------------------------------- 写
    def append(self, record: dict) -> int:
        """写一条（mecha LogSink.append）。返回落库后的 seq。"""
        cur = self.conn.execute(
            "INSERT INTO events (ts, kind, op, target, after, before, actor, reason,"
            " call_id, undoable, operation_id, role)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(record.get("ts") or db.now_iso()),
                str(record.get("kind") or "history"),
                str(record.get("op") or ""),
                str(record.get("target") or ""),
                _dump(record.get("after")),
                _dump(record.get("before")),
                str(record.get("actor") or ""),
                str(record.get("reason") or ""),
                str(record.get("call_id") or ""),
                _flag(record.get("undoable")),
                str(record.get("operation_id") or ""),
                str(record.get("role") or "action"),
            ))
        # LockedConnection defers commit while a compound command owns the
        # transaction. Legacy plain connections retain their old behaviour.
        if not getattr(self.conn, "_transaction_depth", 0):
            self.conn.commit()
        return int(cur.lastrowid or 0)

    def precheck(self, record: dict) -> None:
        """落地之前的可预见失败：值必须可 JSON 序列化。"""
        for key in ("after", "before"):
            value = record.get(key)
            if value is None:
                continue
            try:
                json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"事件 {key} 不可序列化：{exc}") from exc

    # ---------------------------------------------------------------- 读
    def since(self, seq: int = 0, *, actor: str | None = None, op: str | None = None,
              limit: int | None = None) -> Iterable[dict]:
        where, args = ["seq > ?"], [int(seq)]
        if actor:
            where.append("actor = ?")
            args.append(actor)
        if op:
            where.append("op LIKE ?")
            args.append(f"{op}%")
        sql = f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY seq"
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        rows = self.conn.execute(sql, args).fetchall()
        return [self.to_record(r) for r in rows]

    def last_seq(self) -> int:
        row = self.conn.execute("SELECT COALESCE(MAX(seq), 0) AS s FROM events").fetchone()
        return int(row["s"])

    def read_event_page(self, *, operation_id: str, after_seq: int,
                        before_seq: int | None, newest_first: bool,
                        correlated_only: bool, limit: int) -> list[dict]:
        where, args = ["seq > ?"], [after_seq]
        if before_seq is not None:
            where.append("seq < ?")
            args.append(before_seq)
        if operation_id:
            where.append("operation_id = ?")
            args.append(operation_id)
        elif correlated_only:
            where.append("operation_id <> ''")
        order = "DESC" if newest_first else "ASC"
        rows = self.conn.execute(
            f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY seq {order} LIMIT ?",
            (*args, limit)).fetchall()
        return [self.to_record(row) for row in rows]

    def coverage(self) -> dict:
        row = self.conn.execute(
            "SELECT (SELECT MIN(seq) FROM events) AS first_seq,"
            " (SELECT MAX(seq) FROM events) AS last_seq").fetchone()
        first, last = row["first_seq"], row["last_seq"]
        # The sequence range is cheap to read. It does not certify density.
        complete = True if last is None else False if first > 1 else None
        return {"first_seq": first, "last_seq": last or 0, "complete": complete}

    def state_checkpoint(self) -> tuple[dict[str, Any], int]:
        rows = self.conn.execute("""
            WITH watermark AS (SELECT COALESCE(MAX(seq), 0) AS last_seq FROM events),
                 latest AS (
                     SELECT MAX(seq) AS seq FROM events
                     WHERE kind = 'state' GROUP BY target
                 )
            SELECT last_seq, target, after FROM watermark
            LEFT JOIN latest ON 1 = 1
            LEFT JOIN events ON events.seq = latest.seq
        """).fetchall()
        return ({row["target"]: _load(row["after"]) for row in rows
                 if row["target"] is not None}, rows[0]["last_seq"])

    def command_summary(self, through_seq: int) -> dict:
        row = self.conn.execute("""
            SELECT COUNT(*) AS writes,
                   COUNT(CASE WHEN json_valid(after) THEN
                       CASE WHEN json_type(after, '$.ok') = 'null'
                              OR json_extract(after, '$.ok') IN (0, '')
                            THEN 1 END END) AS failed_writes,
                   (SELECT op FROM events WHERE op GLOB 'command.*' AND seq <= ?
                    ORDER BY seq DESC LIMIT 1) AS last_command
            FROM events WHERE op GLOB 'command.*' AND seq <= ?
        """, (through_seq, through_seq)).fetchone()
        return {"writes": row["writes"], "failed_writes": row["failed_writes"],
                "last_command": (row["last_command"] or "").removeprefix("command.")}

    def recent(self, *, limit: int = 100, op_prefix: str = "", actor: str = "",
               target: str = "", since_seq: int = 0) -> list[dict]:
        where, args = ["seq > ?"], [int(since_seq)]
        if op_prefix:
            where.append("op LIKE ?")
            args.append(f"{op_prefix}%")
        if actor:
            where.append("actor = ?")
            args.append(actor)
        if target:
            where.append("target = ?")
            args.append(target)
        rows = self.conn.execute(
            f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY seq DESC LIMIT ?",
            (*args, int(limit))).fetchall()
        return [self.to_record(r) for r in rows]

    @staticmethod
    def to_record(row) -> dict:
        return {
            "seq": int(row["seq"]), "ts": row["ts"], "kind": row["kind"],
            "op": row["op"], "target": row["target"],
            "after": _load(row["after"]), "before": _load(row["before"]),
            "actor": row["actor"], "reason": row["reason"], "call_id": row["call_id"],
            "undoable": None if row["undoable"] is None else bool(row["undoable"]),
            "operation_id": row["operation_id"], "role": row["role"],
        }


def _dump(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _load(text) -> Any:
    if text is None or text == "":
        return None
    if isinstance(text, (int, float, bool)):
        return text
    try:
        return json.loads(text)
    except ValueError:
        return text


def _flag(value) -> int | None:
    """三态：True/False/None（None = 未声明，不是"不可撤"）。"""
    if value is None:
        return None
    return 1 if value else 0
