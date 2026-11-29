#!/usr/bin/env python3
"""重新生成 samples/ 下的样例日志。

样例目录结构（页面上每个含 .log 的目录都可被选中巡检）:
    samples/
        service-a/app.log
        service-b/gateway.log
        batch/job.txt
        overview.log
"""
import os
import random

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "samples")

LAYOUT = {
    "service-a/app.log": [
        "INFO  启动订单服务 v2.4.1",
        "INFO  连接数据库成功",
        "WARN  缓存命中率偏低 71%",
        "ERROR 下游支付接口超时 orderId=88213",
        "INFO  重试支付接口成功 orderId=88213",
        "ERROR 空指针异常 NullPointerException at OrderService.java:142",
        "INFO  健康检查通过",
        "ERROR 数据库连接池耗尽 active=50 max=50",
        "INFO  订单量 1203 笔",
    ],
    "service-b/gateway.log": [
        "INFO  网关注册完成",
        "ERROR 上游 502 path=/api/profile",
        "WARN  限流触发 client=10.0.0.5",
        "FATAL 网关进程崩溃，准备重启",
        "INFO  网关重启完成",
        "Exception in thread netty-worker: java.io.IOException: 连接被对端重置",
        "INFO  路由表已刷新",
    ],
    "batch/job.txt": [
        "INFO  批处理任务开始",
        "INFO  读取分片 1/4",
        "ERROR 分片 2 解析失败 recordId=aa-778",
        "INFO  跳过坏记录继续",
        "INFO  读取分片 3/4",
        "ERROR 分片 4 写入 HDFS 失败，重试 1/3",
        "INFO  重试成功",
        "INFO  批处理任务结束",
    ],
    "overview.log": [
        "INFO  集群巡检汇总",
        "WARN  磁盘使用率 82% node-3",
        "ERROR 节点 node-7 心跳丢失",
        "INFO  自动拉起 node-7 成功",
        "INFO  汇总完成",
    ],
}


def main():
    random.seed(42)
    for rel, base_lines in LAYOUT.items():
        path = os.path.normpath(os.path.join(ROOT, rel))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lines = []
        for i, msg in enumerate(base_lines):
            ts = f"2026-11-29 09:{(i * 7) % 60:02d}:{(i * 13) % 60:02d}"
            lines.append(f"{ts} {msg}")
        # 填充一些普通行，让扫描过程更明显
        padded = []
        for line in lines:
            padded.append(line)
            if random.random() < 0.5:
                padded.append(f"{line[:19]} DEBUG 常规心跳计数={random.randint(1000, 9999)}")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(padded) + "\n")
        print(f"写入 {path}（{len(padded)} 行）")


if __name__ == "__main__":
    main()
