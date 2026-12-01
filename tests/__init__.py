"""测试包：知识库（BM25 + 本地向量混合检索）回归与验收。"""

import os

# 单元测试默认走本地向量模型，保证离线、可重复；网关相关用例会显式构造
# EmbeddingConfig，不依赖 .env 里的生产地址。
os.environ.setdefault("KB_EMBEDDING_BASE_URL", "")
os.environ.setdefault("KB_EMBEDDING_API_KEY", "")
os.environ.setdefault("KB_EMBEDDING_MODEL", "BAAI/bge-small-zh-v1.5")
os.environ.setdefault("KB_EMBEDDING_MAX_CHARS", "512")
os.environ.setdefault(
    "KB_EMBEDDING_QUERY_PREFIX", "为这个句子生成表示以用于检索相关文章："
)
os.environ.setdefault("DEEPSEEK_API_KEY", "")
os.environ.setdefault("DEEPSEEK_BASE_URL", "http://10.128.67.9:30031/v1")
os.environ.setdefault("DEEPSEEK_MODEL", "Qwen3.8-Flash-Next-bQzB")
os.environ.setdefault("KB_LLM_MODEL", "Qwen3.8-Flash-Next-bQzB")
