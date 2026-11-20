# PostgreSQL 行锁演练台

值班演练页：当一个 `UPDATE` 被 PostgreSQL 行锁挂住时，从网页上找出**真实**的持锁者，
并只解除本演练造成的这一次阻塞。

## 功能

- **真实数据库会话**：每轮演练在 PostgreSQL 中创建两个连接
  - 持锁会话：`BEGIN` 后执行 `SELECT ... FOR UPDATE` 锁住演练行（`idle in transaction`）；
  - 受阻更新：另一连接执行 `UPDATE lock_drill_row …`，被行锁挂住。
- **页面展示**：两端 PID、`backend_start`（会话启动时间）、事务开始时间、当前状态、
  `wait_event_type/wait_event`、`pg_blocking_pids()` 给出的**实际阻塞者**、
  双方持有的锁及阻塞关系明细表。
- **安全解除**
  - 只在「当前演练状态为 blocked，且数据库刚确认 `holder_pid ∈ pg_blocking_pids(waiter_pid)`」
    时开放按钮；
  - 提交时用**单条 SQL**（`_TERMINATE_IF_STILL_BLOCKING_SQL`）原子地复核
    「原会话仍存活（pid + backend_start + 记录中的 application_name）且仍阻塞原更新」，
    复核通过才 `pg_terminate_backend`，因此 pid 复用、会话改名、阻塞关系变化都不会误杀。
  - 页面令牌与轮次一一对应：旧页面（会话结束、服务重启、开始新一轮后）提交会被
    403/410 拒绝，绝不会关闭新会话。
- **以真实结果判定**：解锁后等待受阻连接真实执行 `COMMIT`；判定只看
  `UPDATE ... RETURNING` + `COMMIT` 的结果，并用独立连接复核行值。
  - 终止失败、命令返回成功但 `COMMIT` 未完成、或仍存在其他阻塞者时，判定为
    **未恢复**，并列出当前阻塞者。
  - 重复提交返回同一判定，不会再次终止任何会话。
- **清理**：`结束本轮演练`、开始新一轮、服务关闭都会按身份三元组终止本演练的两个会话；
  启动时清理上一进程遗留的 `lockdrill:drill:*` 会话。

## 运行（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

`docker compose` 会启动 PostgreSQL 16 与 Web 应用。Web 服务固定单 worker，
因为演练会话与页面令牌保存在进程内（会话本身在 PostgreSQL 中）。

## 本地运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export DATABASE_URL=postgresql://drill:drill@localhost:5432/drill
uvicorn app.main:app --port 8000
```

## 配置

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql://drill:drill@localhost:5432/drill` | 应用连接串 |
| `DRILL_SESSION_PREFIX` | `lockdrill` | 会话 `application_name` 前缀 |
| `BLOCK_CONFIRM_SECONDS` | `5` | 等待数据库确认阻塞关系的时间 |
| `RELEASE_WAIT_SECONDS` | `10` | 终止后等待受阻更新真实结束的时间 |
| `REFUSED_WAIT_SECONDS` | `2` | 未终止时等待其自行结束的时间 |
| `DRILL_TTL_SECONDS` | `1800` | 超时自动结束的演练时长 |
| `DB_CONNECT_TIMEOUT` | `5` | 连接超时（秒） |

> 注意：生产库上使用 `pg_terminate_backend` 需要相应权限；演练请使用专用数据库/角色。

## 测试

测试需要真实 PostgreSQL（会创建 `lock_drill_test` 角色与数据库，请指向一次性实例）：

```bash
TEST_DATABASE_URL=postgresql://postgres@localhost/postgres pytest -q
```

覆盖：真实阻塞关系、正常解锁恢复、服务重启后的旧页面、结束演练后的旧页面、
会话身份被篡改（拒绝终止且不释放锁）、终止成功但无提交结果（判未恢复）、
旧会话已消失但更新已提交（按真实结果判恢复）、重复解锁幂等。

## 接口

