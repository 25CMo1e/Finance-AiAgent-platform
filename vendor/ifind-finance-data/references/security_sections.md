## 证券深度资料 (server_type="market")

`get_security_sections` 面向单只证券的研究主题，按主题匹配一组预置资料。查询具体指标或比较多只证券时，使用对应市场的指标查询。需要对多只证券分别获取成套主题资料时，按证券拆开请求。

| 参数 | 类型 | 说明 |
|------|------|------|
| `market` | 字符串，必填 | `A股` 或 `基金`。 |
| `query` | 字符串，必填 | 写明一只证券的名称或代码，以及想查的资料主题。主题较多时按研究问题拆开请求。 |

| 市场 | 常见主题 |
|------|----------|
| A股 | 公司基本资料、近期行情、行业主营、股本与股东结构、财务分析、IPO与再融资、经营重大事项。 |
| 基金 | 基本信息、业绩净值、绩效评价与归因、持仓配置。 |

解析 `data.result.content[0].text` 中的 JSON。解析结果的 `data.answer` 通常包含 `summary` 和 `sub_answer_1` 等子结果，每项对应匹配到的一组主题资料，可包含标题、表格和说明文本。按实际返回主题组织结果。

### 脚本调用示例

以下示例保存于技能根目录后执行。Python 需安装 `requests`。

```javascript
const { call } = require('./scripts/call-node.js');

async function main() {
    const result = await call("market", "get_security_sections", {
        market: "A股",
        query: "同花顺的公司基本资料"
    });
    console.log(JSON.stringify(result, null, 2));
}

main().catch(console.error);
```

```python
from scripts.call import call

result = call("market", "get_security_sections", {
    "market": "A股",
    "query": "同花顺的公司基本资料"
})
print(result)
```
