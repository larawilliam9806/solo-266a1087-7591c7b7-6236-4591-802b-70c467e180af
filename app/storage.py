"""SQLite 持久化层。

网页进程与巡检 worker 进程通过同一个 SQLite 文件共享任务状态，
因此网页服务重启（甚至停机）不会影响 worker 对任务状态的更新。
"""
import sqlite3
import json
import os
import threading
import time
import uuid
from pathlib import Path

_DATA_DIR = Path(os.environ.get("DATA_DIR",
                                Path(__file__).resolve().parent.parent / "data"))
DB_PATH = _DATA_DIR / "inspect.db"
OUTPUT_DIR = _DATA_DIR / "outputs"

ACTIVE_STATUSES = ("pending", "running")
TERMINAL_STATUSES = ("done", "failed", "error")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_no TEXT UNIQUE NOT NULL,
    log_dir TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','running','done','failed','error')),
    exit_code INTEGER,
    error TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    ended_at REAL,
    heartbeat_at REAL,
    pid INTEGER,
    output_file TEXT,
    -- 已确认完整写出的输出字节数：超过该水位的内容可能是写失败时残留的
    -- 截断尾行，网页只展示该水位之内的内容
    output_size INTEGER NOT NULL DEFAULT 0,
    params TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS hits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    file_path TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    content TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(id)
);

