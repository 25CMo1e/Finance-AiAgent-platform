"""**合成的**知识库测试语料（不是真实业务资料）。

为什么单独放一个模块：语料要能被测试反复写入临时目录（改文件、删文件、失败重试
都得在沙箱里安全进行），所以这里用代码定义内容、按需 ``materialize()``，
而不是往仓库里放一堆二进制附件。

语料刻意设计成：

* 有确切的财务数字、公司名、项目名、比例 —— 用来验证关键词路径（BM25）不退化；
* 「回款变慢 / 收款周期拉长 / 利润质量」这类语义问题，正文里用的是**另一种说法**
  （付款周期延长、结算节奏放缓、利润的现金含量偏低），不把答案词直接写进去，
  否则关键词检索就能命中，向量检索的收益就无从测量；
* 同一段"应收账款"事实分别放在 ``office-demo`` 与 ``other-project`` 两个项目、
  以及 ``internal`` / ``confidential`` 两个密级下，用来验证过滤不能被向量路径绕过。
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

# --------------------------------------------------------------------------- #
# 语料正文
# --------------------------------------------------------------------------- #

ANNUAL_REPORT = """# 意言科技 2025 年度报告摘要（合成测试语料）

> 说明：本文档为测试用合成语料，非任何真实公司的资料。

## 一、经营概况

公司 2025 年营业收入 12,480 万元，较 2024 年的 9,300 万元增长 34.2%。毛利率
42.6%，较上年提升 1.8 个百分点。净利润 3,180 万元，净利率 25.5%。

主要客户为意言科技、泰然AIP 等平台型客户，其中泰然AIP 相关收入 278.2 万元，
占营业收入 2.2%。报告期内坏账计提比例由 0.30% 上调至 0.42%。

## 二、应收账款与客户结算

报告期末应收账款余额 8,600 万元，较上年 5,100 万元增长 68.6%，增速高于收入
增速。应收账款周转率由上年 6.83 次下降至 3.98 次，存货周转率 5.12 次。

下游客户的付款周期由上年平均 45 天延长至 92 天，结算节奏明显放缓；账龄一年
以上的应收账款占比升至 27%，公司已相应上调坏账准备。

## 三、现金流与利润含金量

经营活动现金流净额 1,240 万元，明显低于同期净利润 3,180 万元，差额主要来自
应收账款占用。本期利润的现金含量偏低，收入确认与现金回收之间存在时间差，
需持续关注该差额是否会进一步扩大。

## 四、风险提示

若客户结算节奏继续放慢，应收账款占用将进一步增加，并可能带来坏账损失；
公司将按月跟踪回款进度，对账龄超过一年的客户暂停新增信用额度。
"""

FINANCE_CSV = """指标,2025年,2024年,单位
营业收入,124800,93000,万元
净利润,31800,21600,万元
毛利率,42.6,40.8,%
应收账款余额,86000,51000,万元
应收账款周转天数,92,45,天
应收账款周转率,3.98,6.83,次
存货周转率,5.12,4.91,次
经营活动现金流净额,12400,9800,万元
坏账计提比例,0.42,0.30,%
"""

INDUSTRY_NOTE = """# 半导体设备行业月度观察（合成测试语料）

> 本文档为测试用合成语料，非任何真实机构的资料。

## 行业需求

2025 年国内晶圆厂资本开支同比小幅回落，刻蚀、薄膜沉积设备的招标节奏放缓。
设备厂商普遍反映客户验收周期变长，但订单能见度仍可覆盖未来三个季度。

## 竞争格局

国产替代继续推进，头部厂商在成熟制程的份额稳步提升。行业整体毛利率维持在
35% 至 40% 区间，价格竞争主要集中在成熟机型。
"""

OTHER_PROJECT = """# 其他项目 · 投后底稿（合成测试语料）

> 本文档为测试用合成语料；项目标记 other-project，用于验证项目隔离。

## 客户结算

该项目客户的付款周期由上年平均 45 天延长至 92 天，结算节奏明显放缓，
应收账款周转率由 6.83 次下降至 3.98 次。