- `GET /`、`POST /drill/start`、`GET /drill/{id}`
- `POST /drill/{id}/release`、`POST /drill/{id}/end`（表单，含 `token`）
- `GET /api/state`、`GET /api/drills/{id}`、`POST /api/drills/{id}/release|end`（JSON）
- `GET /healthz`

---

# 部署耗时「秒 → 毫秒」迁移演练

同一个 Web 应用里的第二个演练页：`/migration`。部署耗时开始记毫秒后，
旧客户端仍只读写整秒列，新客户端读写毫秒列，两版客户端必须同时可用。

## 样例表

启动时创建并填充 `deploy_duration_sample`（30 行，部署编号 `1001`–`1030`），
其中 **旧记录（`duration_ms IS NULL`）是刻意保留的待迁移数据**：

| 列 | 说明 |
| --- | --- |
| `deploy_no` | 部署编号（主键） |
| `service` | 服务名 |
| `duration_seconds` | 旧客户端使用的整秒列；新端写入时维护为 `floor(ms / 1000)` |
| `duration_ms` | 新客户端使用的毫秒列，旧记录为 `NULL` |
| `last_writer` | 最后一次写入来自 `legacy` / `new` / `backfill` |

已存在的样例表和已补齐的值在重启后都不会被重置，补齐进度以 PostgreSQL 为准。

## 兼容规则（由数据库保证）

- **旧端**执行普通 SQL：`UPDATE … SET duration_seconds = ?`。
- **新端**写毫秒，并同时把 `duration_seconds` 写成 `floor(毫秒 / 1000)`，
  所以旧端读到向下取整的秒数（1750 ms → 1 s）。
- 新端读取：`COALESCE(duration_ms, duration_seconds * 1000)`，毫秒列为空时按秒换算。
- 旧端写回时由 `BEFORE UPDATE OF duration_seconds` 触发器处理：
  - 写回的整秒等于原毫秒向下取整的秒数 → **保留原毫秒值**（1750 ms 写回 1 s 仍是 1750 ms）；
  - 改了秒数 → 按整秒换算（改成 2 s → 2000 ms）。
- 页面上每一行的「旧端实际读到 / 新端实际读到」都由数据库针对当前存储值算出，
  不是前端推算。

## 补齐

- 点一次「补齐」执行一个事务，最多 20 行（表单里可选 1–20）。
- `FOR UPDATE SKIP LOCKED` 跳过被其他事务锁住的行；它们仍是 `NULL`，后续批次仍会补。
- 只更新 `duration_ms IS NULL` 的行，并在 `UPDATE` 中再次检查，因此期间由新端写入的
  毫秒值不会被覆盖。
- 页面显示**本批实际补齐行数**和**剩余缺失行数**；任何一步失败都会回滚整批并在页面提示。
- 进度完全保存在 PostgreSQL，重启 Web 后可继续补齐。

## 接口（迁移页）

- `GET /migration`（页面）、`POST /migration/write`、`POST /migration/backfill`（表单）
- `GET /api/migration/state`
- `POST /api/migration/write`（表单：`deploy_no`、`client=legacy|new`、`value`）
- `POST /api/migration/backfill`（表单：`batch_limit`，可选，上限 20）

## 配置（迁移页）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MIGRATION_LOCK_TIMEOUT_MS` | `3000` | 页面模拟写入等待行锁的上限，超时则提示该行被其他事务锁定 |

## 测试（迁移页）

`tests/test_migration.py` 使用独立角色/数据库（同样需要真实 PostgreSQL）：

```bash
TEST_DATABASE_URL=postgresql://postgres@localhost/postgres pytest -q
```

覆盖：新端写 1750 ms → 旧端读 1 s；旧端写回 1 s 保留 1750 ms；旧端改 2 s → 新端读 2000 ms；
毫秒列为空时新端按秒换算；单批上限 20；跳过被锁行且后续批次可补；不覆盖期间写入的毫秒值；
失败回滚整批并提示；重启后继续补齐；页面展示两端读数与补齐结果。
