## 证券市场类别判断 (server_type="market")

用户提供了证券代码、全称或简称，且现有上下文仍无法确定所属市场时，调用 `security_market_judge` 辅助识别。每次传入一个明确的证券名称或代码。

| 工具名称 | 功能说明 | 典型参数 |
|---------|---------|---------|
| `security_market_judge` | 匹配证券候选并返回其市场类型和标准代码 | `{"security": "160211"}` |

### 返回与后续路由

- 解析 `data.result.content[0].text` 中的 JSON。候选数组通常位于解析结果的 `data.data`。候选含 `市场类型`、`细分市场类型`、`证券简称`、`同花顺代码`，`data.attention` 提供识别提示。
- 按匹配的证券主体加载对应市场的文档。服务返回的细分类别可能需要映射，例如 `基金_公募基金` 对应基金文档。
- 一个代码可能同时匹配指数和基金，或匹配同一基金的不同市场代码。结合用户指定的品种、全称或后缀核对候选，仍有歧义时请用户确认。无匹配时，可请用户提供完整名称或带后缀的代码。

### 脚本调用示例

以下示例保存于技能根目录后执行。Python 需安装 `requests`。

```javascript
const { call } = require('./scripts/call-node.js');

async function main() {
    const result = await call("market", "security_market_judge", { security: "160211" });
    console.log(JSON.stringify(result, null, 2));
}

main().catch(console.error);
```

```python
from scripts.call import call

result = call("market", "security_market_judge", {"security": "160211"})
print(result)
```
