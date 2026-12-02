## 自选证券 (server_type="selfstock")

同一账号的默认自选分类在同花顺 App 和 iFinD 终端之间同步。读取自选清单和新增自选证券均使用该分类。查询常用数据时，可使用默认清单或指定标准同花顺代码。

| 工具名称 | 功能说明 | 参数 |
|---------|---------|------|
| `get_watchlist` | 获取自选清单 | `market` 可省略，省略时查询全部市场。指定时可选 `A股`、`基金`、`债券`、`指数`、`港股`、`美股`。 |
| `get_watchlist_data` | 查询A股或基金的最新预置数据 | `market` 和 `dataType` 必填。`thscodes` 可省略，省略时使用默认自选清单。多个标准同花顺代码以逗号拼成一个字符串，超出上限时取清单前20只。 |
| `update_watchlist` | 向默认分类新增证券 | `action` 和 `thscodes` 必填。`action` 仅支持 `add`，每日最多新增100只。多个标准同花顺代码以逗号拼成一个字符串。 |

### 常用数据类型

每次选择一种与 `market` 对应的 `dataType`。如需自定义指标或历史区间，先取自选清单，再按证券市场选择指标查询。

| `market` | `dataType` 可选值 |
|----------|--------------------|
| `A股` | A股实时行情、A股日行情、基本信息、市值规模、行业主营、利润表核心科目、资产负债表核心科目、现金流量表核心科目、估值水平、财务成长能力、财务偿债能力、财务盈利能力 |
| `基金` | 基金基本信息、场内实时行情、基金净值业绩 |

### 返回与新增

- 解析 `data.result.content[0].text` 中的 JSON。`get_watchlist` 返回的清单通常位于解析结果的 `data.data`，条目含 `name` 和 `thscode`。`get_watchlist_data` 返回的表格通常位于解析结果的 `data`，格式为 Markdown 文本。
- 仅在用户明确要求新增时调用 `update_watchlist`，使用对应证券的标准同花顺代码。市场或代码有歧义时，先按[证券市场类别判断](security_market.md)核对。根据实际响应判断新增结果。

### 脚本调用示例

以下示例保存于技能根目录后执行。Python 需安装 `requests`。示例自动执行两项读取，新增时调用 `addWatchlist` 或 `add_watchlist` 并传入用户指定的标准代码。

```javascript
const { call } = require('./scripts/call-node.js');

async function main() {
    const list = await call("selfstock", "get_watchlist", { market: "A股" });
    const data = await call("selfstock", "get_watchlist_data", {
        market: "A股",
        dataType: "基本信息",
        thscodes: "300033.SZ"
    });
    console.log(JSON.stringify({ list, data }, null, 2));
}

async function addWatchlist(thscodes) {
    return call("selfstock", "update_watchlist", { action: "add", thscodes });
}

main().catch(console.error);
```

```python
from scripts.call import call


def add_watchlist(thscodes):
    return call("selfstock", "update_watchlist", {"action": "add", "thscodes": thscodes})


watchlist = call("selfstock", "get_watchlist", {"market": "A股"})
data = call("selfstock", "get_watchlist_data", {
    "market": "A股",
    "dataType": "基本信息",
    "thscodes": "300033.SZ"
})
print(watchlist)
print(data)
```
