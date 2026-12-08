"""SQLite 持久化层：釉色余量台账、排窑计划、出窑实况与入账流水。

设计要点
--------
* ``firing_report.kiln_no`` 为主键 => 同一窑号天然只入账一次；
  业务层在入账前再查一次并加进程锁，返回首次记录，绝不重复扣余量。
* 每一条实报片子都写 ``firing_piece``（原样分区/完好情况、本次片号、
  烧成次数与上次片号），并写一条 ``stock_movement``（仅**新片**每片 -1，
  破片同样扣减；复烧片只记实况、不扣余量）。
* 片号 ``piece_no`` 全局唯一；``prev_piece_no`` 用部分唯一索引约束
  “一个旧片号只准接续一次”。旧版本实报在升级时自动补一个
  ``{kiln_no}-OLD-{id}`` 形式的旧片号，并按首次烧成（fire_count=1）处理。
* 已报实况（含原始 JSON 报文）永久保存，后续排窑以这些数据推导
  “已完成对照”和当前余量。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Optional

# 测试可在导入前设置 APP_DB 指向临时库；默认在工作目录 data/kiln.db。
DEFAULT_DB_PATH = os.path.join("data", "kiln.db")
BOOKING_LOCK = threading.RLock()   # 实报入账：查重+扣减原子化，保证同窑号只入一次
PLAN_LOCK = threading.Lock()       # 计划落库：串行化全局窑次序号分配

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS glaze (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    remaining   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plan (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    mode          TEXT NOT NULL,              -- explicit | next
    kiln_prefix   TEXT NOT NULL,
    status        TEXT NOT NULL,              -- complete | partial | all_done
    kiln_count    INTEGER NOT NULL DEFAULT 0,
    request_json  TEXT NOT NULL,
    result_json   TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_kiln (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id     INTEGER NOT NULL REFERENCES plan(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,             -- 本计划内第几窑（1 起）
    kiln_seq    INTEGER NOT NULL UNIQUE,       -- 全局窑次序号
    kiln_no     TEXT NOT NULL,                -- 对外窑号，如 K1 / K2
    UNIQUE(plan_id, seq)
);

CREATE TABLE IF NOT EXISTS plan_piece (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_kiln_id  INTEGER NOT NULL REFERENCES plan_kiln(id) ON DELETE CASCADE,
    zone          INTEGER NOT NULL CHECK (zone IN (1, 2)),
    slot          INTEGER NOT NULL,
    glaze_code    TEXT NOT NULL,
    UNIQUE(plan_kiln_id, zone, slot)
);

CREATE TABLE IF NOT EXISTS firing_report (
    kiln_no            TEXT PRIMARY KEY,      -- 同一窑号只入账一次
    plan_id            INTEGER REFERENCES plan(id) ON DELETE SET NULL,
    note               TEXT NOT NULL DEFAULT '',
    raw_json           TEXT NOT NULL,         -- 原始请求报文，实况照存
    idempotent_replay  INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS firing_piece (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kiln_no       TEXT NOT NULL REFERENCES firing_report(kiln_no) ON DELETE CASCADE,
    zone          INTEGER NOT NULL CHECK (zone IN (1, 2)),
    slot          INTEGER,
    piece_no      TEXT,                       -- 本次片号（旧版数据迁移时补）
    fire_count    INTEGER NOT NULL DEFAULT 1, -- 烧成次数；旧实报按首次=1
    prev_piece_no TEXT,                       -- 复烧时引用的上次片号
    is_legacy     INTEGER NOT NULL DEFAULT 0, -- 升级前的旧实报补号标记
    glaze_code    TEXT NOT NULL,
    intact        INTEGER NOT NULL,
    raw_json      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stock_movement (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kiln_no     TEXT NOT NULL REFERENCES firing_report(kiln_no) ON DELETE CASCADE,
    glaze_code  TEXT NOT NULL,
    delta       INTEGER NOT NULL,             -- 入账扣减为 -1（仅新片）
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_plan_kiln_plan ON plan_kiln(plan_id);
CREATE INDEX IF NOT EXISTS idx_plan_piece_kiln ON plan_piece(plan_kiln_id);
CREATE INDEX IF NOT EXISTS idx_firing_piece_kiln ON firing_piece(kiln_no);
CREATE INDEX IF NOT EXISTS idx_stock_movement_glaze ON stock_movement(glaze_code);
"""

