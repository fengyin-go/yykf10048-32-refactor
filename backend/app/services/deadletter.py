"""死信队列领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.reclaim import reclaim_delivery


class DeadletterService(BaseModuleService):
    def after_action(self, entry, action):
        # 死信队列沿用原确认动作，处置结果回写租约处置清单，
        # 读取原单时可凭受理编号与收回依据核对实际接手情况。
        target = self.ACTION_RULES.get(action)
        if target:
            reclaim_delivery.record_handling(entry, action, target)

    MODULE = "deadletter"
    ENTITY = "死信"
    OPERATION_TERM = "死信确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["死信编号", "原始队列", "失败原因", "重投次数", "负责人", "附注"]
    REQUIRED_FIELDS = ["死信编号", "原始队列", "失败原因"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"死信确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
