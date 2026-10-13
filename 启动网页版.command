#!/bin/zsh
# 双击启动「办公室网页版」：同一局域网内的同事用浏览器即可访问。
# 口令优先级：--token 参数 > .env 的 COMPS_GUI_TOKEN > 自动生成（终端会打印分享链接）。
cd "$(dirname "$0")" || exit 1

PORT="${COMPS_GUI_PORT:-8765}"

# 优先用项目自己的 .venv（知识库问答的本地向量需要它）；没有就退回系统 python3，
# 此时系统仍可用，只是知识库检索退化为纯关键词（页面会提示）。
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
  echo "使用项目虚拟环境：.venv（含本地向量依赖）"
else
  PY="$(command -v python3)"
  if [ -z "$PY" ]; then
    echo "没找到 python3。请先安装 Python 3.9+（https://www.python.org/downloads/）后重试。"
    read -r "?按回车关闭…"
    exit 1
  fi
  echo "提示：未找到 .venv，知识库只走关键词检索（BM25）。要启用向量检索请先按 README 3.4 建 .venv。"
fi

echo "启动中…稍后终端会打印「同事访问」链接（含访问口令），发到群里即可。"
echo "保持这个窗口开着；关掉窗口或电脑休眠，服务就停了。"
exec "$PY" gui.py --lan --port "$PORT"
