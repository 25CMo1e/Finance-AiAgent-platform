## 使用帮助 (server_type="help")

使用 `get_help_info` 查询当前账号权益、用量余额、产品权限、常见问答和工具使用指南。遇到限流、额度或工具权限问题时，可先查看账号权益及用量，再安排请求。

| 步骤 | 参数 | 用途 |
|------|------|------|
| 查询帮助目录 | `{"mode": "search"}` | 查找当前可用的帮助子接口及其调用说明，省略 `params`。 |
| 执行帮助查询 | `{"mode": "call", "params": "{\"function_name\":\"get_account_quota_balance\"}"}` | 按目录填写子接口及所需字段，将参数对象序列化为 JSON 字符串传入 `params`。 |

### 可查内容

下表列出帮助目录中的子接口示例。执行时以 `search` 返回的名称和参数要求为准。

| `function_name` | 查询内容 |
|-----------------|----------|
| `get_account_entitlements` | 当前账号的权益类型、功能权限、用量上限及 QPS。 |
| `get_account_quota_balance` | 当月通用请求、CSV 生成及专项工具剩余用量，含预计刷新时间。 |
| `get_product_users_entitlements` | 产品面向各类用户的功能划分、权益及限制。 |
| `get_FAQs` | 产品功能、数据范围、使用技巧、权益计费等常见问答。 |
| `get_tool_using_tips` | 工具选择、能力边界、调用方式及常见误区。 |

两步均可解析 `data.result.content[0].text` 中的 JSON。帮助目录和正文通常位于解析结果的 `answer`，格式为文本。执行具体数据查询时使用本技能参考文档中的服务类型和工具名称。

### 脚本调用示例

以下示例保存于技能根目录后执行。Python 需安装 `requests`。示例先查目录，再请求用量余额。

```javascript
const { call } = require('./scripts/call-node.js');

async function main() {
    const helpType = "get_account_quota_balance";
    const found = await call("help", "get_help_info", { mode: "search" });
    const catalog = JSON.parse(found.data.result.content[0].text).answer;
    if (typeof catalog !== "string" || !catalog.includes(helpType)) {
        throw new Error("帮助目录中没有找到用量余额查询");
    }

    const result = await call("help", "get_help_info", {
        mode: "call",
        params: JSON.stringify({ function_name: helpType })
    });
    console.log(JSON.stringify(result, null, 2));
}

main().catch(console.error);
```

```python
import json
from scripts.call import call

help_type = "get_account_quota_balance"
found = call("help", "get_help_info", {"mode": "search"})
catalog = json.loads(found["data"]["result"]["content"][0]["text"])["answer"]
if not isinstance(catalog, str) or help_type not in catalog:
    raise RuntimeError("帮助目录中没有找到用量余额查询")

result = call("help", "get_help_info", {
    "mode": "call",
    "params": json.dumps({"function_name": help_type})
})
print(result)
```