# 旧库升级：firing_piece 的这些列若不存在则补齐。
_PIECE_COLUMNS = (
    ("piece_no", "TEXT"),
    ("fire_count", "INTEGER NOT NULL DEFAULT 1"),
    ("prev_piece_no", "TEXT"),
    ("is_legacy", "INTEGER NOT NULL DEFAULT 0"),
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db_path() -> str:
    return os.environ.get("APP_DB") or DEFAULT_DB_PATH


def connect() -> sqlite3.Connection:
    path = db_path()
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _migrate_piece_table(conn: sqlite3.Connection) -> None:
    """兼容旧库：补列、为旧实报补片号，并建立片号/接续唯一索引。"""
    existing_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(firing_piece)")
    }
    for column, decl in _PIECE_COLUMNS:
        if column not in existing_cols:
            conn.execute(f"ALTER TABLE firing_piece ADD COLUMN {column} {decl}")

    rows = conn.execute(
        "SELECT id, kiln_no, piece_no, fire_count FROM firing_piece ORDER BY id"
    ).fetchall()
    used_numbers = {
        str(row["piece_no"])
        for row in rows
        if row["piece_no"] not in (None, "")
    }
    for row in rows:
        if row["fire_count"] is None or int(row["fire_count"]) < 1:
            conn.execute(
                "UPDATE firing_piece SET fire_count = 1 WHERE id = ?",
                (row["id"],),
            )
        if row["piece_no"] in (None, ""):
            # 旧实报没有片号：补一个稳定、不会与用户片号冲突的合成片号。
            candidate = f"{row['kiln_no']}-OLD-{row['id']}"
            suffix = 0
            while candidate in used_numbers:
                suffix += 1
                candidate = f"{row['kiln_no']}-OLD-{row['id']}-{suffix}"
            used_numbers.add(candidate)
            conn.execute(
                "UPDATE firing_piece SET piece_no = ?, is_legacy = 1 WHERE id = ?",
                (candidate, row["id"]),
            )

    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_firing_piece_no "
        "ON firing_piece(piece_no)"
    )
    # 一个旧片号只准接续一次：prev_piece_no 非空时全局唯一。
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_firing_piece_prev "
        "ON firing_piece(prev_piece_no) WHERE prev_piece_no IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_firing_piece_piece "
        "ON firing_piece(piece_no)"
    )


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        _migrate_piece_table(conn)
        conn.commit()
    finally:
        conn.close()



# ---------------------------------------------------------------------------
# 釉色台账
# ---------------------------------------------------------------------------


def list_glazes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT code, name, remaining, created_at, updated_at "
        "FROM glaze ORDER BY rowid"
    ).fetchall()
    return [dict(r) for r in rows]


