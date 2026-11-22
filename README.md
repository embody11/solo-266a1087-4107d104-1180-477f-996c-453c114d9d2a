# 浓度汇总 API

汇编河段水质报告用的浓度汇总服务。两份汇总可能收录同一组测量，不同样组也可能
共用空白样；本服务按样组登记原始读数汇总，按当前空白样数据生成校正结果，
并为每次汇总保存当时采用的空白样数据快照。留样复测可能分几组完成，
可登记样组替代，后续汇总自动改用复测值。

技术栈：FastAPI + SQLite（Python 标准库 `sqlite3`，无额外 ORM），支持 Docker Compose 启动。

## 业务规则

- **只处理同一指标、同一单位的读数**：一次汇总涉及的所有样组必须指标
  （`analyte`）与单位（`unit`）一致，否则返回 409。
- **样组登记后固定**：按唯一编号登记，提交读数总和、独立测量方差之和、
  各空白样的使用次数；不可修改，重复登记返回 409。
- **每次测量只用一份空白样**：因此一个样组（或一次汇总）的空白样使用次数
  之和即测量总数。
- **空白样可另行登记、更正**：扣减值与方差通过 `POST /blanks` 登记、
  `PUT /blanks/{id}` 更正。样组登记时不要求空白样已存在。
- **样组替代登记**：提交一个原样组号和一组复测样组号。样组须已登记且指标、
  单位一致；复测组测量次数之和须等于原组。每个原组只登记一套替代，
  每个复测组只归入一笔替代；复测组也可再由其他组替代（形成替代链），
  但不得成环。并发登记同样防止成环与归属冲突；任一校验失败，整笔不生效。
- **汇总生成**：凭样组号、已有汇总号或两者组合生成新汇总。直接选的样组和
  从旧汇总展开的样组都沿替代关系找到最终采用的组，重叠样组只计一次；
  按**当前**空白样数据重新计算。每份汇总的样组、输入组→采用组对应关系和
  结果取自同一份已生效的替代状态；核算期间不持锁，新的替代登记可完成并
  生效，登记成功后发起的汇总即纳入该笔替代。
- **查询旧汇总**：返回生成时记录的核算结果、各输入组实际采用的样组
  （`resolutions`）以及当时采用的空白样数据（快照），不随后续登记/更正改变。
- **资料缺失**：样组号 / 汇总号 / 空白样任一缺失时，返回 404 并列出所缺编号，
  本次不生成汇总。

## 计算公式

设汇总去重后收录若干样组，空白样 `b` 的总使用次数为 `n_b`（各样组使用次数之和），
测量总数 `N = Σ n_b`：

```
校正均值 = ( Σ 读数总和 − Σ_b 扣减值_b × n_b ) / N
总方差   = Σ_b 方差_b × n_b²  +  Σ 独立测量方差之和
标准误   = sqrt(总方差) / N
```

## 启动

### Docker Compose（推荐）

```bash
docker compose up --build
```

服务监听 `http://localhost:8000`，交互式文档见 `http://localhost:8000/docs`。
SQLite 数据保存在命名卷 `app-data`（容器内 `/data/app.db`）。

### 本地运行

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload          # 默认数据库 ./data/app.db，可用 DB_PATH 覆盖
```

### 测试

```bash
pip install -r requirements-dev.txt
pytest tests/                          # 或分别执行 python3 tests/test_api.py、
                                       # python3 tests/test_replacements.py
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/groups` | 登记样组（登记后固定；重复编号 409） |
| GET | `/groups/{id}` / `/groups` | 查询 / 列出样组 |
| POST | `/blanks` | 登记空白样（重复编号 409） |
| PUT | `/blanks/{id}` | 更正空白样的扣减值与方差 |
| GET | `/blanks/{id}` / `/blanks` | 查询 / 列出空白样当前数据 |
| POST | `/replacements` | 登记样组替代（原组 → 一组复测组，整笔生效或整笔不生效） |
| GET | `/replacements/{id}` / `/replacements` | 查询 / 列出替代登记 |
| POST | `/summaries` | 生成新汇总（样组号、汇总号或两者组合，沿替代关系解析） |
| GET | `/summaries/{id}` / `/summaries` | 查询旧汇总（生成时记录的结果、对应关系与空白样数据） |
| GET | `/health` | 健康检查 |

### 登记样组

```bash
curl -X POST localhost:8000/groups -H 'Content-Type: application/json' -d '{
  "group_id": "SG-1", "analyte": "cod", "unit": "mg/L",
  "reading_sum": 105.0, "variance_sum": 4.0,
  "blank_usages": {"BLK-A": 10}
}'
```

### 登记 / 更正空白样

```bash
curl -X POST localhost:8000/blanks -H 'Content-Type: application/json' -d \
  '{"blank_id": "BLK-A", "deduction": 0.5, "variance": 0.01}'

