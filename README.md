# UPS 低电量停机演练台

值班员演练：UPS 发出低电量告警后，停掉采样入库服务，并查清哪些读数需要补传。
Flask 操作页 + 两路采集器 + 单个 SQLite 入库进程，Docker Compose 启动。

值班员**正常关库后**，还可以在原网页整理本轮 SQLite 库、给数据卷腾空间：
两路各填要保留的笔数，按实际提交顺序留下各路最后几笔、删掉其余读数，
并重建紧凑库文件回收空页；已删读数编号仍保留在本轮已落库清单/台账中。
可设临时空间上限，整理临时文件按长度合计、全程守上限；空间不足或写盘失败时
清理本次临时文件，原库明细仍可查、整理可重试。整理期间也能查明细，每次查询
都看到完整的整理前或整理后结果；页面显示整理前后的库文件字节数。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8080
```

本地直接运行（Python 3.11+）：

```bash
python3 -m pip install -r requirements.txt
python3 app.py          # 默认 8080，可用 PORT / DATA_DIR 覆盖
```

## 演练流程

1. 告警前设置**断电倒计时**、**关库预留时长**、**各路写入延时**（毫秒）。
   关库预留必须小于倒计时；参数只能在告警前修改。
2. 点「触发低电量告警」：两路开始采集，倒计时开始。
3. 告警后仍可对任意一路「试送读数」。
4. 每路可单独「停收」。停收后该路进入排空（DRAINING）并**拒收新读数**。
5. 排空期间可「取消在途写入」：取消的写入即使随后继续执行也**不会落库**。
6. 两路都停收、排空确认、在途写入全部提交或取消后，「确认关库」才可执行。
   若距断电不足关库预留时长，关库被拒；到点仍未关库则报**停机失败**。
7. 页面列出每路：停收时刻、排空确认时刻、已落库读数编号、需补传读数编号、
   在途与已取消读数，以及 SQLite 实际落库条数。

## 关库后整理腾盘（本轮 SQLite 库）

仅在演练状态为「已关库」（正常关库）后，页面「本轮 SQLite 库整理 · 关库后腾盘」
面板可用：

1. 在「采集路 A / B 保留笔数」填入各路要保留的笔数（留空 = 全部保留）。
   系统按 `committed_at, rowid`（即单写进程的实际提交顺序）分组，
   取每路**最后 N 笔**保留，其余删除；可先点「预览保留 / 删除」查看计划。
2. 可选填「临时空间上限（MB）」，默认 64 MB。整理在数据库同目录（即
   Compose 数据卷 `/app/data`）生成唯一的暂存库
   `readings-<代次>.db.reclaim-<op>.tmp`，暂存库及其 `-journal/-wal/-shm`
   等临时文件**按实际文件长度合计**，在建表、每批写入/提交前后与替换前反复
   计量；预计本批增长也计入预检，合计一旦会超过上限即中止。
3. 点「开始整理并回收空页」：后台线程把保留读数写入紧凑暂存库，
   `PRAGMA integrity_check` 与条数核对通过后，用 `os.replace` **原子替换**
   原库。替换前原库始终不变，替换后新库完整就位，因此整理期间的每次
   `/api/readings` 查询都看到完整的整理前或整理后结果。
4. 面板显示整理前/后库文件字节数、实际回收字节、当前临时文件合计与上限；
   下方台账按提交顺序列出本轮全部读数编号，保留的标「保留」、被删的标「已删」。
   两路卡片的「已落库」清单（引擎内存中的本轮台账）同样仍保留已删编号。
5. 若触发临时上限（`temp_limit`）或写盘错误（`write_failed`）：本次暂存文件
   与侧车文件全部删除，原库未被替换、明细照常可查；调整上限或保留笔数后直接
   再次点击即可重试。重复整理时，台账会把历次已删编号继续携带。
6. 「库内读数明细查询」表随时可点；整理进行中页面每 500 ms 自动刷新一次明细。

实现要点见 `reclaim.py` 的 `ReclaimManager`（单任务、后台线程、线程安全状态）。
整理不向库内新增台账表——台账只存在于本次任务记录与页面/引擎清单中，避免台账
自身占用要回收的空间；进程启动时会清扫上次进程遗留的 `*.reclaim-*` 临时文件。

## 关键规则与实现

- `IngestWorker`（`drill.py`）是唯一写 SQLite 的进程（单写线程 + 队列）。
  写入模拟延时期间不持锁，取消可在此时生效；提交前在同一把锁内做最后一次
  取消检查，所以“取消后又继续执行”的写入也不会落库。
- 已提交后再取消会返回失败，读数保留在“已落库”列表，不会伪造补传清单。
- 需补传 = 已受理但未提交的读数（含已取消的写入）。
- 关库条件：两路 STOPPED + 无在途写入 + 剩余时间 ≥ 关库预留。
  超时未关库 → 状态 `failed`（停机失败）。
- 每路读数编号如 `R-A-0001` / `R-B-0001`。

## API（页面同源调用）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 全量状态快照 |
| POST | `/api/configure` | `{countdown_s, close_reserve_s, delays:{collector_a,collector_b}}` |
| POST | `/api/alarm` | 触发告警 |
| POST | `/api/stop/<collector>` | 停收某一路 |
| POST | `/api/push/<collector>` | `{value}` 试送读数（停收后返回 rejected） |
| POST | `/api/cancel/<collector>` | 取消该路在途写入 |
| POST | `/api/close` | 确认关库（条件不满足时拒绝） |
| POST | `/api/fail-fast` | 测试/运维钩子：到点未关库直接判停机失败 |
| POST | `/api/reset` | 换新数据库并重置演练（整理进行中返回 409） |
| GET | `/api/readings` | SQLite 已落库明细 + 状态 |
| GET | `/api/reclaim/status` | 整理状态、前后字节、当前库条数、最近一次任务台账 |
| POST | `/api/reclaim/preview` | `{keep_a, keep_b}`（或 `keep:{...}`）返回各路保留/删除编号计划 |
| POST | `/api/reclaim/run` | `{keep_a, keep_b, temp_limit_bytes?}` 或 `{..., temp_limit_mb?}`；仅 `closed` 可执行，后台整理 |
| GET | `/api/health` | 健康检查 |

## 测试

```bash
python3 -m unittest discover -s tests -v   # 引擎 + 整理管理器 + Flask API 单测，无需浏览器
# 另有联调脚本，需要先启动服务（默认 http://127.0.0.1:8099，可用 DRILL_BASE/RECLAIM_BASE 覆盖）：
python3 tests/e2e_api.py                   # 原停机演练 API 全流程
python3 tests/reclaim_e2e.py               # 关库后腾盘：保留顺序/字节收缩/台账/并发完整快照/
                                           #   临时上限不足清理与重试（39 项检查，仅用标准库）
