"""巡检 worker：独立于网页服务运行的后台进程。

- 轮询 SQLite 中的 pending 任务，原子认领后执行巡检脚本；
- 脚本的完整输出原样落盘（data/outputs/<task_no>.log），即使网页停机也可事后查看；
- 脚本输出的 `HIT<TAB>相对路径<TAB>行号<TAB>内容` 行同时写入 hits 表，供逐步查看；
- 每 2 秒刷新 heartbeat；worker 被强杀后重启会把残留 running 任务重新排队；
- 输出文件打不开或写到单文件大小上限（MAX_OUTPUT_BYTES）时：
  先停止并回收巡检脚本，再把当前任务按失败落库（SQLite 仍可写时），
  随后继续处理其它目录的排队任务，单个任务的故障不会阻塞队列。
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
# 单个任务输出文件的字节上限；0 表示不限制。默认 10 MiB。
MAX_OUTPUT_BYTES = max(0, int(os.environ.get("MAX_OUTPUT_BYTES", str(10 * 1024 * 1024))))
# 停止巡检脚本时等待其退出的秒数，超时后 SIGKILL 强杀。
STOP_GRACE_SECONDS = float(os.environ.get("WORKER_STOP_GRACE", "5"))

_shutdown = threading.Event()


def _handle_signal(signum, _frame):
    print(f"[worker] 收到信号 {signum}，等待当前任务结束后退出…", flush=True)
    _shutdown.set()


class OutputFailure(Exception):
    """输出文件无法继续写入（打开失败/写失败/超过单文件大小上限）。"""


def _stop_process(proc: subprocess.Popen) -> int | None:
    """终止并回收巡检脚本，返回退出码（已结束时为实际退出码，强杀时为 None）。"""
    if proc.poll() is not None:
        return proc.returncode
    try:
        proc.terminate()
    except ProcessLookupError:
        return proc.poll()
    try:
        return proc.wait(timeout=STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        proc.wait()
        return None


class Heartbeat(threading.Thread):
    def __init__(self, task_id: int, pid: int, get_output_size):
        super().__init__(daemon=True)
        self.task_id = task_id
        self.pid = pid
        self.get_output_size = get_output_size
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.wait(2):
            try:
                storage.heartbeat(self.task_id, self.pid, self.get_output_size())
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

    proc = None
    safe_size = 0  # 已确认完整写出（含换行）的字节水位，截断尾行不计入
    seq = 0
    hb = None
    failed_reason: str | None = None
    exit_code: int | None = None
    stop_note_written = False

    try:
        try:
            fh = out_path.open("ab")
        except OSError as exc:
            # 输出文件根本打不开：无需启动脚本，直接按失败落库
            raise OutputFailure(f"无法打开输出文件 {out_path}：{exc!r}") from exc

        with fh:
            try:
                safe_size = fh.tell()

                def _write_line(raw: bytes) -> None:
                    """写一整行；任何写失败或超过大小上限都转成 OutputFailure。"""
                    nonlocal safe_size
                    if MAX_OUTPUT_BYTES and safe_size + len(raw) > MAX_OUTPUT_BYTES:
                        raise OutputFailure(
                            f"输出达到单文件大小上限 {MAX_OUTPUT_BYTES} 字节，"
                            f"当前已完整写出 {safe_size} 字节"
                        )
                    fh.write(raw)
                    fh.flush()
                    os.fsync(fh.fileno())
                    safe_size += len(raw)

                _write_line(
                    f"[worker] 任务 {task_no} 启动，脚本={INSPECT_SCRIPT}，"
                    f"参数={params}\n".encode("utf-8")
                )
            except OutputFailure:
                raise
            except OSError as exc:
                raise OutputFailure(
                    f"写入输出文件失败 {out_path}：{exc!r}"
                ) from exc

            hb = Heartbeat(task_id, os.getpid(), lambda: safe_size)
            hb.start()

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
                    try:
                        _write_line(raw)
                    except OutputFailure:
                        failed_reason = (
                            f"输出写入失败，巡检已中止：{sys.exc_info()[1]}"
                        )
                        break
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
            except OutputFailure:
                failed_reason = f"输出写入失败，巡检已中止：{sys.exc_info()[1]}"
            except OSError as exc:  # 脚本本身无法启动、管道异常等
                raise OutputFailure(
                    f"启动/读取巡检脚本失败：{exc!r}"
                ) from exc

            # 输出故障时先停止并回收仍在运行的扫描脚本
            if failed_reason is not None:
                exit_code = _stop_process(proc)
                proc = None
                note = (
                    f"[worker] {failed_reason}；已停止巡检脚本"
                    f"（退出码 {exit_code if exit_code is not None else 'SIGKILL'}），"
                    f"此前完整输出 {safe_size} 字节，命中 {seq} 行\n"
                )
                try:
                    fh.write(note.encode("utf-8"))
                    fh.flush()
                    os.fsync(fh.fileno())
                    safe_size += len(note.encode("utf-8"))
                    stop_note_written = True
                except OSError:
                    # 连故障说明都写不进去：原因仍记录在 SQLite 的 error 字段中
                    pass
            else:
                exit_code = proc.wait()

            # 把最新水位先落库，再写结束行
            try:
                storage.update_output_size(task_id, safe_size)
            except Exception as exc:
                print(f"[worker] 输出水位落库失败: {exc}", flush=True)

            if failed_reason is None:
                if exit_code == 0:
                    summary = f"[worker] 巡检正常结束，退出码 0，命中 {seq} 行\n".encode()
                else:
                    summary = (
                        f"[worker] 巡检脚本异常退出，退出码 {exit_code}，"
                        f"命中 {seq} 行\n".encode()
                    )
                try:
                    _write_line(summary)
                except OutputFailure as exc:
                    # 即使脚本以 0 退出，结束行写不进去也必须判定巡检失败
                    failed_reason = (
                        f"巡检结果无法写入输出文件，按失败处理：{exc}"
                    )
                    stop_note_written = False

            try:
                storage.update_output_size(task_id, safe_size)
            except Exception as exc:
                print(f"[worker] 输出水位落库失败: {exc}", flush=True)

            if failed_reason is not None:
                error_msg = failed_reason
                if not stop_note_written:
                    error_msg += "（故障说明也未能写入输出文件，仅此处可查）"
                storage.finish_task(
                    task_id, "failed", exit_code, error_msg, safe_size
                )
            elif exit_code == 0:
                storage.finish_task(task_id, "done", 0, None, safe_size)
            else:
                storage.finish_task(
                    task_id,
                    "failed",
                    exit_code,
                    f"巡检脚本以退出码 {exit_code} 退出",
                    safe_size,
                )
    except OutputFailure as exc:
        reason = f"输出文件故障导致巡检失败：{exc}"
        print(f"[worker] 任务 {task_no} 输出故障: {reason}", flush=True)
        if proc is not None:
            exit_code = _stop_process(proc)
        if hb is not None:
            hb.stop()
        # SQLite 仍可写时必须把出错的巡检结束掉，详情页据此展示失败原因
        try:
            storage.finish_task(task_id, "failed", exit_code, reason, safe_size)
        except Exception as db_exc:
            print(
                f"[worker] 任务 {task_no} 失败状态无法落库（SQLite 不可写？）: "
                f"{db_exc!r}",
                flush=True,
            )
    except Exception as exc:  # 兜底：任何意外都不能让 worker 主循环退出
        print(f"[worker] 任务 {task_no} 执行异常: {exc!r}", flush=True)
        if proc is not None:
            _stop_process(proc)
        if hb is not None:
            hb.stop()
        try:
            storage.finish_task(
                task_id, "error", None, f"worker 执行异常: {exc!r}", safe_size
            )
        except Exception as db_exc:
            print(f"[worker] 异常状态无法落库: {db_exc!r}", flush=True)
    finally:
        if hb is not None:
            hb.stop()
    print(f"[worker] 任务 {task_no} 结束", flush=True)


def main():
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    storage.init_db()
    reset = storage.reset_interrupted()
    if reset:
        print(f"[worker] 已将 {reset} 个上次中断的 running 任务重新排队", flush=True)
    print(
        f"[worker] 就绪，巡检脚本: {INSPECT_SCRIPT}，"
        f"单输出上限: {MAX_OUTPUT_BYTES or '不限'} 字节",
        flush=True,
    )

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
        # 单任务故障必须被 run_task 内部消化，保证其它目录的排队任务继续执行
        try:
            run_task(task)
        except Exception as exc:  # noqa: BLE001 双保险
            print(f"[worker] 任务 {task['task_no']} 未捕获异常: {exc!r}", flush=True)
    print("[worker] 已退出", flush=True)


if __name__ == "__main__":
    main()