def get_glaze_map(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {g["code"]: g for g in list_glazes(conn)}


def upsert_inventory(
    conn: sqlite3.Connection, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """登记/覆盖釉色余量（inventory 接口使用，以本次上报数为准）。"""
    ts = now_iso()
    for item in items:
        conn.execute(
            """
            INSERT INTO glaze(code, name, remaining, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = CASE WHEN excluded.name <> '' THEN excluded.name
                            ELSE glaze.name END,
                remaining = excluded.remaining,
                updated_at = excluded.updated_at
            """,
            (
                item["code"],
                item.get("name") or "",
                int(item["remaining"]),
                ts,
                ts,
            ),
        )
    return list_glazes(conn)


def ensure_glazes_for_plan(
    conn: sqlite3.Connection,
    items: list[dict[str, Any]],
) -> None:
    """排窑时登记釉色：新釉以输入余片数建档；已存在的台账余量不被覆盖。"""
    ts = now_iso()
    for item in items:
        conn.execute(
            """
            INSERT INTO glaze(code, name, remaining, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = CASE WHEN excluded.name <> '' THEN excluded.name
                            ELSE glaze.name END,
                updated_at = excluded.updated_at
            """,
            (
                item["code"],
                item.get("name") or "",
                int(item.get("remaining", 0)),
                ts,
                ts,
            ),
        )


def deduct_piece(
    conn: sqlite3.Connection, glaze_code: str, kiln_no: str
) -> int:
    """一片出窑片子扣 1 余量（完好/破片都扣）。返回扣后余量。"""
    ts = now_iso()
    conn.execute(
        """
        INSERT INTO glaze(code, name, remaining, created_at, updated_at)
        VALUES (?, '', 0, ?, ?)
        ON CONFLICT(code) DO UPDATE SET updated_at = excluded.updated_at
        """,
        (glaze_code, ts, ts),
    )
    conn.execute(
        "UPDATE glaze SET remaining = remaining - 1, updated_at = ? "
        "WHERE code = ?",
        (ts, glaze_code),
    )
    conn.execute(
        "INSERT INTO stock_movement(kiln_no, glaze_code, delta, created_at) "
        "VALUES (?, ?, -1, ?)",
        (kiln_no, glaze_code, ts),
    )
    row = conn.execute(
        "SELECT remaining FROM glaze WHERE code = ?", (glaze_code,)
    ).fetchone()
    return int(row["remaining"])


# ---------------------------------------------------------------------------
# 计划
# ---------------------------------------------------------------------------


def allocate_kiln_seq(conn: sqlite3.Connection, count: int) -> int:
    """返回本批第一个全局窑次序号（K{seq} 全局单调，避免跨计划窑号撞号）。"""
    row = conn.execute("SELECT COALESCE(MAX(kiln_seq), 0) AS m FROM plan_kiln").fetchone()
    return int(row["m"]) + 1


def insert_plan(
    conn: sqlite3.Connection,
    *,
    mode: str,
    kiln_prefix: str,
    status: str,
    kiln_count: int,
    request_json: str,
    result_json: str,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO plan(mode, kiln_prefix, status, kiln_count,
                         request_json, result_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            mode,
            kiln_prefix,
            status,
            kiln_count,
            request_json,
            result_json,
            now_iso(),
        ),
    )
    return int(cur.lastrowid)


def insert_plan_kilns(
    conn: sqlite3.Connection,
    plan_id: int,
    kilns: list[dict[str, Any]],
) -> None:
    for kiln in kilns:
        cur = conn.execute(
            """
            INSERT INTO plan_kiln(plan_id, seq, kiln_seq, kiln_no)
            VALUES (?, ?, ?, ?)
            """,
            (plan_id, kiln["seq"], kiln["kiln_seq"], kiln["kiln_no"]),
        )
        pk_id = int(cur.lastrowid)
        for zone_key in ("zone_1", "zone_2"):
            zone = kiln[zone_key]
            for piece in zone["pieces"]:
                conn.execute(
                    """
                    INSERT INTO plan_piece(plan_kiln_id, zone, slot, glaze_code)
                    VALUES (?, ?, ?, ?)
                    """,
                    (pk_id, zone["zone"], piece["slot"], piece["glaze_code"]),
                )


def get_plan(conn: sqlite3.Connection, plan_id: int) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT * FROM plan WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        return None
    plan = dict(row)
    plan["request"] = json.loads(plan.pop("request_json"))
    plan["result"] = json.loads(plan.pop("result_json"))
    kiln_rows = conn.execute(
        "SELECT * FROM plan_kiln WHERE plan_id = ? ORDER BY seq", (plan_id,)
    ).fetchall()
    kilns = []
    for kr in kiln_rows:
        kiln = dict(kr)
        pieces = conn.execute(
            "SELECT zone, slot, glaze_code FROM plan_piece "
            "WHERE plan_kiln_id = ? ORDER BY zone, slot",
            (kr["id"],),
        ).fetchall()
        kiln["pieces"] = [dict(p) for p in pieces]
        kilns.append(kiln)
    plan["kilns"] = kilns
    return plan


def list_plans(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, mode, kiln_prefix, status, kiln_count, created_at "
        "FROM plan ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 出窑报告
# ---------------------------------------------------------------------------


def get_report_row(
    conn: sqlite3.Connection, kiln_no: str
) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM firing_report WHERE kiln_no = ?", (kiln_no,)
    ).fetchone()


def get_report_pieces(
    conn: sqlite3.Connection, kiln_no: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, kiln_no, zone, slot, piece_no, fire_count, prev_piece_no, "
        "is_legacy, glaze_code, intact, raw_json "
        "FROM firing_piece WHERE kiln_no = ? ORDER BY id",
        (kiln_no,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_piece_by_no(
    conn: sqlite3.Connection, piece_no: str
) -> Optional[dict[str, Any]]:
    row = conn.execute(
        "SELECT id, kiln_no, zone, slot, piece_no, fire_count, prev_piece_no, "
        "glaze_code, intact "
        "FROM firing_piece WHERE piece_no = ?",
        (piece_no,),
    ).fetchone()
    return dict(row) if row is not None else None


def get_successor(
    conn: sqlite3.Connection, prev_piece_no: str
) -> Optional[dict[str, Any]]:
    """返回引用该旧片号的接续记录（若有）。"""
    row = conn.execute(
        "SELECT id, kiln_no, piece_no, fire_count, prev_piece_no "
        "FROM firing_piece WHERE prev_piece_no = ?",
        (prev_piece_no,),
    ).fetchone()
    return dict(row) if row is not None else None


def get_last_firing(
    conn: sqlite3.Connection, piece_no: str
) -> Optional[dict[str, Any]]:
    """同一片号按接续链走到最近一次出窑记录（最新的一条接续）。"""
    current = get_piece_by_no(conn, piece_no)
    if current is None:
        return None
    while True:
        nxt = get_successor(conn, current["piece_no"])
        if nxt is None:
            return current
        current = get_piece_by_no(conn, nxt["piece_no"]) or nxt


def insert_report(
    conn: sqlite3.Connection,
    *,
    kiln_no: str,
    plan_id: Optional[int],
    note: str,
    raw_json: str,
    pieces: list[dict[str, Any]],
) -> None:
    conn.execute(
        """
        INSERT INTO firing_report(kiln_no, plan_id, note, raw_json,
                                  idempotent_replay, created_at)
        VALUES (?, ?, ?, ?, 0, ?)
        """,
        (kiln_no, plan_id, note or "", raw_json, now_iso()),
    )
    for p in pieces:
        conn.execute(
            """
            INSERT INTO firing_piece(kiln_no, zone, slot, piece_no, fire_count,
                                     prev_piece_no, is_legacy, glaze_code,
                                     intact, raw_json)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                kiln_no,
                int(p["zone"]),
                p.get("slot"),
                p["piece_no"],
                int(p["fire_count"]),
                p.get("prev_piece_no"),
                p["glaze_code"],
                1 if p["intact"] else 0,
                json.dumps(p.get("raw", p), ensure_ascii=False),
            ),
        )


def mark_replay(conn: sqlite3.Connection, kiln_no: str) -> None:
    conn.execute(
        "UPDATE firing_report SET idempotent_replay = 1 WHERE kiln_no = ?",
        (kiln_no,),
    )


def list_reports(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT kiln_no, plan_id, note, idempotent_replay, created_at "
        "FROM firing_report ORDER BY rowid"
    ).fetchall()
    out = []
    for r in rows:
        rep = dict(r)
        pieces = get_report_pieces(conn, rep["kiln_no"])
        rep["pieces"] = pieces
        rep["piece_count"] = len(pieces)
        rep["intact_count"] = sum(1 for p in pieces if p["intact"])
        rep["broken_count"] = rep["piece_count"] - rep["intact_count"]
        out.append(rep)
    return out


def completed_pairs(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """从实报推导已完成对照：同窑、同区、烧成次数相同、两片均完好。

    复烧批次里的片子与首次烧成片烧成次数不同，即使同窑同区也不算
    完成对照；旧实报按首次烧成（fire_count=1）处理。
    """
    rows = conn.execute(
        """
        SELECT kiln_no, zone, fire_count, glaze_code
        FROM firing_piece
        WHERE intact = 1
        ORDER BY kiln_no, zone, fire_count, id
        """
    ).fetchall()
    # (kiln_no, zone, fire_count) -> 该组内完好釉色集合
    groups: dict[tuple[str, int, int], set[str]] = {}
    for r in rows:
        key = (r["kiln_no"], int(r["zone"]), int(r["fire_count"] or 1))
        groups.setdefault(key, set()).add(r["glaze_code"])
    done: set[tuple[str, str]] = set()
    for codes in groups.values():
        codes = sorted(codes)
        for i in range(len(codes)):
            for j in range(i + 1, len(codes)):
                a, b = codes[i], codes[j]
                done.add((a, b) if a < b else (b, a))
    return done


def reset_all(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {
        "stock_movement": conn.execute("SELECT COUNT(*) c FROM stock_movement").fetchone()["c"],
        "firing_piece": conn.execute("SELECT COUNT(*) c FROM firing_piece").fetchone()["c"],
        "firing_report": conn.execute("SELECT COUNT(*) c FROM firing_report").fetchone()["c"],
        "plan_piece": conn.execute("SELECT COUNT(*) c FROM plan_piece").fetchone()["c"],
        "plan_kiln": conn.execute("SELECT COUNT(*) c FROM plan_kiln").fetchone()["c"],
        "plan": conn.execute("SELECT COUNT(*) c FROM plan").fetchone()["c"],
        "glaze": conn.execute("SELECT COUNT(*) c FROM glaze").fetchone()["c"],
    }
    conn.execute("DELETE FROM stock_movement")
    conn.execute("DELETE FROM firing_piece")
    conn.execute("DELETE FROM firing_report")
    conn.execute("DELETE FROM plan_piece")
    conn.execute("DELETE FROM plan_kiln")
    conn.execute("DELETE FROM plan")
    conn.execute("DELETE FROM glaze")
    # 片号不再由 AUTOINCREMENT 序列管理，但保留既有清理逻辑。
    conn.execute("DELETE FROM sqlite_sequence")
    return counts