## 现金流

经营活动现金流净额低于净利润，利润的现金含量偏低。
"""

CONFIDENTIAL_NOTE = """# 机密风控底稿（合成测试语料）

> 本文档为测试用合成语料；密级标记为 confidential，用于验证密级隔离。

## 专项标记

机密底稿专用标记 ZQ-7391。应收账款周转天数 92 天，账龄一年以上占比 27%，
需在下一次风控会上专项汇报。
"""

# --------------------------------------------------------------------------- #
# 干扰文档：与关键词语义相邻但不含答案，用来让 Recall@5 不再是"语料太小必命中"
# --------------------------------------------------------------------------- #

MEETING_MINUTES = """# 办公会纪要（合成测试语料）

## 议题一：四季度经营安排

各部门确认四季度重点：新产品送样、渠道返利结算、明年预算编制。要求财务部门
在月底前完成费用复盘。

## 议题二：人员安排

研发中心新增 6 个编制，招聘周期预计两个月。行政部负责办公区调整。
"""

PROCUREMENT_CONTRACT = """# 采购框架协议（合成测试语料）

## 第一条 标的与价格

甲方按季度向乙方下达采购订单，单价以订单确认时约定的价格为准，含税总价
不超过年度预算额度。

## 第二条 付款与验收

乙方交付并经甲方验收合格后 30 日内付款。逾期交付的，按合同总额的 0.5‰
每日计算违约金。
"""

OTHER_MONTHLY = """# 其他项目 · 投后月报（合成测试语料）

## 经营数据

本月营业收入 2,140 万元，应收账款余额 6,900 万元，与上月基本持平，账龄结构
未见明显变化，回款情况与预算一致。

## 下月计划

继续跟进大客户的续约谈判，完成季度对账。
"""

INDUSTRY_NEWENERGY = """# 储能行业月度观察（合成测试语料）

## 需求与价格

国内大储招标规模同比回升，电芯价格企稳。系统集成商毛利率普遍在 15% 至 20%
之间，回款依赖业主验收节奏。

## 政策

多地上调独立储能容量补偿标准，项目经济性有所改善。
"""

FINANCE_2024_CSV = """指标,2024年,2023年,单位
营业收入,93000,78000,万元
净利润,21600,16800,万元
毛利率,40.8,39.5,%
应收账款余额,51000,41000,万元
"""

COMPLIANCE_CHECKLIST = """# 合规检查清单（合成测试语料）

## 检查项

