# -*- coding: utf-8 -*-
"""作业错误：中文说明给用户看，`code` 给客户端做分支。

为什么要有 `code`：客户端只能靠中文文案分支是不可维护的——文案一改（比如把
「预览已过期」改成「预览已失效」），前端的自动恢复逻辑就会静默失效。默认码
`bad_request` 覆盖绝大多数参数校验错误，只有客户端需要区别对待的场景才显式给码：

| code                | HTTP | 场景                            | 客户端建议动作             |
|---------------------|------|---------------------------------|----------------------------|
| `bad_request`       | 400  | 参数/格式校验失败               | 展示 `error`               |
| `payload_too_large` | 413  | 请求体超过 300 MB               | 提示换小文件               |
| `preview_invalid`   | 400  | 预览 token 格式不合法           | 重新上传                   |
| `preview_expired`   | 400/404 | 预览 token 已超过保留期      | 重新生成预览（文件还在手边）|
| `record_not_found`  | 400  | `job_id` 指向的记录已被清理     | 重新上传                   |
| `record_conflict`   | 400  | 记录已提交/已完成，拒绝重复打印 | 刷新历史，不要重试         |
"""


class JobError(Exception):
    """带简体中文说明的作业错误。

    ``code`` 默认 ``bad_request``；需要客户端区别对待时在抛出处显式指定。
    """

    code: str = "bad_request"

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code


class PayloadTooLarge(JobError):
    """请求体超上限（对应 413）。"""

    code = "payload_too_large"


class RecordNotFound(JobError):
    """`job_id` 指向的记录不存在（已被清理或从未创建）。"""

    code = "record_not_found"


class RecordConflict(JobError):
    """记录已提交/已完成，拒绝重复打印。"""

    code = "record_conflict"


class PreviewInvalid(JobError):
    """预览 token 形状不合法。"""

    code = "preview_invalid"


class PreviewExpired(JobError):
    """预览 token 已过期（产物超过保留期）。"""

    code = "preview_expired"
