# 结构化表格索引与查询规划器设计

- 日期：2026-10-30
- 状态：待用户审核
- 范围：知识库中的 Excel / CSV 表格
- 目标：消除“每遇到一个表头或问法就修改正则”的维护方式

## 1. 背景

当前知识库将 Excel 行转换成下面的文本块：

```text
表=sheet1 页签=sheet1 行=10 序号=9 | 项目名称=9 | 投资时间=2020-09-22 ...
```

检索层再从文本中通过正则推断字段、年份、行业和展示格式。这带来五类反复出现的问题：

1. 表头前有备注、标题或多级表头时，表头可能识别错误。
2. 空白单元格、合并单元格和稀疏列可能造成列错位。
3. 日期、百分比和金额需要分别处理 Excel 显示格式。
4. “有哪些、列示、找到、数量”等自然语言问法决定是否进入精确筛选，正则容易漏掉。
5. 全局查询会混入 Word / PPT 内嵌表格中的同名键值。

根本原因是表格结构在入库后丢失，查询层只能从压平文本中反向猜测。TableRAG 相关工作也指出，压平和切片会破坏表格结构，并使全局查询和多跳查询不可靠。

## 2. 目标

### 2.1 必须实现

- Excel / CSV 的每个工作表保存独立的结构化记录。
- 保留真实表头、Excel 行号、原始值、展示值和来源引用。
- 新增字段无需修改查询代码。
- 支持以下结构化操作：
  - 精确等于
  - 包含
  - 空值 / 非空
  - 年份、日期区间
  - 数值比较与区间
  - 列表、计数、去重
  - 合计、最小值、最大值、平均值
- 自然语言问题优先转换为受限查询计划，由数据库执行。
- 数量和列表由程序生成，模型不得自行增删。
- 无结构化结果或不属于表格问题时，回退到现有 BM25 + 向量检索。
- 同一文件保存在多个分类时，全局查询按逻辑记录去重。
- Excel / CSV 结构化结果优先于 Word / PPT 内嵌表格。

### 2.2 本阶段不做

- 不允许模型直接执行任意 SQL。
- 不自动修改源 Excel 文件。
- 不覆盖 PDF 复杂版面、扫描件表格的视觉结构还原。
- Word / PPT 表格暂不进入结构化索引，只保留当前文本表格能力。
- 不实现任意复杂的多表 JOIN；首版允许多表 UNION 风格的全局检索，但 JOIN 关系必须显式配置后才能启用。

## 3. 方案选择

### 方案 A：继续扩展现有正则

为每个字段和问法增加规则。

优点是改动小；缺点是字段、表头或句子变化都会继续触发缺陷，无法达到泛化目标。该方案不采用为长期架构，只保留为结构化查询失败时的兼容路径。

### 方案 B：结构化记录 + 受限查询计划

入库时保留表格结构；查询时生成经过校验的查询计划，由后端编译参数化 SQL。

这是本设计采用的方案。它复用现有 SQLite，不引入额外数据库服务，同时避免模型生成任意 SQL 的风险。

### 方案 C：完整引入 TableRAG / SQL Agent 框架

使用 MySQL、独立查询代理和模型驱动的 SQL 生成。

该方案功能强，但依赖和部署成本高，且模型直接生成 SQL 需要额外的权限与安全约束。仅借鉴其“结构化 SQL + 文本检索”混合架构，不直接引入完整框架。

## 4. 总体架构

```text
Excel / CSV
    │
    ▼
表格解析与类型推断
    │
    ├── 文本块 + 向量 ──► 现有 RAG 回退
    │
    └── 结构化记录 ─────► 字段目录
                              │
用户问题 ──► 查询规划器 ──────┤
           （规则优先）         │
                              ▼
                    参数化 SQLite 查询
                              │
                              ▼
               确定性结果 + 计数 + 来源引用
                              │
                              ▼
                  可选模型文字组织
```

查询规划器先尝试确定性规则。规则不能形成完整查询计划时，才可选择使用模型生成查询计划；模型只输出 JSON 对象，不输出 SQL。

## 5. 模块边界

新增两个独立模块，避免继续扩张 `comps_agent/kb.py`：

### 5.1 `comps_agent/table_index.py`

负责：

- Excel / CSV 表格读取
- 表头检测
- 单元格坐标与空值保留
- 日期、数字、百分比、布尔值推断
- 原始值与展示值生成
- 表格结构指纹
- 结构化记录标准化

不负责检索排序、知识库 SQLite 连接或问答输出。

### 5.2 `comps_agent/table_query.py`

负责：

- 字段别名解析
- 自然语言规则查询计划
- 可选模型查询计划
- 查询计划校验
- 参数化 SQL 编译
- 确定性聚合与结果格式化

不负责文件解析和知识库写入。