1. 授信批文是否齐备，审核意见是否有权签人签字；
2. 合同盖章版本与审批版本是否一致；
3. 关联交易是否已履行回避程序。
"""

TEXT_FILES: dict[str, dict] = {
    "2025年报摘要.md": {"text": ANNUAL_REPORT, "level": "internal", "project": "office-demo"},
    "财务指标_2025.csv": {"text": FINANCE_CSV, "level": "internal", "project": "office-demo"},
    "行业研究_半导体设备.md": {"text": INDUSTRY_NOTE, "level": "internal", "project": "office-demo"},
    "办公会纪要_2025Q4.md": {"text": MEETING_MINUTES, "level": "internal", "project": "office-demo"},
    "合同_采购框架协议.md": {"text": PROCUREMENT_CONTRACT, "level": "internal", "project": "office-demo"},
    "行业研究_新能源储能.md": {"text": INDUSTRY_NEWENERGY, "level": "internal", "project": "office-demo"},
    "合规检查清单.md": {"text": COMPLIANCE_CHECKLIST, "level": "internal", "project": "office-demo"},
    "财务指标_2024.csv": {"text": FINANCE_2024_CSV, "level": "internal", "project": "office-demo"},
    "其他项目_投后底稿.md": {"text": OTHER_PROJECT, "level": "internal", "project": "other-project"},
    "其他项目_投后月报.md": {"text": OTHER_MONTHLY, "level": "internal", "project": "other-project"},
    "机密_风控底稿.md": {"text": CONFIDENTIAL_NOTE, "level": "confidential", "project": "office-demo"},
}

DOCX_NAME = "风控审核意见.docx"
DOCX_META = {"level": "internal", "project": "office-demo"}


def docx_bytes() -> bytes:
    """生成一个最小可解析的 .docx（正文 + 一张表格），供 kb 的 OOXML 解析器读取。"""

    def para(text: str) -> str:
        return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"

    def cell(text: str) -> str:
        return f"<w:tc>{para(text)}</w:tc>"

    rows = [
        ("指标", "数值", "说明"),
        ("毛利率", "42.6%", "较上年提升 1.8 个百分点"),
        ("应收账款周转天数", "92 天", "较上年 45 天延长"),
        ("审核意见", "同意放款", "需按月跟踪应收账款回收情况"),
    ]
    table = "<w:tbl>" + "".join(
        "<w:tr>" + "".join(cell(item) for item in row) + "</w:tr>" for row in rows
    ) + "</w:tbl>"
    body = (
        para("风控审核意见（合成测试语料）")
        + para("本文档为测试用合成语料，非任何真实公司的授信审批文件。")
        + table
        + para("结论：客户结算周期延长，建议每月复核一次信用额度。")
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
        'officedocument.wordprocessingml.document.main+xml"/></Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/officeDocument" Target="word/document.xml"/></Relationships>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", document)
    return buffer.getvalue()


def groups() -> list[dict]:
    """按 (level, project) 分组的文件清单，便于测试分组入库。"""

    buckets: dict[tuple[str, str], list[str]] = {}
    for name, meta in TEXT_FILES.items():
        buckets.setdefault((meta["level"], meta["project"]), []).append(name)
    out = [
        {"level": level, "project": project, "files": sorted(files)}
        for (level, project), files in sorted(buckets.items())
    ]
    out.append({"level": DOCX_META["level"], "project": DOCX_META["project"], "files": [DOCX_NAME]})
    return out


def materialize(dest: Path) -> dict[str, Path]:
    """把语料写到 ``dest``，返回 {文件名: 路径}。"""

    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    for name, meta in TEXT_FILES.items():
        path = dest / name
        path.write_text(meta["text"], encoding="utf-8")
        written[name] = path
    docx_path = dest / DOCX_NAME
    docx_path.write_bytes(docx_bytes())
    written[DOCX_NAME] = docx_path
    return written


# --------------------------------------------------------------------------- #
# 评测金标（合成语料下的期望来源文件）
# --------------------------------------------------------------------------- #

# A. 关键词型：公司名 / 指标名 / 编号 / 年份 / 精确数字，BM25 必须命中。
# 第二个元素是"可接受的正确答案来源"（元组）：同一数字在年报与财务表里都出现，
# 命中任意一个都算法对 —— 金标要按业务事实定，不能只认一个文件。
KEYWORD_QUERIES: list[tuple[str, tuple]] = [
    ("去年营收", "2025年报摘要.md"),
    ("上一财年的收入", "2025年报摘要.md"),
    ("2025 年营业收入", ("2025年报摘要.md", "财务指标_2025.csv")),
    ("应收账款", ("2025年报摘要.md", "财务指标_2025.csv")),
    ("周转率", ("2025年报摘要.md", "财务指标_2025.csv")),
    ("意言", "2025年报摘要.md"),
    ("泰然AIP", "2025年报摘要.md"),
    ("278.2", "2025年报摘要.md"),
    ("0.42", ("2025年报摘要.md", "财务指标_2025.csv")),
    ("毛利率 审核意见", DOCX_NAME),
]

# B. 语义型：语料里有对应事实，但正文用的是别的说法
SEMANTIC_QUERIES: list[tuple[str, tuple]] = [
    ("回款变慢", "2025年报摘要.md"),
    ("客户回款情况恶化", "2025年报摘要.md"),
    ("收款周期拉长", "2025年报摘要.md"),
    ("利润质量", "2025年报摘要.md"),
    ("经营现金流是否支撑账面利润", "2025年报摘要.md"),
    ("应收账款增长是否可能带来坏账风险", "2025年报摘要.md"),
]
