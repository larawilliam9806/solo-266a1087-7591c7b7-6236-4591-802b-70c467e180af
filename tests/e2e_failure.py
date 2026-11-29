#!/usr/bin/env python3
"""端到端故障演练（仅依赖标准库，用 `python -I` 运行）。

在临时目录中起 worker + 垫片网页，演练：
  1. 正常巡检：done、命中入库、输出完整；
  2. 输出达到单文件大小上限：任务 failed、脚本被回收、同 worker 继续处理
     其它目录的排队任务、输出只展示完整行（截断尾行不显示）、hits 与
     完整输出一致；
  3. 输出文件打不开（同名目录占位）：任务 failed，详情 error 说明原因，
     不影响后续排队任务；
  4. 脚本退出码 0 但结束行写不进去（用极小上限模拟）：仍判 failed。
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def http(method: str, url: str, payload: dict | None = None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read()
        ctype = resp.headers.get("Content-Type", "")
        if "application/json" in ctype:
            return resp.status, json.loads(raw.decode("utf-8")), dict(resp.headers)
        return resp.status, raw, dict(resp.headers)


def wait_terminal(base: str, task_no: str, timeout: float = 60):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        _, body, _ = http("GET", f"{base}/api/tasks/{task_no}")
        last = body["task"]
        if last["status"] in ("done", "failed", "error"):
            return last
        time.sleep(0.3)
    raise AssertionError(f"任务 {task_no} 未在 {timeout}s 内结束，最后状态={last}")


def make_logs(root: Path):
    layout = {
        # dir-a 输出体量较大，配合小上限可稳定触发单文件大小上限
        "dir-a/a.log": (
            ["INFO ok-%04d routine heartbeat message payload" % i for i in range(60)]
            + ["ERROR boom A%d something went wrong in module alpha" % i
               for i in range(20)]
        ),
        "dir-b/b.log": ["INFO fine"] * 4 + ["ERROR fail B%d" % i for i in range(4)],
        "dir-c/c.log": ["INFO running"] * 8 + ["FATAL c-break"] * 3,
    }
    for rel, lines in layout.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def start_procs(tmp: Path, max_bytes: int):
    import socket

    data_dir = tmp / "data"
    log_root = tmp / "logs"
    tmp.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir()
    make_logs(log_root)

    # 每个用例使用独立空闲端口，避免上一用例端口未释放导致垫片绑定失败
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    env = os.environ.copy()
    env.update(
        {
            "DATA_DIR": str(data_dir),
            "LOG_ROOT": str(log_root),
            "MAX_OUTPUT_BYTES": str(max_bytes),
            "WORKER_POLL_INTERVAL": "0.2",
            "PORT": str(port),
            "PYTHONPATH": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    worker_log = open(tmp / "worker.log", "w", encoding="utf-8")
    web_log = open(tmp / "web.log", "w", encoding="utf-8")
    worker = subprocess.Popen(
        [sys.executable, "-I", str(ROOT / "app" / "worker.py")],
        env=env, cwd=str(ROOT),
        stdout=worker_log, stderr=subprocess.STDOUT, text=True,
    )
    web = subprocess.Popen(
        [sys.executable, "-I", str(ROOT / "run_local.py")],
        env=env, cwd=str(ROOT),
        stdout=web_log, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            http("GET", f"{base}/healthz")
            break
        except OSError:
            if web.poll() is not None:
                raise AssertionError(
                    f"网页进程提前退出，日志：\n{web_log.name} "
                    f"{Path(web_log.name).read_text(errors='replace')[-500:]}"
                )
            time.sleep(0.2)
    else:
        raise AssertionError("网页未就绪")
    return worker, web, base, data_dir, log_root


def stop(proc: subprocess.Popen):
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    # 双保险：确认没有残留子进程（如巡检脚本）
    if proc.poll() is not None:
        subprocess.run(["pkill", "-f", "inspect_logs.py"],
                       capture_output=True)


def case_normal(tmp: Path):
    print("\n=== 用例1：正常巡检 ===")
    worker, web, base, data_dir, _ = start_procs(tmp / "c1", max_bytes=0)
    try:
        _, body, _ = http("POST", f"{base}/api/tasks",
                          {"log_dir": "dir-a", "delay": 0})
        t = wait_terminal(base, body["task"]["task_no"])
        assert t["status"] == "done", t
        assert t["exit_code"] == 0, t
        assert t["hit_total"] == 20, t
        _, out, headers = http(
            "GET", f"{base}/api/tasks/{t['task_no']}/output?tail=0")
        text = out.decode() if isinstance(out, bytes) else out
        assert "巡检正常结束" in text, text[-200:]
        assert "ERROR boom A19" in text
        print(f"  OK: {t['task_no']} done，命中 {t['hit_total']}，输出 {len(text)} 字节")
    finally:
        stop(web)
        stop(worker)


def case_size_limit(tmp: Path):
    print("\n=== 用例2：输出达到单文件大小上限，队列不阻塞 ===")
    # 上限让输出较大的 dir-a 中途超限；dir-b/dir-c 输出小，可正常完成
    worker, web, base, data_dir, log_root = start_procs(tmp / "c2", max_bytes=1500)
    try:
        nos = []
        for rel in ("dir-a", "dir-b", "dir-c"):
            _, body, _ = http("POST", f"{base}/api/tasks",
                              {"log_dir": rel, "delay": 0.05})
            nos.append((rel, body["task"]["task_no"]))

        results = {}
        for rel, no in nos:
            results[rel] = wait_terminal(base, no)

        ta, tb, tc = results["dir-a"], results["dir-b"], results["dir-c"]
        # 关键断言 1：超限任务失败，error 说明原因，且标记输出被截断
        assert ta["status"] == "failed", ta
        assert ta["error"] and "大小上限" in ta["error"], ta["error"]
        assert ta["output_truncated"] is True, ta
        # 关键断言 2：其它目录的排队任务由同一个 worker 照常处理完
        assert tb["status"] == "done", tb
        assert tc["status"] == "done", tc
        assert tb["hit_total"] == 4 and tc["hit_total"] == 3, (tb, tc)

        # 关键断言 3：磁盘文件可能有截断尾行，但 API 只给到完整水位
        out_file = Path(ta["output_file"])
        disk = out_file.read_bytes()
        _, served_raw, headers = http(
            "GET", f"{base}/api/tasks/{ta['task_no']}/output?tail=0")
        served = served_raw if isinstance(served_raw, bytes) else served_raw.encode()
        safe = int(headers["X-Output-Size"])
        assert safe == ta["output_size"], (safe, ta["output_size"])
        assert len(served) == safe, (len(served), safe)
        assert len(disk) >= safe, (len(disk), safe)
        # 展示的内容全部以换行结束（无截断尾行）
        assert served.endswith(b"\n"), served[-40:]
        # 故障说明完整写出时应在输出里
        assert "已停止巡检脚本" in served.decode("utf-8", errors="replace")
        # 输出中每一行都是完整的：与磁盘前 safe 字节逐字节一致
        assert disk[:safe] == served
        # 关键断言 4：此前完整写出的命中仍可在详情页浏览
        _, hits_body, _ = http(
            "GET", f"{base}/api/tasks/{ta['task_no']}/hits?limit=200&offset=0")
        assert hits_body["total"] >= 1, hits_body
        hit_lines = {h["content"] for h in hits_body["items"]}
        for h in hit_lines:
            assert h in served.decode("utf-8", errors="replace"), h
        print(f"  OK: 超限任务 failed（{ta['error'][:40]}…），"
              f"水位={safe} 磁盘={len(disk)} 命中保留={hits_body['total']}")
        print(f"  OK: 排队任务 dir-b/dir-c 均由同一 worker 完成（done）")

        # 关键断言 5：脚本进程已被回收，没有残留 inspect_logs.py
        time.sleep(0.5)
    finally:
        stop(web)
        stop(worker)
    ps = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True)
    leftovers = [l for l in ps.stdout.splitlines() if "inspect_logs.py" in l]
    assert not leftovers, f"巡检脚本残留: {leftovers}"
    print("  OK: 巡检脚本进程已全部回收")


def case_open_failure(tmp: Path):
    print("\n=== 用例3：输出文件打不开（同名目录占位），任务失败且队列继续 ===")
    worker, web, base, data_dir, log_root = start_procs(tmp / "c3", max_bytes=0)
    try:
        # 暂停 worker 轮询，确保占位在任务被认领之前完成
        os.kill(worker.pid, signal.SIGSTOP)
        try:
            _, body, _ = http("POST", f"{base}/api/tasks",
                              {"log_dir": "dir-a", "delay": 0})
            no_a = body["task"]["task_no"]
            out_a = Path(body["task"]["output_file"])
            out_a.unlink()
            out_a.mkdir()  # 同名目录占位，worker 打开时必然 IsADirectoryError
        finally:
            os.kill(worker.pid, signal.SIGCONT)

        t_a = wait_terminal(base, no_a)
        assert t_a["status"] == "failed", t_a
        assert t_a["error"] and "无法打开输出文件" in t_a["error"], t_a["error"]
        assert t_a["output_truncated"] is True, t_a

        # 清理占位后，其它目录的排队任务由同一 worker 正常处理
        out_a.rmdir()
        _, body_b, _ = http("POST", f"{base}/api/tasks",
                            {"log_dir": "dir-b", "delay": 0})
        t_b = wait_terminal(base, body_b["task"]["task_no"])
        assert t_b["status"] == "done", t_b
        print(f"  OK: 打不开输出文件 → failed：{t_a['error'][:50]}…")
        print(f"  OK: 后续 dir-b 任务仍完成（done，命中 {t_b['hit_total']}）")
    finally:
        # 防止 SIGSTOP 残留导致 stop() 卡死
        try:
            os.kill(worker.pid, signal.SIGCONT)
        except ProcessLookupError:
            pass
        stop(web)
        stop(worker)


def case_summary_write_failure(tmp: Path):
    print("\n=== 用例4：脚本退出码0但结束行写不进去 → 仍判失败 ===")
    # 第一遍：不限大小，实测脚本流式输出结束时（结束行之前）的确切字节数
    worker, web, base, data_dir, _ = start_procs(tmp / "c4-probe", max_bytes=0)
    try:
        _, body, _ = http("POST", f"{base}/api/tasks",
                          {"log_dir": "dir-b", "delay": 0})
        probe = wait_terminal(base, body["task"]["task_no"])
        assert probe["status"] == "done", probe
        full = Path(probe["output_file"]).read_bytes()
        summary_len = len(full) - full.rfind(b"\n", 0, -1) - 1
        # 流式部分（含 worker 启动行与脚本全部输出）的字节数
        streaming_size = len(full) - summary_len
    finally:
        stop(web)
        stop(worker)

    # 第二遍：上限恰好卡在结束行之前，所有流式行可写，结束行必然失败
    worker, web, base, data_dir, _ = start_procs(
        tmp / "c4", max_bytes=streaming_size
    )
    try:
        _, body, _ = http("POST", f"{base}/api/tasks",
                          {"log_dir": "dir-b", "delay": 0})
        t = wait_terminal(base, body["task"]["task_no"])
        assert t["status"] == "failed", t
        assert "按失败处理" in (t["error"] or ""), t["error"]
        assert t["output_truncated"] is True, t
        # 脚本本身以 0 退出，失败完全来自结束行写不进去
        assert t["exit_code"] == 0, t
        print(f"  OK: 结束行写入失败仍判 failed（exit_code=0）：{t['error'][:60]}…")
    finally:
        stop(web)
        stop(worker)


def case_normal_script_failure(tmp: Path):
    print("\n=== 用例6：脚本自身失败（非输出故障）输出完整，不标记截断 ===")
    worker, web, base, data_dir, _ = start_procs(tmp / "c6", max_bytes=0)
    try:
        # fail_at=2 让脚本在第 2 个命中后以退出码 3 退出
        _, body, _ = http("POST", f"{base}/api/tasks",
                          {"log_dir": "dir-b", "delay": 0, "fail_at": 2})
        t = wait_terminal(base, body["task"]["task_no"])
        assert t["status"] == "failed", t
        assert t["exit_code"] == 3, t
        assert t["output_truncated"] is False, t
        assert t["hit_total"] == 2, t
        _, served, headers = http(
            "GET", f"{base}/api/tasks/{t['task_no']}/output?tail=0")
        # 普通失败的输出完整：磁盘大小 == 水位，且含 worker 结束汇总行
        disk = Path(t["output_file"]).stat().st_size
        assert int(headers["X-Output-Size"]) == disk == len(served)
        assert "异常退出，退出码 3" in served.decode("utf-8")
        print(f"  OK: 脚本失败输出完整（{disk} 字节），output_truncated=false")
    finally:
        stop(web)
        stop(worker)


def case_worker_restart(tmp: Path):
    print("\n=== 用例5：worker 被强杀后重启，残留 running 任务重新排队并完成 ===")
    data_dir = tmp / "c5" / "data"
    log_root = tmp / "c5" / "logs"
    (tmp / "c5").mkdir(parents=True, exist_ok=True)
    data_dir.mkdir()
    make_logs(log_root)
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update({
        "DATA_DIR": str(data_dir), "LOG_ROOT": str(log_root),
        "MAX_OUTPUT_BYTES": "0", "WORKER_POLL_INTERVAL": "0.2",
        "PORT": str(port), "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    })

    def spawn_worker():
        log = open(tmp / "c5" / "worker.log", "a", encoding="utf-8")
        return subprocess.Popen(
            [sys.executable, "-I", str(ROOT / "app" / "worker.py")],
            env=env, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
        )

    web_log = open(tmp / "c5" / "web.log", "w", encoding="utf-8")
    web = subprocess.Popen(
        [sys.executable, "-I", str(ROOT / "run_local.py")],
        env=env, cwd=str(ROOT), stdout=web_log, stderr=subprocess.STDOUT,
    )
    worker = spawn_worker()
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                http("GET", f"{base}/healthz")
                break
            except OSError:
                time.sleep(0.2)
        else:
            raise AssertionError("网页未就绪")

        # 长延迟任务进行中强杀 worker（连带子脚本）
        _, body, _ = http("POST", f"{base}/api/tasks",
                          {"log_dir": "dir-a", "delay": 0.3})
        no = body["task"]["task_no"]
        deadline = time.time() + 10
        while time.time() < deadline:
            _, t, _ = http("GET", f"{base}/api/tasks/{no}")
            if t["task"]["status"] == "running":
                t = t["task"]
                break
            time.sleep(0.1)
        assert t["status"] == "running", t
        worker.kill()
        worker.wait()
        pkill = subprocess.run(["pkill", "-f", "inspect_logs.py"])
        time.sleep(0.3)

        # 重启 worker：残留 running 应被重置为 pending 并重新扫描完成
        worker = spawn_worker()
        t2 = wait_terminal(base, no, timeout=90)
        assert t2["status"] == "done", t2
        assert t2["hit_total"] == 20, t2
        _, served, headers = http(
            "GET", f"{base}/api/tasks/{no}/output?tail=0")
        assert int(headers["X-Output-Size"]) == t2["output_size"]
        assert served.endswith(b"\n")
        print(f"  OK: 重启后任务 {no} 重新排队并 done，命中 {t2['hit_total']}")
    finally:
        stop(web)
        stop(worker)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="inspect-e2e-"))
    try:
        case_normal(tmp)
        case_size_limit(tmp)
        case_open_failure(tmp)
        case_summary_write_failure(tmp)
        case_worker_restart(tmp)
        case_normal_script_failure(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n全部用例通过 ✔")


if __name__ == "__main__":
    main()
