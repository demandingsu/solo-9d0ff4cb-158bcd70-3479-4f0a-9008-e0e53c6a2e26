# 交付报告：陶艺坊试釉排窑接口

交付时间：2026-12-08（复烧/片号版本）　分支：`main`（工作区文件，未自动提交 git）

## 一、做成的功能（对照需求逐条核对）

| # | 需求 | 实现位置 | 状态 |
|---|---|---|---|
| 1 | FastAPI 试釉排窑接口，`/docs` 演示 | `app/main.py`（标题/说明中文，Swagger `/docs`、ReDoc `/redoc`）；首页 `/` 含三步流程与 curl 示例 | ✅ 已实测 `/docs` HTTP 200 |
| 2 | 输入最多 6 种釉的余片数 + 对照釉对 | `POST /api/schedule`；`GlazeIn` 1~6 个、`remaining≥0`；釉对多种写法归一、去重、校验端点存在 | ✅ 测试覆盖 |
| 3 | 每窑两区、每区最多 3 片、同釉每窑最多 1 片 | 求解器只枚举满足约束的区（2~3 种釉）与“两区釉色不相交”的窑配置；响应含 A/B 区与 slot | ✅ 所有方案经结构断言 |
| 4 | 同窑同区、两片都完好且烧成次数相同才算完成对照 | `db.completed_pairs` 按 `(kiln_no, zone, fire_count)` 内 `intact=1` 的釉色两两推导 | ✅ 混烧实测：1 次片与 2 次片同区完好也不成对照 |
| 5 | 列出最少窑次与各区放片名单 | MILP 两阶段求“全覆盖下最少窑次”；响应 `kiln_count` + 每窑 `zone_1/zone_2.pieces`（含 slot、釉名），计划与名单落 SQLite | ✅ 三角=1 窑、K6 等用例验证 |
| 6 | 余料排不齐就列出尚缺对照 | 一阶段最大化覆盖；`status=partial` + `pairs_missing[].reason`（余片为 0 / 单片容量上限 / 包装冲突） | ✅ G1 两片对 5 对实测缺 G1-G6 |
| 7 | 出窑实报可混填新片和复烧片，逐片列出本次片号、烧成次数、上次片号 | `POST /api/reports` 的 `pieces[]` 支持 `piece_no`、`fire_count`、`prev_piece_no`（可省略自动推导）；响应 `pieces[]` 与 `resumed_pieces[]` 逐片列出这三项 | ✅ 混填批次实测 `P-3 / 2 / P-1` 与新片 `Q-2 / 1 / null` 并列 |
| 8 | 复烧要填该片最近一次出窑的片号，当时须完好、釉号沿用上次 | `service._resolve_piece_batch`：查接续链终点、校验 `last.intact`、校验 `glaze_code` 一致 | ✅ 旧片号不存在/非最近/破片/改釉均 400 实测 |
| 9 | 一个旧片号只准接续一次；同批重复或被另一窑先用，整窑退回 | 批内重复检查 + 入账前 `get_successor` 查重 + SQLite 部分唯一索引 `uq_firing_piece_prev`；失败事务回滚 | ✅ 同批重复、跨窑先后、两窑并发均实测整窑 400 且无落库/无流水 |
| 10 | 新片即使破了也扣一片余量，复烧片只记实况 | `book_report` 仅对无 `prev_piece_no` 的新片调用 `deduct_piece`；复烧片只写 `firing_piece`、不写 `stock_movement` | ✅ 混填批次只扣新片；新片破片扣 1 实测 |
| 11 | 同一窑号重报只入账一次 | `firing_report.kiln_no` 主键 + 进程锁 + 入账前查重；重复提交返回原记录与 `idempotent_replay=true` | ✅ 同进程与重启后重放均验证记录/流水不增 |
| 12 | 后续排窑按各次出窑实况累计对照 | `POST /api/schedule/next` 读取 `completed_pairs` 与扣减后余量；跨次实报累计 | ✅ 完整多轮闭环实测 |
| 13 | 旧实报按首次烧成算 | `db._migrate_piece_table` 给旧片补 `{kiln_no}-OLD-{id}` 片号、`fire_count=1`、`is_legacy=1`；完成对照按 1 次推导 | ✅ 模拟旧库迁移实测 |
| 14 | SQLite 保存复烧记录 | `firing_piece` 新增 `piece_no`/`fire_count`/`prev_piece_no`/`is_legacy` 列与唯一索引；WAL/外键 | ✅ 直接查库核对 |
| 15 | Docker Compose 启动，`/docs` 演示 | `Dockerfile`（python:3.11-slim、锁定依赖、/data 卷、HEALTHCHECK）+ `docker-compose.yml`（8000 端口、命名卷、健康检查） | ⚠️ 文件与 YAML 校验完成；沙箱无 docker，未实际构建（见待补） |
| 16 | 交付前核对改动、实测混烧和两窑同时引用同一旧片号、写明功能/实测/余项 | 71 个 pytest + 27 项 selftest + 真实 uvicorn 两套 curl 演示 + 并发与持久化核对；本报告 | ✅ |

