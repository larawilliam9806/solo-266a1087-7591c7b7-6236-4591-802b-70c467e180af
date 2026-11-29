# 日志巡检平台（Flask + 独立 Worker + Docker Compose）

值班员在网页上选择样例日志目录并启动巡检，随后逐条查看命中的错误行及其
文件位置，也可以查看巡检脚本的完整输出。网页服务与巡检执行进程相互独立：
**只重启网页服务时，已受理的巡检会继续执行**；重新打开目录也能找回最近
一次巡检（包括网页停机期间结束的任务），补看停机期间产生的输出。

## 目录结构

```
.
├── app/
│   ├── main.py            # Flask 网页：页面与 REST API
│   ├── worker.py          # 巡检 worker（独立进程/容器，轮询并执行任务）
│   ├── storage.py         # SQLite 持久化（WAL，网页与 worker 共享）
│   ├── templates/         # index.html（目录选择）、task.html（任务详情）
│   ├── static/            # 前端 CSS/JS（轮询、逐条翻页、增量输出）
│   └── _flask_shim.py     # 仅本地无 Flask 时使用的最小兼容垫片（不进容器）
├── scripts/
│   ├── inspect_logs.py    # 样例巡检脚本：可放慢、可中途报错退出
│   └── make_samples.py    # 重新生成 samples/ 样例日志
├── samples/               # 样例日志目录（只读挂载到容器 /logs）
├── tests/
│   └── e2e_failure.py     # 端到端故障演练（仅标准库，python -I 运行）
├── data/                  # 运行期数据（SQLite + 完整输出），git 已忽略
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── run_local.py           # 本地无 Flask 时的网页入口（加载垫片）
└── run_local.sh           # 本地一键启动网页 + worker
```

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

compose 启动两个服务，共用同一镜像和同一个数据卷 `inspector-data`：

| 服务   | 职责                          | 重启策略         |
|--------|-------------------------------|------------------|
| web    | Flask（waitress）网页与 API   | unless-stopped   |
| worker | 轮询任务并执行巡检脚本        | unless-stopped   |

关键设计：**web 与 worker 是两个独立容器**。`docker compose restart web`
只会重启网页，worker 照常执行；任务状态写入共享卷里的 SQLite，完整输出
写入共享卷里的 `data/outputs/<任务号>.log`，网页回来后全部可查。

## 本地运行（机器上没有 Docker / Flask 时）

业务代码基于 Flask 编写；为便于在只有 Python 标准库的环境验证，仓库附带
一个最小 Flask 垫片，行为对 `app/main.py` 透明：

```bash
./run_local.sh                 # 同时启动 worker 与网页
# 或分别启动：
python3 -I app/worker.py
python3 -I run_local.py        # http://127.0.0.1:8000
```

> 垫片仅用于本地测试，容器内使用 `requirements.txt` 中的真实 Flask + waitress。

## 使用流程

1. 首页列出日志根目录下所有含 `.log/.txt` 的目录，并显示每个目录**最近一次
   巡检**的状态与任务号（没有任务号也能从这里找回）。
2. 点击“选择并启动”，可设置：
   - **每行扫描停顿（秒）**：放慢扫描，方便观察实时输出；
   - **第 N 个命中后报错退出**：填写正整数即可模拟脚本中途失败（退出码 3）；
   - **命中正则**：默认 `ERROR|FATAL|Exception`。
3. 进入任务详情页：
   - 任务状态、退出码、错误信息、开始/结束时间、命中总数；
   - 命中错误行逐条浏览（上一条/下一条/跳转，支持键盘 ← →），显示
     `相对文件路径:行号` 和原始行内容；
   - 完整输出区每 1.5 秒增量拉取并自动滚动；任务结束后停止轮询。

## 需求与实现对照

