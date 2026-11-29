"""Flask 网页服务：选择样例日志目录、启动巡检、逐步查看命中错误行与完整输出。

注意：本进程只负责任务的创建/查询，实际巡检由独立的 worker 进程执行，
因此只重启网页服务时，已受理的巡检会继续执行并照常落盘状态与输出。
"""
import json
import os
from pathlib import Path

from flask import (
    Flask,
    abort,
    jsonify,
    render_template,
    request,
    send_file,
    Response,
)

try:  # 作为包运行（waitress app.main:app）
    from . import storage
except ImportError:  # 本地垫片入口 run_local.py
    import storage

LOG_ROOT = Path(os.environ.get("LOG_ROOT", "/logs")).resolve()
MAX_DIR_DEPTH = 6
LOG_SUFFIXES = (".log", ".txt")

app = Flask(__name__)
storage.init_db()


# ---------------------------------------------------------------- 目录浏览
def _resolve_under_root(rel: str) -> Path:
    """把页面传入的相对路径解析为 LOG_ROOT 下的绝对路径，拒绝越界（防穿越）。"""
    rel = (rel or "").strip().lstrip("/")
    target = (LOG_ROOT / rel).resolve()
    if target != LOG_ROOT and LOG_ROOT not in target.parents:
        abort(400, description="路径越界")
    return target


def _has_log_files(directory: Path) -> bool:
    try:
        for entry in directory.iterdir():
            if entry.is_file() and entry.name.endswith(LOG_SUFFIXES):
                return True
    except OSError:
        return False
    return False


def list_log_directories():
    """返回 LOG_ROOT 下所有直接或间接含日志文件的目录（含根目录）。"""
    result = []
    root = LOG_ROOT
    if _has_log_files(root):
        result.append({"rel": "", "name": root.name or "/", "depth": 0})
    base_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        cur = Path(dirpath)
        depth = len(cur.parts) - base_depth
        if depth >= MAX_DIR_DEPTH:
            dirnames[:] = []
        if any(f.endswith(LOG_SUFFIXES) for f in filenames):
            rel = str(cur.relative_to(root)) if cur != root else ""
            if rel:
                result.append({"rel": rel, "name": rel, "depth": depth})
    return result


# ---------------------------------------------------------------- 序列化
def task_to_dict(task, hit_total: int | None = None) -> dict:
    data = dict(task)
    if hit_total is None:
        _, hit_total = storage.list_hits(task["id"], 1, 0)
    data["hit_total"] = hit_total
    try:
        data["params_obj"] = json.loads(task["params"] or "{}")
    except json.JSONDecodeError:
        data["params_obj"] = {}
    return data


# ---------------------------------------------------------------- 页面
@app.get("/")
def index_page():
    dirs = list_log_directories()
    return render_template("index.html", dirs=dirs, log_root=str(LOG_ROOT))


@app.get("/tasks/<task_no>")
def task_page(task_no):
    task = storage.get_task_by_no(task_no)
    if task is None:
        abort(404)
    return render_template("task.html", task_no=task_no)


# ---------------------------------------------------------------- API
@app.get("/api/directories")
def api_directories():
    return jsonify({"log_root": str(LOG_ROOT), "directories": list_log_directories()})


@app.post("/api/tasks")
def api_create_task():
    payload = request.get_json(silent=True) or {}
    rel = (payload.get("log_dir") or "").strip()
    target = _resolve_under_root(rel)
    if not target.is_dir():
        abort(400, description="日志目录不存在")
    if not _has_log_files(target):
        abort(400, description="该目录下没有 .log/.txt 日志文件")

    params = {
        "delay": max(0.0, float(payload.get("delay", 0.2) or 0)),
        "fail_at": max(0, int(payload.get("fail_at", 0) or 0)),
        "pattern": str(payload.get("pattern") or "ERROR|FATAL|Exception"),
    }
    task, created = storage.create_task(str(target), params)
    _, total = storage.list_hits(task["id"], 1, 0)
    resp = jsonify({"created": created, "task": task_to_dict(task, total)})
    resp.status_code = 201 if created else 200
    return resp


@app.get("/api/tasks/latest")
def api_latest_task():
    rel = request.args.get("log_dir", "").strip()
    log_dir = None
    if rel:
        log_dir = str(_resolve_under_root(rel))
    task = storage.get_latest_task(log_dir)
    if task is None:
        return jsonify({"task": None})
    _, total = storage.list_hits(task["id"], 1, 0)
    return jsonify({"task": task_to_dict(task, total)})


@app.get("/api/tasks/<task_no>")
def api_get_task(task_no):
    task = storage.get_task_by_no(task_no)
    if task is None:
        abort(404)
    _, total = storage.list_hits(task["id"], 1, 0)
    return jsonify({"task": task_to_dict(task, total)})


@app.get("/api/tasks/<task_no>/hits")
def api_hits(task_no):
    task = storage.get_task_by_no(task_no)
    if task is None:
        abort(404)
    try:
        limit = min(200, max(1, int(request.args.get("limit", 20))))
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        abort(400, description="分页参数非法")
    rows, total = storage.list_hits(task["id"], limit, offset)
    return jsonify(
        {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [dict(r) for r in rows],
        }
    )


@app.get("/api/tasks/<task_no>/output")
def api_output(task_no):
    """完整输出（含网页停机期间产生的部分），支持 Range 与 ?tail= 增量拉取。"""
    task = storage.get_task_by_no(task_no)
    if task is None:
        abort(404)
    out_path = Path(task["output_file"])
    if not out_path.exists():
        return Response("", mimetype="text/plain; charset=utf-8")
    tail = request.args.get("tail")
    if tail is not None:
        try:
            skip = max(0, int(tail))
        except ValueError:
            abort(400, description="tail 参数非法")
        size = out_path.stat().st_size
        with out_path.open("rb") as fh:
            fh.seek(min(skip, size))
            chunk = fh.read()
        return Response(
            chunk,
            mimetype="text/plain; charset=utf-8",
            headers={"X-Output-Offset": str(min(skip, size)),
                     "X-Output-Size": str(size)},
        )
    return send_file(out_path, mimetype="text/plain; charset=utf-8",
                     conditional=True)


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True})


if __name__ == "__main__":
    # 仅本地调试用；容器内使用 waitress
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
