## 市场统计报表 (server_type="market")

`market_statistics` 按业务专题匹配预置报表，适用于全市场概况、行业或地区分布、批量机构比较等统计任务。常见主题包括市场交易、发行融资、股东股权、并购重组、财务估值、预测评级、债券信用及基金资产配置。已指定少量证券及明确指标时，使用对应市场的指标查询。

| 参数 | 类型 | 说明 |
|------|------|------|
| `market` | 字符串，必填 | 每次选择一个市场类别，跨类别需求分别请求。 |
| `query` | 字符串，必填 | 用自然语言说明业务主题、市场或产品范围、对象、日期、统计口径及筛选条件。可直接描述需求。 |

| `market` | 查询范围 |
|----------|----------|
| `A股` | 沪深京股票、相关行业及券商业务，并覆盖新三板、区域股权市场。 |
| `全球股票` | 港股、台股、美股及其他海外股票市场、中概股和全球交易所。在 `query` 指明具体市场。 |
| `基金` | 基金及ETF、银行理财、私募、信托、养老金、REITs、票据及其他资管产品。 |
| `债券` | 境内外债券发行、交易、收益率、信用状况及发行主体。 |
| `期货期权` | 商品期货、股指期货、国债期货和期权。 |
| `外汇` | 外汇行情、成交及市场参与机构。 |

### 返回与核对

- 解析 `data.result.content[0].text` 中的 JSON。解析结果的 `data.answer` 通常包含 `summary` 和 `sub_answer_1` 等子结果，各子结果可包含报表名称、路径、表格和 CSV 下载链接。
- 预置报表的日期频率、范围或字段可能只覆盖部分需求。检查实际返回的日期、口径和单位，指出缺项，必要时用证券指标查询补充。

### 脚本调用示例

以下示例保存于技能根目录后执行。Python 需安装 `requests`。

```javascript
const { call } = require('./scripts/call-node.js');

async function main() {
    const result = await call("market", "market_statistics", {
        market: "A股",
        query: "查询2025年10月末沪深京三市总市值及流通市值的统计报表"
    });
    console.log(JSON.stringify(result, null, 2));
}

main().catch(console.error);
```

```python
from scripts.call import call

result = call("market", "market_statistics", {
    "market": "A股",
    "query": "查询2025年10月末沪深京三市总市值及流通市值的统计报表"
})
print(result)
```