-- 同一目录只允许存在一个未结束（pending/running）的巡检任务
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_active_dir
    ON tasks(log_dir) WHERE status IN ('pending','running');
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_hits_task ON hits(task_id, seq);
"""

_local = threading.local()


def get_db() -> sqlite3.Connection:
    """每个线程持有一个独立连接（Flask 多线程请求与 worker 心跳线程都安全）。"""
    conn = getattr(_local, "conn", None)
    if conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return conn


def close_db(_exc=None):
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


def init_db():
    conn = get_db()
    conn.executescript(_SCHEMA)
    # 兼容旧库：缺列时补上
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "params" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN params TEXT NOT NULL DEFAULT '{}'")
    if "output_size" not in cols:
        conn.execute(
            "ALTER TABLE tasks ADD COLUMN output_size INTEGER NOT NULL DEFAULT 0"
        )
    conn.commit()


def new_task_no() -> str:
    return "insp-" + time.strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:8]


def output_path_for(task_no: str) -> Path:
    return OUTPUT_DIR / f"{task_no}.log"


def get_active_task(log_dir: str):
    conn = get_db()
    cur = conn.execute(
        "SELECT * FROM tasks WHERE log_dir=? AND status IN ('pending','running') "
        "ORDER BY id LIMIT 1",
        (log_dir,),
    )
    return cur.fetchone()


def get_task_by_no(task_no: str):
    return get_db().execute("SELECT * FROM tasks WHERE task_no=?", (task_no,)).fetchone()


def get_latest_task(log_dir: str | None = None):
    conn = get_db()
    if log_dir:
        cur = conn.execute(
            "SELECT * FROM tasks WHERE log_dir=? ORDER BY id DESC LIMIT 1", (log_dir,)
        )
    else:
        cur = conn.execute("SELECT * FROM tasks ORDER BY id DESC LIMIT 1")
    return cur.fetchone()


def create_task(log_dir: str, params: dict | None = None):
    """创建巡检任务；若该目录已有未结束任务则直接返回原任务（去重）。"""
    conn = get_db()
    existing = get_active_task(log_dir)
    if existing:
        return existing, False
    task_no = new_task_no()
    out = output_path_for(task_no)
    try:
        conn.execute(
            "INSERT INTO tasks(task_no, log_dir, status, created_at, output_file, params) "
            "VALUES(?,?, 'pending', ?, ?, ?)",
            (task_no, log_dir, time.time(), str(out),
             json.dumps(params or {}, ensure_ascii=False)),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        # 并发下唯一部分索引兜底
        conn.rollback()
        return get_active_task(log_dir), False
    try:
        # 输出文件建不出来不应让任务创建失败：worker 执行时会再次尝试并落失败原因
        out.touch()
    except OSError as exc:
        print(f"[storage] 预建输出文件失败（任务仍会创建）: {exc!r}", flush=True)
    return get_task_by_no(task_no), True


def claim_next_task(pid: int):
    """原子地认领一个最老的 pending 任务并置为 running。"""
    conn = get_db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM tasks WHERE status='pending' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        conn.execute(
            "UPDATE tasks SET status='running', started_at=?, pid=?, heartbeat_at=? "
            "WHERE id=?",
            (time.time(), pid, time.time(), row["id"]),
        )
        # 清理上一次异常中断可能残留的命中记录，重新扫描
        conn.execute("DELETE FROM hits WHERE task_id=?", (row["id"],))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_task_by_no(row["task_no"])


def heartbeat(task_id: int, pid: int, output_size: int | None = None):
    conn = get_db()
    if output_size is None:
        conn.execute(
            "UPDATE tasks SET heartbeat_at=?, pid=? WHERE id=?",
            (time.time(), pid, task_id),
        )
    else:
        conn.execute(
            "UPDATE tasks SET heartbeat_at=?, pid=?, output_size=? WHERE id=?",
            (time.time(), pid, output_size, task_id),
        )
    conn.commit()


def update_output_size(task_id: int, output_size: int):
    """推进已确认完整写出的输出字节水位（只增不减）。"""
    conn = get_db()
    conn.execute(
        "UPDATE tasks SET output_size=? WHERE id=? AND output_size<?",
        (output_size, task_id, output_size),
    )
    conn.commit()


def add_hit(task_id: int, seq: int, file_path: str, line_no: int, content: str):
    conn = get_db()
    conn.execute(
        "INSERT INTO hits(task_id, seq, file_path, line_no, content) "
        "VALUES(?,?,?,?,?)",
        (task_id, seq, file_path, line_no, content),
    )
    conn.commit()


def list_hits(task_id: int, limit: int, offset: int):
    conn = get_db()
    total = conn.execute(
        "SELECT COUNT(*) AS c FROM hits WHERE task_id=?", (task_id,)
    ).fetchone()["c"]
    rows = conn.execute(
        "SELECT * FROM hits WHERE task_id=? ORDER BY seq LIMIT ? OFFSET ?",
        (task_id, limit, offset),
    ).fetchall()
    return rows, total


def finish_task(
    task_id: int,
    status: str,
    exit_code: int | None,
    error: str | None,
    output_size: int | None = None,
):
    conn = get_db()
    if output_size is None:
        conn.execute(
            "UPDATE tasks SET status=?, exit_code=?, error=?, ended_at=?, "
            "heartbeat_at=NULL WHERE id=?",
            (status, exit_code, error, time.time(), task_id),
        )
    else:
        conn.execute(
            "UPDATE tasks SET status=?, exit_code=?, error=?, ended_at=?, "
            "heartbeat_at=NULL, output_size=? WHERE id=?",
            (status, exit_code, error, time.time(), output_size, task_id),
        )
    conn.commit()


def reset_interrupted() -> int:
    """worker 启动时调用：把上次 worker 被强杀而残留在 running 的任务重新排队。"""
    conn = get_db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT id, output_file FROM tasks WHERE status='running'"
        ).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            conn.executemany(
                "UPDATE tasks SET status='pending', pid=NULL, started_at=NULL, "
                "heartbeat_at=NULL, output_size=0 WHERE id=?",
                [(i,) for i in ids],
            )
            conn.executemany("DELETE FROM hits WHERE task_id=?", [(i,) for i in ids])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    # 旧输出与命中一并作废，重新扫描后从头落盘（失败不阻断启动）
    for row in rows:
        try:
            if row["output_file"]:
                with open(row["output_file"], "wb"):
                    pass
        except OSError as exc:
            print(f"[storage] 清空旧输出失败 {row['output_file']}: {exc!r}", flush=True)
    return len(ids)