| 需求 | 实现方式 |
|------|----------|
| 网页选目录启动巡检 | `GET /` 列目录；`POST /api/tasks` 创建任务 |
| 逐步查看命中错误行及位置 | worker 解析脚本 `HIT\t文件\t行号\t内容` 协议写入 `hits` 表；`GET /api/tasks/<no>/hits` 分页，前端逐条翻页 |
| 只重启网页，巡检继续 | 巡检在独立 worker 进程/容器执行，网页只读写 SQLite，不执行脚本 |
| 重开目录找回最近一次巡检（哪怕没记住任务号） | `GET /api/tasks/latest?log_dir=...`，首页对每个目录自动查询并给链接 |
| 补看网页停机期间的输出 | 输出由 worker 实时落盘；`GET /api/tasks/<no>/output?tail=<字节偏移>` 支持断点续拉 |
| 同目录巡检未结束时重复启动返回原任务 | 应用层先查 active 任务，DB 层再用部分唯一索引 `(log_dir) WHERE status IN ('pending','running')` 兜底并发 |
| 退出状态和完整输出可查（含停机期间结束的任务） | `tasks.exit_code/status/error/ended_at` 持久化；输出文件与状态均在共享数据卷 |
| 样例脚本可放慢、可中途报错 | `inspect_logs.py` 读取 `INSPECT_DELAY`、`INSPECT_FAIL_AT` 环境变量，失败时退出码 3 |
| worker 崩溃后任务不丢失 | worker 启动时把残留 `running` 任务重置为 `pending` 重新排队（`storage.reset_interrupted`），旧输出与命中一并清空后重扫 |
| 输出文件打不开 / 写失败 / 达到单文件大小上限时不阻塞队列 | worker 捕获输出故障后先 `terminate→wait→kill` 停止并回收扫描脚本，再把当前任务按 `failed` 落库（SQLite 仍可写时），主循环继续认领其它目录的排队任务；上限由 `MAX_OUTPUT_BYTES` 配置（默认 10 MiB，0=不限） |
| 故障后详情页只显示完整输出，截断尾行不展示 | 每个任务持久化“已确认完整写出”的字节水位 `tasks.output_size`，输出 API 只返回水位以内的字节；此前完整写出的日志与命中照常可查，详情页同时展示失败原因 |
| 脚本退出码 0 但结束行写不进去也算失败 | worker 在写结束汇总行时再次检查写入结果，失败则置 `failed` 并在 `error` 字段说明 |

## REST API 摘要

| 方法 | 路径 | 说明 |
|------|------|------|
| GET  | `/api/directories` | 列出可选日志目录 |
| POST | `/api/tasks` | 创建/复用任务，body：`{log_dir, delay, fail_at, pattern}`；响应 `created=false` 表示复用了未结束的原任务 |
| GET  | `/api/tasks/latest?log_dir=` | 某目录（或全局）最近一次任务 |
| GET  | `/api/tasks/<task_no>` | 任务状态、退出码、错误、命中数 |
| GET  | `/api/tasks/<task_no>/hits?limit=&offset=` | 命中行分页 |
| GET  | `/api/tasks/<task_no>/output?tail=<字节>` | 完整输出；带 `tail` 时从字节偏移增量返回 |
| GET  | `/healthz` | 健康检查 |

## 任务状态机

```
pending ──worker 认领──▶ running ──退出码 0 且结束行落盘成功──▶ done
                                  ├──非 0 退出──────────────▶ failed（exit_code/error 可查）
                                  ├──输出文件打不开/写失败/超上限─▶ failed（先回收脚本，队列继续）
                                  └──执行异常───────────────▶ error
worker 启动时：残留 running ──重置──▶ pending（重新扫描）
```

## 输出故障的隔离与可观测性

单个巡检的输出故障不会影响其它目录：

1. worker 写输出前逐行检查 `MAX_OUTPUT_BYTES`（默认 10 MiB），任何
   `open/write/fsync` 失败或超限都转为输出故障；
2. 立即向扫描脚本发 `SIGTERM`，宽限期（`WORKER_STOP_GRACE`，默认 5 秒）
   后 `SIGKILL`，并 `wait()` 回收，杜绝孤儿进程；
3. SQLite 仍可写时任务一定落到终态 `failed`，`error` 字段写明原因
   （打不开、写失败、超上限、结束行写不进等），随后同一 worker 继续
   处理队列里的其它任务；
4. `tasks.output_size` 记录“已确认完整写出（含换行）”的字节水位，
   磁盘上可能残留的截断尾行不会出现在详情页；此前完整写出的日志与
   对应命中照常浏览。

## 端到端故障演练

```bash
python3 -I tests/e2e_failure.py
```

覆盖：正常巡检、输出超上限后队列不阻塞且脚本被回收、输出文件打不开、
退出码 0 但结束行写失败仍判失败、worker 被强杀后重排队。

## 重新生成样例日志

```bash
python3 scripts/make_samples.py
```