额外交付：`scripts/demo_flow.sh`（9 步排窑/实报闭环 curl 演示）、
`scripts/refire_flow.sh`（复烧混填/唯一接续/两窑并发专项演示）、
`scripts/selftest.py`（无 pytest 也能跑的 27 项检查）、`requirements.txt`
（锁定实测版本）、`requirements-dev.txt`、`.gitignore`/`.dockerignore`、
中文 `README.md`。

## 二、实测结果（本环境真实执行记录）

环境：Linux x86_64，Python 3.11.2；系统无 pip/docker，已用 get-pip 引导并
把依赖装到 `/tmp/pydeps`（fastapi 0.165.2、pydantic 2.14.4、
uvicorn 0.56.0、scipy 1.17.1、numpy 2.4.6、httpx 0.29.0、pytest 9.2.0），
以 `PYTHONPATH=/tmp/pydeps:/workspace` 运行；交付的 Docker 路径使用
`python:3.11-slim` + 同一份 `requirements.txt`（对应 cp311 manylinux wheel
已在本机验证可安装）。

### 1. 自动化测试

```
$ python3 -m pytest tests/ -v
...
71 passed, 1 warning in 4.43s
```

- `tests/test_solver.py`（50 项）：单釉对=1 窑；三角三对=1 个三区；
  星形 G1 仅 2 片对 5 叶 → partial 覆盖 4 缺 1；G1 有 3 片 → 3 窑；
  K6 全图 stock3 → 精确 6 窑；K6 stock2 → 最大覆盖 12/15 用 4 窑；
  零余量、空釉对、去重、各类非法输入；以及 **40 组随机用例与独立
  BFS（最少窑次）/DFS 枚举（最大覆盖）预言机完全一致**。
- `tests/test_api.py`（8 项）：/health、/docs、/、/openapi.json；
  首排方案与落库；**完整业务闭环**（排 K1→破片实报→幂等重放→
  schedule/next 出 K2→全完好→all_done→状态计数与终态余量）；
  余料不足列缺；实际分区偏离与超限告警；422/404/400 校验；
  多种釉对写法、库存接口与 reset。
- `tests/test_refire.py`（13 项）：混填新片/复烧片并逐片核对片号、烧成次数、
  上次片号；复烧只记实况不扣余量、新片破片照样扣；同区不同烧成次数不算完成
  对照；最近片号/旧片完好/釉号沿用/次数 +1 校验；同批重复引用与历史片号复用
  整窑退回；两窑并发抢同一旧片号恰一窑入账；旧库迁移按首次烧成；跨次实报累计
  排窑。

### 2. 独立自测脚本

