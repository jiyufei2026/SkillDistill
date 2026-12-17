"""离线测试用的 Coze 运行时 SDK 最小替身。

生产环境由 Coze 运行时提供真实的 coze-coding-dev-sdk，公网 PyPI 不可安装。
本目录仅在测试/CI 中通过 PYTHONPATH 注入（见 .github/workflows/ci.yml），
不会进入生产导入路径。被调用即抛错，避免测试无意中走真实 SDK 分支。
"""


class LLMClient:
    """占位实现：离线测试应设置 USE_LOCAL_LLM=true 走 src/llm/local_llm.py。"""

    def __init__(self, ctx=None, **kwargs):
        raise RuntimeError(
            "coze_coding_dev_sdk.LLMClient 是测试替身，不可用；"
            "离线测试请设置 USE_LOCAL_LLM=true"
        )