`comps_agent/kb.py` 只负责：

- 在索引事务中写入/删除结构化表格
- 从多个分类聚合结构化查询结果
- 在无结构化结果时调用现有 RAG

## 6. 持久化结构

每个分类知识库继续使用独立的 `index.db`。新增以下表：

```sql
CREATE TABLE table_sources(
  id INTEGER PRIMARY KEY,
  doc_id INTEGER NOT NULL,
  table_key TEXT NOT NULL,
  title TEXT NOT NULL,
  sheet_name TEXT NOT NULL,
  header_row INTEGER,
  record_count INTEGER NOT NULL,
  fingerprint TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE table_columns(
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL,
  ordinal INTEGER NOT NULL,
  name TEXT NOT NULL,
  normalized_name TEXT NOT NULL,
  data_type TEXT NOT NULL,
  number_format TEXT,
  aliases_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE table_records(
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL,
  row_number INTEGER NOT NULL,
  record_hash TEXT NOT NULL,
  raw_json TEXT NOT NULL,
  display_json TEXT NOT NULL
);

CREATE TABLE table_values(
  record_id INTEGER NOT NULL,
  column_id INTEGER NOT NULL,
  text_norm TEXT NOT NULL DEFAULT '',
  number_value REAL,
  date_value TEXT,
  PRIMARY KEY(record_id, column_id)
);
```

索引：

```sql
CREATE INDEX idx_table_sources_doc ON table_sources(doc_id);
CREATE INDEX idx_table_columns_source ON table_columns(source_id, ordinal);
CREATE INDEX idx_table_records_source ON table_records(source_id, row_number);
CREATE INDEX idx_table_values_column_text ON table_values(column_id, text_norm);
CREATE INDEX idx_table_values_column_number ON table_values(column_id, number_value);
CREATE INDEX idx_table_values_column_date ON table_values(column_id, date_value);
```

### 6.1 值模型

- `raw_json`：原始值和原始类型，用于追溯。
- `display_json`：按 Excel 格式生成的展示值，用于回答和引用。
- `table_values`：归一化后的查询值，用于过滤、排序和聚合。
- 日期统一保存 ISO 格式。
- 百分比同时保存分数数值和带 `%` 的展示值。
- 金额同时保存数值和千分位展示值。

### 6.2 记录身份

一份表内优先使用以下字段生成业务键：

1. 显式配置的主键列。
2. 名称包含“序号、编号、ID、代码”的列。
3. 名称包含“项目名称、公司名称、企业名称”的列。
4. 没有业务键时使用工作表名 + Excel 行号 + 归一化整行哈希。

文件的 `doc_id` 改变时，旧 `table_sources`、`table_columns`、`table_records`、`table_values` 必须整体删除后重建，避免留下旧版本数据。

## 7. 字段目录与别名

系统自动生成字段别名，不要求每份表都手写配置。

初始别名表至少覆盖：

```text
项目名称 / 名称 / 项目名 / 企业名称 / 公司名称
投资时间 / 投资日期 / 投资年份 / 投出日期
投资金额 / 投资额 / 金额 / 出资金额
退出时间 / 退出日期
目前余额 / 余额
收益情况 / 收益
IRR / 内部收益率
行业 / 所属行业
```

字段解析顺序：

1. 精确字段名
2. 标准化字段名
3. 别名表
4. 库内字段名 FTS 检索
5. 仍无法确定时返回“需要确认字段”，不猜测执行

未知字段不得自动退化成 SQL `LIKE` 全表扫描。

## 8. 查询计划协议

查询计划是一个受控 JSON 对象：

```json
{
  "version": 1,
  "intent": "list",
  "filters": [
    {"column": "行业", "op": "eq", "value": "半导体材料"}
  ],
  "select": ["项目名称", "投资金额（万元）"],
  "group_by": [],
  "aggregate": null,
  "sort": [],
  "limit": 100
}
```

支持的操作符：

```text
eq, ne, contains, starts_with, in,
gt, gte, lt, lte, between,
is_null, not_null, year
```

支持的结果意图：

```text
list, count, sum, min, max, avg, distinct
```

### 8.1 规则规划器

规则规划器优先处理：

- 明确字段值：`行业=半导体材料`
- 项目名称/序号：`项目名称为 22`
- 年份：`2026 年投资的项目`
- 行业值：`半导体材料项目`
- 数值比较：`投资金额大于 1000`
- 空值：`尚未退出的项目`
- 列表/计数意图：`有哪些、多少个、列示、找到、统计`

规则生成的是查询计划，不直接拼接 SQL。

### 8.2 可选模型规划器

当规则无法覆盖时，模型接收：

- 用户问题
- 可用表名摘要
- 字段名、类型、别名
- 允许的操作符与结果意图

模型必须返回查询计划 JSON。后端执行：