```
$ python3 scripts/selftest.py
...
[PASS] 首次排窑 200 / 最少窑次=1 / K1 一区三片 G1,G2,G3 / K1 二区为空
[PASS] 实报首次入账 / 破片也扣余量：各釉 2->1 / 仅 G1-G3 完成
[PASS] 同窑号幂等：replay=True / 幂等不重复扣余量
[PASS] 后续排窑识别已完成 G1-G3 / 剩余两对再排 1 窑且窑号 K2
[PASS] 第三次排窑 all_done / 0 窑
[PASS] 状态汇总：2 报告 / 3 完成对 / 3 计划；终态余量全 0
[PASS] 余料不足 status=partial 且列出 1 个尚缺对照（含原因）
[PASS] 复烧前置：新片入账且破片也扣余量 / 混填批次逐片列出片号、烧成次数、上次片号
[PASS] 复烧片只记实况（只扣新片）/ 旧片号二次接续整窑退回 400 / 退回的窑未落库
[PASS] 同区不同烧成次数不算完成对照
[PASS] 未知釉 400 / 非法分区 422 / 未知窑号 404
自测结果：27/27 项通过
全部关键流程自测通过 ✅
```

### 3. 真实 uvicorn + curl 演示（非 TestClient）

启动 `uvicorn app.main:app --host 127.0.0.1 --port 8000`
（`APP_DB=/tmp/kiln-live/demo.db`），`GET /docs` 返回 HTTP 200 且含中文
标题；`/openapi.json` 列出全部 10 个路径。执行
`bash scripts/demo_flow.sh` → **退出码 0**（实录 374 行已留存），关键输出：

- 三角排窑：`status=complete, kiln_count=1, kiln_no=K1`，
  A 区 pieces = 月白/兔毫/青瓷（slot 1-3），B 区 0 片，覆盖 3 对。
- K1 实报（G2 `intact:false`）：`intact_count=2, broken_count=1`，
  三釉 `remaining_now` 均为 1；`completed_pairs_after=[G1-G3]`。
- 重复 POST K1：`idempotent_replay = True`。
- `/api/schedule/next`：`pairs_already_completed=[G1-G3]`，新窑 `K2`
  仍为 A 区 G1/G2/G3。
- K2 全完好后再 next：`status = all_done | kiln_count = 0`。
- 短缺场景（G1 余 2 对 5 叶）：
  `status = partial | kilns = 2 | missing = [('G1','G6')]`，
  原因：“釉色「G1」有 5 个待对照釉对；每片同区最多带 2 种釉，
  2 片最多覆盖 4 对，余片不足”。
- `GET /api/state`：`counts = {glazes:6, reports:2, completed_pairs:3, plans:4}`。

**复烧专项 `bash scripts/refire_flow.sh` → 退出码 0**，实测输出：

- K1：P-1 完好、P-2 破片；新片 2 片各扣 1（G1/G2 均 3→2）。
- K2 混填：`pieces = [(P-3, G1, 2, P-1, 完好), (Q-2, G2, 1, None, 完好)]`；
  `new=1, resumed=1`；`deductions` 只有 G2（3→2）；完成对照为空。
- 再用 P-1 复烧：HTTP 400 “旧片号「P-1」已经被接续过一次……整窑退回”。
- 并发 K4/K5 同时引用 P-3：本次 **K4 HTTP 200、K5 HTTP 400**（重复运行两次结果
  相反但同样“恰一窑成功”）；落库 `reports=[K1,K2,K4]`，`P-3` 后继行恰 1 条；
  复烧无任何 `stock_movement`（流水仅 K1 两片 + K2 新片共 3 条）。
- 实测复烧专项退出码 0，SQLite 中 `piece_no` 唯一索引与 `prev_piece_no`
  部分唯一索引均已建立。

### 4. SQLite 落库与跨重启持久化

复烧演示后直接查询 `/tmp/kiln-live/demo.db`（sqlite3/sqlite3 CLI 等价）：

```
firing_piece:
 ('P-1','K1',1,'G1',1,NULL,1,0)
 ('P-2','K1',1,'G2',1,NULL,0,0)
 ('P-3','K2',1,'G1',2,'P-1',1,0)
 ('Q-2','K2',1,'G2',1,NULL,1,0)
 ('P-5','K5',1,'G1',3,'P-3',1,0)
stock_movement: (K1,G1,-1) (K1,G2,-1) (K2,G2,-1)   # 只有新片，复烧无流水
firing_report:  K1 / K2 / K5
P-3 的后继：恰好 1 条（P-5）
索引：uq_firing_piece_no(piece_no) 唯一；
      uq_firing_piece_prev(prev_piece_no) WHERE prev_piece_no IS NOT NULL 部分唯一
```

