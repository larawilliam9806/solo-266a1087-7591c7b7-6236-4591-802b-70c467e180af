"""巡检 worker：独立于网页服务运行的后台进程。

- 轮询 SQLite 中的 pending 任务，原子认领后执行巡检脚本；
- 脚本的完整输出原样落盘（data/outputs/<task_no>.log），即使网页停机也可事后查看；
- 脚本输出的 `HIT<TAB>相对路径<TAB>行号<TAB>内容` 行同时写入 hits 表，供逐步查看；
- 每 2 秒刷新 heartbeat；worker 被强杀后重启会把残留 running 任务重新排队。
"""
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import storage  # noqa: E402

INSPECT_SCRIPT = os.environ.get(
    "INSPECT_SCRIPT",
    str(Path(__file__).resolve().parent.parent / "scripts" / "inspect_logs.py"),
)
POLL_INTERVAL = float(os.environ.get("WORKER_POLL_INTERVAL", "1"))

_shutdown = threading.Event()


def _handle_signal(signum, _frame):
    print(f"[worker] 收到信号 {signum}，等待当前任务结束后退出…", flush=True)
    _shutdown.set()


class Heartbeat(threading.Thread):
    def __init__(self, task_id: int, pid: int):
        super().__init__(daemon=True)
        self.task_id = task_id
        self.pid = pid
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.wait(2):
            try:
                storage.heartbeat(self.task_id, self.pid)
            except Exception as exc:  # 心跳失败不应杀死 worker
                print(f"[worker] 心跳失败: {exc}", flush=True)


def run_task(task) -> None:
    task_id = task["id"]
    task_no = task["task_no"]
    out_path = Path(task["output_file"])
    params = storage.json.loads(task["params"] or "{}")

    env = os.environ.copy()
    env["INSPECT_DELAY"] = str(params.get("delay", 0.2))
    env["INSPECT_FAIL_AT"] = str(params.get("fail_at", ""))
    env["INSPECT_PATTERN"] = params.get("pattern", "ERROR|FATAL|Exception")
    python = env.get("PYTHON_BIN", sys.executable)

    print(f"[worker] 开始任务 {task_no} 目录={task['log_dir']}", flush=True)
    with out_path.open("ab") as fh:
        fh.write(
            f"[worker] 任务 {task_no} 启动，脚本={INSPECT_SCRIPT}，"
            f"参数={params}\n".encode("utf-8")
        )
        fh.flush()
        hb = Heartbeat(task_id, os.getpid())
        hb.start()
        seq = 0
        try:
            proc = subprocess.Popen(
                [python, "-I", INSPECT_SCRIPT, task["log_dir"]],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                bufsize=0,
            )
            assert proc.stdout is not None
            for raw in iter(proc.stdout.readline, b""):
                fh.write(raw)
                fh.flush()
                try:
                    line = raw.decode("utf-8", errors="replace").rstrip("\n")
                except Exception:
                    continue
                if line.startswith("HIT\t"):
                    parts = line.split("\t", 3)
                    if len(parts) == 4:
                        seq += 1
                        storage.add_hit(
                            task_id, seq, parts[1], int(parts[2]), parts[3]
                        )
            exit_code = proc.wait()
            if exit_code == 0:
                status, error = "done", None
                fh.write(f"[worker] 巡检正常结束，退出码 0，命中 {seq} 行\n".encode())
            else:
                status, error = "failed", f"巡检脚本以退出码 {exit_code} 退出"
                fh.write(
                    f"[worker] 巡检脚本异常退出，退出码 {exit_code}，命中 {seq} 行\n".encode()
                )
            storage.finish_task(task_id, status, exit_code, error)
        except Exception as exc:  # 脚本本身无法启动等
            fh.write(f"[worker] 执行出错: {exc!r}\n".encode("utf-8"))
            storage.finish_task(task_id, "error", None, f"worker 执行异常: {exc!r}")
        finally:
            hb.stop()
            fh.flush()
    print(f"[worker] 任务 {task_no} 结束", flush=True)


def main():
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    storage.init_db()
    reset = storage.reset_interrupted()
    if reset:
        print(f"[worker] 已将 {reset} 个上次中断的 running 任务重新排队", flush=True)
    print(f"[worker] 就绪，巡检脚本: {INSPECT_SCRIPT}", flush=True)

    while not _shutdown.is_set():
        try:
            task = storage.claim_next_task(os.getpid())
        except Exception as exc:
            print(f"[worker] 认领任务失败: {exc}", flush=True)
            _shutdown.wait(POLL_INTERVAL)
            continue
        if task is None:
            _shutdown.wait(POLL_INTERVAL)
            continue
        run_task(task)
    print("[worker] 已退出", flush=True)


if __name__ == "__main__":
    main()