1. JSON 解析
2. 字段白名单校验
3. 操作符白名单校验
4. 类型转换
5. 限制返回条数和执行时间
6. 参数化 SQL 编译

任何一步失败都回退到现有 RAG，不执行未校验 SQL。

## 9. 查询执行与结果

结构化查询返回：

```json
{
  "query_mode": "structured",
  "plan": {},
  "count": 7,
  "rows": [],
  "citations": [],
  "answer_source": "exact"
}
```

兼容要求：

- 保留 `answer_source="exact"`，避免破坏现有前端。
- 新增 `query_mode="structured"` 和 `plan_explanation`。
- 前端显示筛选条件、字段、返回数量和“程序计算”标记。

表格执行结果不按 Top-K 截断：

- `count` 始终是完整匹配数。
- `list` 默认最多返回 100 条，并明确标注截断。
- 超出上限时提供分页或导出，不交给模型猜测剩余行。

## 10. 混合检索与回退

路由顺序：

1. 查询是否明确是结构化表格问题。
2. 是：生成结构化计划并执行。
3. 结构化计划无法生成：使用现有 RAG。
4. 结构化计划执行成功但没有结果：明确返回 0，不自动用语义候选冒充结果。
5. 用户问题包含“合同、条款、解释、原因、摘要”等正文语义意图时，优先 RAG，可以附加结构化结果作为补充。

全局分类搜索：

- 多分类结果按逻辑记录去重。
- 电子表格优先于 Word / PPT 内嵌表格。
- 同一记录出现在多个分类时，优先选择最近成功索引的来源。

## 11. 入库与迁移

### 11.1 增量更新

- 文件哈希未变化：跳过。
- 文件变化：在一个 SQLite 事务中删除旧表格结构并写入新结构。
- 文本块和向量继续按现有增量机制重建。
- 解析器签名升级后自动重新解析现有文件。

### 11.2 现有数据

- 首次上线后全量重新索引所有 Excel / CSV。
- Word / PPT 等旧文本块保留，不做结构性回填。
- 如果重建中途失败，回滚当前文件的结构化写入，不删除原始文件。

## 12. 错误处理

- 表格结构无法识别：标注原因，保留文本块回退。
- 字段无法解析：返回可用字段清单，不猜测。
- 查询计划非法：拒绝执行，记录原因并回退 RAG。
- 查询超时：返回“查询过宽”，建议增加筛选条件。
- 结果超过上限：返回确定数量和分页信息。
- 数据源之间产生重复记录：保留一条并报告去重数量。

## 13. 安全边界

- 数据库连接只读。
- 禁止模型输出 `INSERT / UPDATE / DELETE / DROP / ATTACH / PRAGMA`。
- 查询计划只能引用字段目录中的列。
- 所有值使用 SQL 参数，不拼接用户输入。
- 默认单次查询超时 5 秒。
- 默认列表上限 100 条，计数不受上限影响。
- 结构化结果属于 internal 数据，继续遵守现有数据边界策略。

## 14. 测试策略

### 14.1 表格索引

- 标准表头、备注行、标题行
- 空白/稀疏/合并单元格
- 多工作表
- 日期、百分比、金额、布尔值和空值
- 重复记录与多分类重复文件

### 14.2 查询规划

- 字段别名
- 精确值、包含、空值
- 年份与日期区间
- 数值比较与区间
- 列表、计数、合计、最大值、最小值
- 非法规计划拒绝执行
- 无结果返回 0

### 14.3 端到端

- `项目名称为 9 的行业、退出和收益`
- `2026 年投资的项目，列示名称和金额`
- `半导体材料的项目，列示名称和金额`
- `投资金额大于 1000 且尚未退出的项目`
- 新表头不改代码即可查询
- 不同问法对同一数据返回相同数量
- 结构化查询失败后 RAG 正常回退

### 14.4 回归

- 现有知识库检索指标不下降。
- 现有文件格式解析测试保持通过。
- 全量测试在迁移后的真实“数据总表”上通过。

## 15. 实施顺序

1. 新增结构化表和迁移，不改变现有查询路由。
2. 入库 Excel / CSV 结构化记录。
3. 实现字段目录和查询标签页。
4. 实现规则查询器与参数化执行。
5. 接入知识库问答，保留 RAG 回退。
6. 全量重新索引并做真实问题验收。
7. 视验收结果再决定是否启用模型查询规划器。

## 16. 验收标准

- 新字段不修改代码即可被识别和投影。
- “有哪些/列示/找到/多少个”等问法不再改变结果数量。
- 数量由数据库计算，不依赖模型。
- 全局搜索不会重复计算同一文件。
- Excel / CSV 优先于普通文档中的内嵌表格。
- 原有文档问答和向量检索不回退。
- 设计中的端到端用例全部自动化。