旧库升级另用模拟旧 schema 实测：三条旧片自动补 `OLD1-OLD-1..3` 片号、
`fire_count=1`、`is_legacy=1`；完成对照按首次烧成推导；补出的片号可继续复烧
（`OLD1-OLD-1 -> NEW-1`，次数 2，不扣余量）。

**杀掉服务后用同一 DB 文件重启 uvicorn**（实测）：`/api/state`
`counts = {glazes:2, reports:3, completed_pairs:0, plans:0}`，实报
`K1(2 片)/K2(2 片)/K5(1 片)` 原样保留；再次 POST K1 返回
`idempotent_replay=True` 且片子仍为 `P-1/P-2`，`stock_movement` 仍为 3 行
（重启后幂等与不重复入账同样成立）。

### 5. 求解器最优性与性能旁证

- 开发期曾实现纯标准库精确搜索（迭代加深 DFS / 掩码 DAG DP），与最终
  MILP 原型在 **500 组随机实例上结果 0 分歧**；最终交付采用 HiGHS MILP。
- 典型耗时（本机，含两阶段求解）：单对/三角约 5–7 ms（含 HiGHS 初始化）；
  K6 全图 stock3（6 窑最优证明）约 0.8–0.9 s；500 次随机 MILP 调用
  单次最慢约 336 ms。pytest 全量 71 项约 4.5 s。
- 关键最优值均有独立断言：三角=1、星形 stock3=3、K6/stock3=6、
  K6/stock2 最大覆盖=12。

### 6. 并发与入账锁

- 12 个线程同时调用排窑服务（同一临时 SQLite、Barrier 同时发起）：
  生成 12 个 plan、12 行 plan_kiln，`kiln_seq` 与 `kiln_no` 均为
  12 个互不相同的 `K1..K12`，无唯一约束冲突。
- 实报入账用 `BOOKING_LOCK`（RLock）+ `kiln_no` 主键 + 事务内查重三重保证；
  计划序号分配用 `PLAN_LOCK` 串行化“取 MAX→插入”；`/api/reset` 同时持有两锁。
- **复烧唯一接续**：入账事务内 `get_successor` 查重 + SQLite 部分唯一索引
  `uq_firing_piece_prev` 双保险；两线程/两 HTTP 请求同时引用同一旧片号实测
  恰一窑成功、另一窑整窑 400 回滚（pytest 并发用例 + 真实 uvicorn 演示各验一次）。
- 复烧版本复跑：**pytest 71 passed（4.3–5.1s）、selftest 27/27**。

## 三、如何复现验收

```bash
# 路径一：Docker（在装有 Docker 的机器上）
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8000/docs，按 README 第 3 节操作；
# 或另开终端：bash scripts/demo_flow.sh
#            bash scripts/refire_flow.sh   # 复烧混填/唯一接续/两窑并发

# 路径二：本机（本次实测方式）
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest tests/ -v
python scripts/selftest.py
uvicorn app.main:app --host 127.0.0.1 --port 8000 &
bash scripts/demo_flow.sh
bash scripts/refire_flow.sh
```

## 四、待补之处 / 已知边界（如实说明）

1. **Docker 容器未在本沙箱实际构建**：环境中没有 `docker`/`docker compose`
   命令与守护进程（已确认 `command not found`）。已做的替代验证：
   `docker-compose.yml` 通过 PyYAML 解析（服务/卷/健康检查结构正确）；
   Dockerfile 基础镜像与全部依赖版本在本机 Python 3.11 上以相同 wheel
   验证可安装、应用可启动。**建议在有 Docker 的环境执行一次
   `docker compose up --build` 做最终签收**（命令已写入 README）。