curl -X PUT localhost:8000/blanks/BLK-A -H 'Content-Type: application/json' -d \
  '{"deduction": 0.8, "variance": 0.02}'
```

### 登记样组替代

留样复测分几组完成时，登记"原组 → 复测组"的替代关系，后续汇总自动改用
复测值：

```bash
# 原组 SG-1（10 次测量）由复测组 SG-2（6 次）与 SG-3（4 次）替代
curl -X POST localhost:8000/replacements -H 'Content-Type: application/json' -d \
  '{"original_group_id": "SG-1", "replacement_group_ids": ["SG-2", "SG-3"]}'
```

校验规则（任一失败则整笔不生效）：

- 原组与复测组均已登记（404 列出所缺编号）；
- 指标、单位一致（409 `inconsistent_analyte_or_unit`）；
- 复测组测量次数之和等于原组测量次数（409 `measurement_count_mismatch`）；
- 每个原组只登记一套替代（409 `original_already_replaced`）；
- 每个复测组只归入一笔替代（409 `replacement_group_already_used`）；
- 不得形成替代环（409 `replacement_cycle`）；复测组可再由其他组替代，
  形成替代链，解析时沿链取最终叶子组。

并发登记在事务内串行化校验与写入，归属冲突与成环同样被拦截。

### 生成汇总

```bash
# 仅凭样组号（已登记的替代关系自动生效：SG-1 解析为 SG-2、SG-3）
curl -X POST localhost:8000/summaries -H 'Content-Type: application/json' -d \
  '{"group_ids": ["SG-1"]}'

# 凭已有汇总号 + 新样组继续合并（展开旧汇总后同样沿替代关系解析，
# 重叠样组只计一次，按当前空白样数据重算）
curl -X POST localhost:8000/summaries -H 'Content-Type: application/json' -d \
  '{"summary_ids": [1], "group_ids": ["SG-4"]}'
```

响应示例（SG-1 已登记由 SG-2、SG-3 替代）：

```json
{
  "summary_id": 1,
  "analyte": "cod", "unit": "mg/L",
  "group_ids": ["SG-2", "SG-3"],
  "source_group_ids": ["SG-1"], "source_summary_ids": [],
  "resolutions": {"SG-1": ["SG-2", "SG-3"]},
  "total_measurements": 10,
  "reading_sum": 105.0, "variance_sum": 4.0,
  "blank_deduction_total": 5.0,
  "corrected_mean": 10.0,
  "standard_error": 0.223606797749979,
  "blanks": [
    {"blank_id": "BLK-A", "usage_count": 10, "deduction": 0.5, "variance": 0.01}
  ],
  "created_at": "2026-11-21T23:12:23+00:00"
}
```

其中 `group_ids` 为汇总实际收录（沿替代关系解析后去重）的样组；
`resolutions` 记录生成时各输入组（直接选的 + 旧汇总展开的）实际采用的样组；
`blanks` 为生成该汇总时采用的空白样数据快照。之后登记新的替代或更正空白样
不影响 `GET /summaries/{id}` 的返回，但凭该汇总号继续合并时会按当前状态
重新解析并重算。

### 错误返回

- **404 资料缺失**（不生成汇总）：

```json
{"detail": {"error": "missing_data", "message": "资料缺失，本次不生成汇总。",
            "missing": {"group_ids": ["SG-9"], "blank_ids": ["BLK-X"]}}}
```

- **409 指标 / 单位不一致**：

```json
{"detail": {"error": "inconsistent_analyte_or_unit",
            "message": "只能汇总同一指标、同一单位的读数。",
            "combinations": [{"analyte": "lead", "unit": "ug/L", "group_ids": ["G1"]},
                             {"analyte": "lead", "unit": "mg/L", "group_ids": ["G3"]}]}}
```

- **409 重复登记**（样组 / 空白样编号已存在）；**409 替代登记冲突**
  （原组已有替代、复测组已归入他笔、成环、测量次数不等、指标/单位不一致）；
  **422 入参校验失败**（如方差为负、空白样使用次数为空、汇总请求两项皆空、
  复测组列表为空）。

## 项目结构

```
app/
  main.py        FastAPI 应用与全部接口
  db.py          SQLite 连接与建表
tests/
  test_api.py    端到端测试：样组/空白样/汇总基础规则
  test_replacements.py  端到端测试：替代登记、替代链解析、并发与一致性
Dockerfile
docker-compose.yml
requirements.txt
```

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DB_PATH` | `data/app.db`（容器内 `/data/app.db`） | SQLite 数据库文件路径 |
