"""测试包：知识库（BM25 + 内网向量混合检索）回归与验收。"""

import os

# 单元测试默认不连生产网关；网关相关用例会显式构造 EmbeddingConfig。
os.environ.setdefault("KB_EMBEDDING_BASE_URL", "")
os.environ.setdefault("KB_EMBEDDING_API_KEY", "")
os.environ.setdefault("KB_EMBEDDING_MODEL", "Qwen3-Embedding-8B-o9w2")
os.environ.setdefault("KB_EMBEDDING_MAX_CHARS", "512")
os.environ.setdefault(
    "KB_EMBEDDING_QUERY_PREFIX",
    "Instruct: 给定一个中文检索查询，检索能够回答该问题的相关段落\nQuery: ",
)
os.environ.setdefault("DEEPSEEK_API_KEY", "")
os.environ.setdefault("DEEPSEEK_BASE_URL", "http://10.128.67.9:30031/v1")
os.environ.setdefault("DEEPSEEK_MODEL", "Qwen36-35B-A3B-QxJr")
os.environ.setdefault("KB_LLM_MODEL", "Qwen36-35B-A3B-QxJr")
