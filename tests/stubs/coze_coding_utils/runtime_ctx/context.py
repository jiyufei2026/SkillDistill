"""coze_coding_utils.runtime_ctx.context.Context 的测试替身。

LocalLLMClient 会忽略 ctx，这里只保证属性可读、可扩展。
"""


class Context:
    def __init__(self, run_id="", space_id="", project_id="", **kwargs):
        self.run_id = run_id
        self.space_id = space_id
        self.project_id = project_id
        for key, value in kwargs.items():
            setattr(self, key, value)
