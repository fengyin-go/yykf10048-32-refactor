"""租约分配领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.reclaim import SOURCE_MANUAL_WITHDRAW, reclaim_delivery


class LeaseService(BaseModuleService):
    def after_create(self, entry):
        from app.store import store
        ttype = entry.get("任务类型", "")
        for row in store.rows("quota"):
            if row.get("配额名称", "") == ttype:
                rem = int(row.get("剩余额度", 0))
                if rem <= 0:
                    entry["abnormal"] = True
                    entry["附注"] = "配额已用完"
                else:
                    row["剩余额度"] = str(rem - 1)
                break

    def after_action(self, entry, action):
        # 人工撤回与执行器失联共用同一条办理边界和死信投递入口；
        # 若失联路径已经交付，这里只取回既有交付结果，不再二次派发。
        if action == "回收确认" or entry.get("status") == "已撤回":
            reclaim_delivery.reclaim_lease(
                entry,
                source=SOURCE_MANUAL_WITHDRAW,
                basis=f"租约{entry.get('租约编号', entry['id'])}人工撤回收回",
            )

    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["租约编号", "任务类型", "分配时间", "过期时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"租约确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
