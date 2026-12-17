"""supabase 包的测试替身。

src/storage/database/supabase_client.py 在模块顶层导入 supabase，但 USE_LOCAL_DB=true
时只返回 SQLite 适配器，create_client 永远不会被调用。这里仅满足导入。
"""


class Client:
    """占位类型，对应 supabase.Client。"""


class ClientOptions:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def create_client(url, key, options=None):
    raise RuntimeError(
        "supabase.create_client 是测试替身，不可用；离线测试请设置 USE_LOCAL_DB=true"
    )
