"""执行器状态领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.services.base import BaseModuleService
from app.services.reclaim import SOURCE_LOST_CONTACT, reclaim_delivery
from app.store import store


class WorkerService(BaseModuleService):
    def after_create(self, entry):
        try:
            last = datetime.strptime(entry.get("上次心跳", ""), "%Y-%m-%d %H:%M")
            if datetime.now() - last > timedelta(seconds=30):
                entry["abnormal"] = True
                executor_no = entry.get("执行器编号")
                # 失联收回与人工撤回共用同一条办理边界和死信投递入口；
                # 迟到的失联回执命中已收回租约时不会二次派发。
                for lr in store.rows("lease"):
                    if lr.get("负责人") == executor_no:
                        reclaim_delivery.reclaim_lease(
                            lr,
                            source=SOURCE_LOST_CONTACT,
                            basis=f"执行器{executor_no}心跳失联收回",
                            worker=entry,
                        )
        except Exception:
            pass

    MODULE = "worker"
    ENTITY = "执行器"
    OPERATION_TERM = "状态确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["执行器编号", "运行状态", "当前任务", "上次心跳", "负责人", "附注"]
    REQUIRED_FIELDS = ["执行器编号", "运行状态", "当前任务"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"状态确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
