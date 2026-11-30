# -*- coding: utf-8 -*-
class JobError(Exception):
    """带简体中文说明的作业错误。"""


class PayloadTooLarge(JobError):
    """请求体超上限（对应 413）。"""
