"""Schema v3 校验：预设与会话载荷的统一入口。

0.10.x 是破坏性重构窗口（约定 3.3）：旧版（v1 / v2）数据不迁移、
不半应用，只接受版本恰好等于 SCHEMA_VERSION 的载荷。任何其他
版本（更旧或更新）都整体拒绝，提示由调用方给出。
"""

__xneko_framework__ = True

FORMAT_TAG = "xneko_prefs"

SCHEMA_VERSION = 3


def validate_payload(data):
    """Return True only for a v3 XNeko payload dict.

    校验严格按"允许列表"进行：必须是字典、格式标识正确、版本字段
    存在且等于 3。工具级内容（tools 块）由 prefs_io 的 _classify
    逐项过滤，这里只做信封级门禁。
    """
    if not isinstance(data, dict):
        return False
    if data.get("format") != FORMAT_TAG:
        return False
    if data.get("version") != SCHEMA_VERSION:
        return False
    return True
