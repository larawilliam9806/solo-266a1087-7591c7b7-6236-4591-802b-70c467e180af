#!/usr/bin/env python3
"""样例日志巡检脚本（仅依赖标准库，建议用 python -I 运行）。

用法:
    python inspect_logs.py <日志目录>

环境变量:
    INSPECT_PATTERN  命中正则，默认 "ERROR|FATAL|Exception"
    INSPECT_DELAY    每扫描一行后的停顿秒数（默认 0，设大便于观察网页实时输出）
    INSPECT_FAIL_AT  扫描到第 N 个命中后以退出码 3 报错退出（默认空=不报错）

输出协议:
    HIT<TAB>相对文件路径<TAB>行号<TAB>原始行内容   —— 命中行（worker 会解析入库）
    其它行是普通进度输出，同样会完整保存在任务输出里。
退出码:
    0  正常结束；非 0（如 3）表示中途失败。
"""
import os
import re
import sys
import time

LOG_SUFFIXES = (".log", ".txt")


def main() -> int:
    if len(sys.argv) != 2:
        print(f"用法: {sys.argv[0]} <日志目录>", file=sys.stderr)
        return 2

    root = sys.argv[1]
    if not os.path.isdir(root):
        print(f"ERROR: 目录不存在或不是目录: {root}", file=sys.stderr)
        return 2

    pattern = re.compile(os.environ.get("INSPECT_PATTERN", "ERROR|FATAL|Exception"))
    delay = float(os.environ.get("INSPECT_DELAY", "0") or 0)
    fail_at_raw = os.environ.get("INSPECT_FAIL_AT", "")
    fail_at = int(fail_at_raw) if fail_at_raw else 0

    print(f"=== 巡检开始: {root} ===")
    print(f"匹配规则: {pattern.pattern}  行延迟: {delay}s  计划在第 {fail_at or '-'} 个命中后失败")

    files = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in sorted(filenames):
            if name.endswith(LOG_SUFFIXES):
                files.append(os.path.join(dirpath, name))
    files.sort()

    if not files:
        print("WARN: 目录下没有找到 .log/.txt 文件")

    hit_count = 0
    for path in files:
        rel = os.path.relpath(path, root)
        print(f"--- 扫描文件: {rel} ---")
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line_no, line in enumerate(fh, start=1):
                    text = line.rstrip("\n")
                    if pattern.search(text):
                        hit_count += 1
                        print(f"HIT\t{rel}\t{line_no}\t{text}", flush=True)
                        if fail_at and hit_count >= fail_at:
                            print(f"FATAL: 模拟巡检故障，达到 {fail_at} 个命中，主动退出",
                                  file=sys.stderr)
                            return 3
                    if delay:
                        time.sleep(delay)
        except OSError as exc:
            print(f"ERROR: 无法读取文件 {rel}: {exc}", file=sys.stderr)
            return 4

    print(f"=== 巡检完成: 共扫描 {len(files)} 个文件，命中 {hit_count} 行 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
