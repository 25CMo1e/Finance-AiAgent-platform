#!/bin/zsh
# 双击即可启动「AI 平台 Demo」本地工作台（仅本机可访问）。
cd "$(dirname "$0")" || exit 1

# 优先用项目自己的 .venv（知识库问答的内网向量依赖装在这里）；
# 没有 .venv 时退回系统 python3：功能都在，只是知识库检索退化为纯关键词（页面会提示）。
if [ -x ".venv/bin/python" ]; then
  exec .venv/bin/python gui.py "$@"
fi

echo "提示：未找到 .venv，知识库将只走关键词检索（BM25）。"
echo "要启用向量检索，请先按 README 3.4 建 .venv 并安装依赖。"
exec python3 gui.py "$@"