2. **无认证/多用户/多工坊隔离**：当前是单工坊单库的单机工具，
   `POST /api/reset` 无鉴权（定位为演示/自测重置）。生产化需加 API 认证、
   操作审计、reset 权限与数据库备份。
3. **部署形态为单 uvicorn 进程**：SQLite + 进程内入账锁适合小作坊与演示；
   若要多 worker/高并发，应改用支持多写的数据库或把入账串行化到单独服务。
4. **窑号语义**：计划给出的 `kiln_no` 是系统分配的全局建议号
   （`K{全局窑次序号}`，跨计划单调，避免与实报主键冲突）；实报也接受任意
   手工窑号，计划与实报仅通过可选 `plan_id` 关联，**不强制**实报分区与
   计划一致——这是为了满足“登记实际分区、实况照存”，偏离会体现在
   warnings 与后续推导中。
5. **对照需求按“每对完成一次”建模**：未支持同一釉对要求多次对照/重复窑、
   釉色档案管理 UI、余片盘点调整审批流；`/` 仅为静态说明页，交互演示依赖
   `/docs` Swagger（符合题目“在 /docs 演示”）。
6. **复烧登记的已知边界**：
   - 片号/烧成次数可省略并自动推导（方便演示），若要强约束“必须逐片手填”
     需去掉推导逻辑；显式填写时仍严格校验。
   - 复烧片的“最近一次”由接续链判定，依赖片号唯一；实报历史被人工改动
     数据库后无审计日志。
   - 复烧片不扣余量，因此同一片可链式复烧（每个旧片号只被接续一次），
     但系统不阻止企业实际把同一物理片同时登记在两个不同新片号下——这属于
     台账外的物理事实，只能靠人核对。
   - 旧库迁移只在应用启动时执行一次；迁移后片号 `{kiln_no}-OLD-{id}` 不可改，
     若用户也要用该格式可能冲突（自动加后缀规避）。
11. **依赖体积**：引入 SciPy/HiGHS 保证任意 ≤6 釉实例毫秒级全局最优，
    镜像会比纯 FastAPI 大；若要求极简镜像，可切回开发期验证过的纯标准库
    搜索（极端随机样例最坏秒级），或替换为更轻的 ILP 库。
12. **时间戳**：统一为 UTC ISO-8601；如需本地时区展示可在前端转换。
13. **Git 工作区**：目前为全部新增文件（未提交）；按约定未在用户未要求时创建
    commit，需要的话可按仓库规范提交（提交信息将附 Co-Authored-By 行）。

## 五、改动文件清单

```
README.md                 项目说明与使用文档
DELIVERY.md               本交付报告
requirements.txt          运行时依赖（锁定实测版本，含 scipy）
requirements-dev.txt      测试依赖（pytest/httpx）
Dockerfile                容器镜像（python:3.11-slim + 健康检查 + /data 卷）
docker-compose.yml        Compose 编排（端口 8000 + 命名卷 + 健康检查）
.dockerignore / .gitignore
app/__init__.py
app/main.py               FastAPI 应用与 10 个路由、中文 /docs、首页、错误处理
app/schemas.py            请求模型与釉对/分区宽容解析
app/solver.py             合法窑配置枚举 + SciPy/HiGHS 两阶段 MILP 精确求解
app/db.py                 SQLite schema 与全部持久化/台账/幂等逻辑
app/service.py            排窑/后续排窑/实报/状态编排与响应组装
tests/conftest.py         临时库 + TestClient 夹具
tests/test_solver.py      求解器手算用例 + 40 组独立预言机随机交叉
tests/test_api.py         8 组 API 端到端流程测试
tests/test_refire.py      13 项复烧/片号/混填/并发/旧库迁移/库层索引测试（71 项总计）
scripts/selftest.py       27 项无 pytest 依赖的关键流程自测
scripts/demo_flow.sh      9 步真实 HTTP curl 演示脚本（排窑/实报闭环）
scripts/refire_flow.sh    6 步复烧专项演示（混填/唯一接续/两窑并发）
```
