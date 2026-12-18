"""LLM 配置收敛点。

模型名与 endpoint 不再散落在业务代码里，统一从这里读环境变量：

- ``LLM_MODEL``：业务侧（Coze 运行时 / 兼容客户端）使用的模型名
- ``DEEPSEEK_API_KEY`` / ``DEEPSEEK_BASE_URL`` / ``DEEPSEEK_MODEL``：
  本地 OpenAI 兼容客户端使用
"""

import os
from typing import Optional, Tuple

# Coze 运行时默认模型；可用 LLM_MODEL 覆盖
DEFAULT_MODEL_NAME = "doubao-seed-2-0-lite-260215"
# 本地 OpenAI 兼容端点的默认值；可用 DEEPSEEK_* 覆盖
DEFAULT_LOCAL_MODEL_NAME = "deepseek-chat"
DEFAULT_LOCAL_BASE_URL = "https://api.deepseek.com/v1"


def resolve_model_name() -> str:
    """返回业务侧请求使用的模型名：``LLM_MODEL`` 优先，其次内置默认值。"""
    return os.getenv("LLM_MODEL") or DEFAULT_MODEL_NAME


def resolve_local_llm_settings() -> Tuple[Optional[str], str, str]:
    """返回本地 OpenAI 兼容客户端所需的 ``(api_key, base_url, model)``。"""
    return (
        os.getenv("DEEPSEEK_API_KEY"),
        os.getenv("DEEPSEEK_BASE_URL") or DEFAULT_LOCAL_BASE_URL,
        os.getenv("DEEPSEEK_MODEL") or DEFAULT_LOCAL_MODEL_NAME,
    )