python3 tests/browser_check.py             # 原停机流程浏览器自检（需 pip install playwright && playwright install chromium）
python3 tests/reclaim_browser.py           # 整理面板网页自检：真实点击预览/整理、字节数、
                                           #   台账标记、明细查询、极小上限失败与重试、JS 异常
```

`tests/test_reclaim.py` 覆盖：各路最后 N 笔的提交顺序选择、重建后字节收缩、
台账保留/已删标记与跨次携带、`temp_limit` 中止后清理+原库完好+重试成功、
`os.replace` 写盘失败注入、忙时拒绝、非法参数、启动残留临时文件清扫。
`tests/test_reclaim_api.py` 用 Flask test client 覆盖 HTTP 接线、关库门禁、
成功/极小上限失败/MB 字段重试与 400/409。

`tests/browser_check.py` 覆盖：参数应用、告警、A 停收后试送被拒、B 仍可试送、
取消在途、排空确认、关库成功/失败横幅、已落库与需补传不重叠、无前端 JS 异常。
`tests/reclaim_browser.py` 覆盖：在真实页面上完成关库→填保留笔数→预览→整理
（断言前后字节与回收量、台账「已删」标记、卡片清单仍含已删编号、明细表条数）
→填 `0.001 MB` 触发临时空间不足（失败横幅/清理提示/原明细仍 14 条）→
调回 64 MB 重试成功（明细 6 条、台账仍含本轮全部编号），并截图
`/tmp/reclaim-success.png`、`/tmp/reclaim-temp-fail.png`、`/tmp/reclaim-retry.png`。

## 未完成 / 已知限制

- SQLite 单文件 + 单写入进程，未做多实例/主备切换。
- 采集器是内置模拟器（定时产生读数），未对接真实仪表协议。
- 倒计时与写入延时均为进程内模拟，不模拟操作系统级断电。
- 关库后服务不再接受新的试送/停收，需 `/api/reset` 开始下一轮演练。
- 整理台账（含已删编号标记）保存在整理任务记录与页面/引擎的本轮清单中，
  进程内全程可见；进程重启按既有设计开启新一轮（启动时清理上代 `readings.db`
  与 `*.reclaim-*` 临时文件）。
- 本仓库交付环境未提供 Docker 守护进程与浏览器，作者在沙箱内用
  `python app.py`（Python 3.11 + Flask 3.1.3）跑通了全部单测与
  `tests/reclaim_e2e.py` 39 项网页 API 自测；`reclaim_browser.py` 与
  `docker compose up` 需在带 Docker/Playwright 的目标环境执行。

## Docker

`Dockerfile` 基于 `python:3.11-slim`，非 root 运行；构建上下文附带
`.dockerignore`（排除 `.git/`、本地 `.selftest/` 虚拟环境、`data/` 与
`__pycache__`），并在镜像内预建并 `chown` `/app/data`，使 Compose 命名卷
首次挂载时继承 `app` 用户属主（SQLite 与整理临时文件均可写）。
`docker-compose.yml` 暴露 8080，数据卷 `drill-data` 持久化 SQLite 与整理
临时文件（同卷保证 `os.replace` 原子替换），健康检查打 `/api/state`。

```bash
docker compose up --build
# 打开 http://localhost:8080 ，走完停机关库后即可在整理面板自测腾盘与临时空间不足
RECLAIM_BASE=http://127.0.0.1:8080 python3 tests/reclaim_e2e.py
RECLAIM_BASE=http://127.0.0.1:8080 python3 tests/reclaim_browser.py
```
