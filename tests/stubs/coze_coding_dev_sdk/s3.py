"""coze_coding_dev_sdk.s3 的测试替身（仅在 USE_LOCAL_STORAGE=false 时才会被实例化）。"""


class S3SyncStorage:
    def __init__(self, *args, **kwargs):
        raise RuntimeError(
            "coze_coding_dev_sdk.s3.S3SyncStorage 是测试替身，不可用；"
            "离线测试请设置 USE_LOCAL_STORAGE=true"
        )
