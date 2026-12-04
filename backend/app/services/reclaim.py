"""收回交付责任：执行器失联与人工撤回共用同一条办理边界和死信投递入口。

两条收回路径（``worker`` 心跳失联、``lease`` 人工撤回）原先各自实现了一遍
收回逻辑，且跨模块写入不能落库。这里收拢为一个共用入口：

- :meth:`ReclaimDelivery.reclaim_lease` 是唯一的收回办理边界，负责把租约置为
  已撤回、记录实际收回依据，并保证同一租约只交付一次；
- :meth:`ReclaimDelivery.deliver_deadletter` 是唯一的死信投递入口，生成带受理
  编号和收回依据的死信，接手端凭受理编号恢复，回读死信可还原收回依据；
- :meth:`ReclaimDelivery.record_handling` 把死信确认结果回写到租约处置清单。

并发与重启语义：
- 进程内交付台账保证失联与人工撤回并发时同一租约只产生一个交付结果；
- 租约上的持久标记（``收回状态`` / ``死信编号``）在网关重启、回执迟到时仍然
  有效，迟到的失联不会二次派发，同一业务去向仍可凭受理编号追查。
"""
from __future__ import annotations

from datetime import datetime
from threading import RLock
from typing import Any

from app.store import store

# 收回来源，写入死信与租约处置清单，便于核对实际接手依据。
SOURCE_LOST_CONTACT = "执行器失联"
SOURCE_MANUAL_WITHDRAW = "人工撤回"

# 租约处置清单里的交付状态。
DELIVERY_DELIVERED = "已交付死信"
DELIVERY_HANDLED = "死信已处置"


class ReclaimDelivery:
    """收拢两条收回路径的共用交付责任。"""

    def __init__(self) -> None:
        # 进程内办理锁与交付台账：并发的失联/撤回在同一租约上串行裁决。
        self._lock = RLock()
        self._ledger: set[int] = set()

    @staticmethod
    def _now() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def reclaim_lease(
        self,
        lease: dict[str, Any],
        *,
        source: str,
        basis: str,
        worker: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """唯一的收回办理边界。

        幂等且单交付：已收回的租约（含网关重启后迟到的失联回执）不会再次派发，
        直接返回既有交付结果；并发调用只允许一个交付结果落库。
        """
        lease_id = int(lease["id"])
        with self._lock:
            existing = self._existing_delivery(lease)
            if existing is not None:
                return existing
            # 台账兜住同进程内的并发办理，持久标记兜住跨请求/重启的重复办理。
            if lease_id in self._ledger:
                return self._existing_delivery(lease) or {"lease_id": lease_id}

            lease["status"] = "已撤回"
            lease["pending"] = False
            lease["abnormal"] = True
            lease["收回状态"] = DELIVERY_DELIVERED
            lease["收回依据"] = basis
            lease["收回来源"] = source
            lease["收回时间"] = self._now()
            if worker is not None and worker.get("执行器编号"):
                lease["收回执行器"] = worker["执行器编号"]

            deadletter = self.deliver_deadletter(
                lease, source=source, basis=basis, worker=worker
            )
            lease["死信编号"] = deadletter["死信编号"]
            lease["受理编号"] = deadletter["受理编号"]
            self._ledger.add(lease_id)
            return {
                "lease_id": lease_id,
                "deadletter_id": deadletter["id"],
                "死信编号": deadletter["死信编号"],
                "受理编号": deadletter["受理编号"],
                "收回依据": basis,
                "收回来源": source,
            }

    def deliver_deadletter(
        self,
        lease: dict[str, Any],
        *,
        source: str,
        basis: str,
        worker: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """唯一的死信投递入口：生成接手端可核对、可恢复的死信记录。"""
        dead_rows = store.rows("deadletter")
        new_id = max((int(row.get("id", 0)) for row in dead_rows), default=0) + 1
        # 死信编号生成语义保持不变：DL- 拼租约主键，单笔撤回仍稳定可复算。
        letter_no = f"DL-{lease['id']}"
        acceptance_no = f"ACC-{new_id:04d}"
        executor_no = ""
        if worker is not None:
            executor_no = worker.get("执行器编号", "")
        if not executor_no:
            executor_no = lease.get("负责人", "")
        record = {
            "id": new_id,
            "死信编号": letter_no,
            "原始队列": lease.get("任务类型", ""),
            "失败原因": "租约超时未确认",
            "重投次数": 0,
            "负责人": lease.get("负责人", ""),
            "附注": "",
            "status": "草稿",
            "pending": True,
            "abnormal": True,
            # 收回依据与接手线索：读取死信即可还原实际收回依据并按受理编号恢复。
            "来源租约": lease["id"],
            "来源租约编号": lease.get("租约编号", ""),
            "收回来源": source,
            "收回依据": basis,
            "受理编号": acceptance_no,
            "接手执行器": executor_no,
            "交付时间": self._now(),
        }
        dead_rows.append(record)
        return record

    def record_handling(
        self, deadletter: dict[str, Any], action: str, target_status: str
    ) -> None:
        """死信队列沿用原确认动作，处置结果回写租约处置清单。"""
        lease_id = deadletter.get("来源租约")
        if lease_id is None:
            return
        lease = store.find("lease", lease_id)
        if lease is None:
            return
        lease["死信状态"] = target_status
        lease["死信处置动作"] = action
        lease["死信受理编号"] = deadletter.get("受理编号", "")
        lease["处置时间"] = self._now()
        if target_status in ("已确认", "已撤回"):
            lease["收回状态"] = DELIVERY_HANDLED

    @staticmethod
    def _existing_delivery(lease: dict[str, Any]) -> dict[str, Any] | None:
        letter_no = lease.get("死信编号")
        if not letter_no:
            return None
        return {
            "lease_id": int(lease["id"]),
            "死信编号": letter_no,
            "受理编号": lease.get("受理编号", ""),
            "收回依据": lease.get("收回依据", ""),
            "收回来源": lease.get("收回来源", ""),
            "redelivered": True,
        }

    def reset(self) -> None:
        """清空进程内交付台账（测试或重启演练用）；持久裁决仍以租约标记为准。"""
        with self._lock:
            self._ledger.clear()


# 进程内单例：两条收回路径与死信回写共用同一份交付责任和台账。
reclaim_delivery = ReclaimDelivery()
