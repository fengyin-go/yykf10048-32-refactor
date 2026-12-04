# 收回交付重构测试：失联与人工撤回共用办理边界和死信投递入口。
# 每个用例用独立临时库并重置单例，避免与示例数据的主键、编号相互干扰。
import pytest

from app.services import SERVICES
from app.services.reclaim import reclaim_delivery
from app.store import store


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "reclaim.sqlite3"))
    store.path = tmp_path / "reclaim.sqlite3"
    store.reset()
    reclaim_delivery.reset()
    yield
    store.reset()
    reclaim_delivery.reset()


def _make_lease(no, owner):
    entry, missing = SERVICES["lease"].create_entry(
        {
            "租约编号": no,
            "任务类型": f"T-{no}",
            "分配时间": "2026-12-01 00:00",
            "过期时间": "2026-12-02 00:00",
            "负责人": owner,
            "附注": "",
        }
    )
    assert not missing
    return entry


def _lost_worker(executor_no, current):
    entry, missing = SERVICES["worker"].create_entry(
        {
            "执行器编号": executor_no,
            "运行状态": "失联",
            "当前任务": current,
            "上次心跳": "2000-01-01 00:00",
            "负责人": executor_no,
            "附注": "",
        }
    )
    assert not missing
    return entry


def _deadletters_for(lease_id):
    return [
        row
        for row in SERVICES["deadletter"].list_entries(page=1, size=1000)[0]
        if row.get("来源租约") == lease_id
    ]


class TestReclaimDelivery:
    def test_unlinked_worker_keeps_draft_fields(self):
        # 按原参数提交无关联执行器：仍是草稿，不触发任何收回或死信。
        before = len(SERVICES["deadletter"].list_entries(page=1, size=1000)[0])
        entry, missing = SERVICES["worker"].create_entry(
            {
                "执行器编号": "W-NOPE",
                "运行状态": "正常",
                "当前任务": "无",
                "上次心跳": "2099-01-01 00:00",
                "负责人": "无人值守",
                "附注": "",
            }
        )
        assert missing == []
        assert entry["status"] == "草稿"
        assert entry["pending"] is True
        assert entry["abnormal"] is False
        assert entry["执行器编号"] == "W-NOPE"
        after = len(SERVICES["deadletter"].list_entries(page=1, size=1000)[0])
        assert before == after

    def test_manual_withdraw_status_fields_and_dl_number_semantics(self):
        lease = _make_lease("L32", "W32")
        result, message = SERVICES["lease"].run_action(lease["id"], "撤回记录")
        assert result is not None
        # 正常场景既有状态字段语义保持。
        assert result["status"] == "已撤回"
        assert result["pending"] is False
        assert result["abnormal"] is True
        assert "已撤回记录" in message
        # 死信编号生成语义保持：DL- 拼租约主键。
        assert result["死信编号"] == f"DL-{lease['id']}"
        assert result["受理编号"].startswith("ACC-")
        dls = _deadletters_for(lease["id"])
        assert len(dls) == 1
        assert dls[0]["死信编号"] == f"DL-{lease['id']}"

    def test_delivery_is_durable_across_restart_and_late_lost_contact(self):
        # 接手端实际领走 L32 后断线：失联路径先交付一次。
        lease = _make_lease("L32", "W32")
        worker = _lost_worker("W32", "L32")
        assert worker["abnormal"] is True
        lease_id = lease["id"]
        assert len(_deadletters_for(lease_id)) == 1
        first = SERVICES["lease"].get_entry(lease_id)
        letter_no, acceptance_no = first["死信编号"], first["受理编号"]

        # 网关重启：清空进程内交付台账，只保留持久化的租约/死信标记。
        reclaim_delivery.reset()

        # 迟到的 W32 失联再次到达，不能派第二次。
        _lost_worker("W32", "L32")
        assert len(_deadletters_for(lease_id)) == 1
        reloaded = SERVICES["lease"].get_entry(lease_id)
        assert reloaded["死信编号"] == letter_no
        assert reloaded["受理编号"] == acceptance_no
        assert reloaded["status"] == "已撤回"

    def test_concurrent_lost_contact_and_manual_withdraw_single_delivery(self):
        import threading

        lease = _make_lease("L32", "W32")
        lease_id = lease["id"]
        barrier = threading.Barrier(2)
        failures = []

        def withdraw():
            barrier.wait()
            try:
                SERVICES["lease"].run_action(lease_id, "撤回记录")
            except Exception as exc:  # pragma: no cover - 仅用于失败断言
                failures.append(repr(exc))

        def lost_contact():
            barrier.wait()
            try:
                _lost_worker("W32", "L32")
            except Exception as exc:  # pragma: no cover
                failures.append(repr(exc))

        t1 = threading.Thread(target=withdraw)
        t2 = threading.Thread(target=lost_contact)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert failures == []
        assert len(_deadletters_for(lease_id)) == 1
        result = SERVICES["lease"].get_entry(lease_id)
        assert result["status"] == "已撤回"
        assert result["死信编号"] == f"DL-{lease_id}"

    def test_deadletter_keeps_reclaim_basis_and_acceptance_trace(self):
        lease = _make_lease("L33", "W33")
        _lost_worker("W33", "L33")
        dl = _deadletters_for(lease["id"])[0]
        # 死信读取必须能还原实际收回依据与接手线索。
        assert dl["收回来源"] == "执行器失联"
        assert dl["收回依据"] == "执行器W33心跳失联收回"
        assert dl["来源租约"] == lease["id"]
        assert dl["来源租约编号"] == "L33"
        assert dl["接手执行器"] == "W33"
        assert dl["受理编号"].startswith("ACC-")
        lease_row = SERVICES["lease"].get_entry(lease["id"])
        assert lease_row["收回依据"] == dl["收回依据"]
        assert lease_row["受理编号"] == dl["受理编号"]

    def test_deadletter_confirm_writes_back_lease_disposition(self):
        lease = _make_lease("L32", "W32")
        SERVICES["lease"].run_action(lease["id"], "撤回记录")
        dl = _deadletters_for(lease["id"])[0]

        # 死信队列沿用重构后的投递入口继续原确认动作。
        confirmed, message = SERVICES["deadletter"].run_action(dl["id"], "死信确认")
        assert confirmed is not None
        assert confirmed["status"] == "已确认"
        lease_row = SERVICES["lease"].get_entry(lease["id"])
        assert lease_row["收回状态"] == "死信已处置"
        assert lease_row["死信状态"] == "已确认"
        assert lease_row["死信处置动作"] == "死信确认"
        assert lease_row["死信受理编号"] == dl["受理编号"]
        assert lease_row["处置时间"]

    def test_independent_lease_keeps_own_basis_and_reconnect_restores_by_acceptance(self):
        l32 = _make_lease("L32", "W32")
        SERVICES["lease"].run_action(l32["id"], "撤回记录")
        l33 = _make_lease("L33", "W33")
        _lost_worker("W33", "L33")

        dl32 = _deadletters_for(l32["id"])[0]
        dl33 = _deadletters_for(l33["id"])[0]
        # 不同业务去向独立、可追查，互不串单。
        assert dl32["受理编号"] != dl33["受理编号"]
        assert dl33["收回依据"] == "执行器W33心跳失联收回"

        # L32 接手端重连后按原受理编号恢复到同一张死信。
        rows = SERVICES["deadletter"].list_entries(page=1, size=1000)[0]
        restored = next(row for row in rows if row.get("受理编号") == dl32["受理编号"])
        assert restored["id"] == dl32["id"]
        assert restored["来源租约编号"] == "L32"
        assert restored["收回依据"] == "租约L32人工撤回收回"

    def test_non_failure_action_response_keeps_legacy_fields_only(self):
        # 未触发失败时动作响应仍保留旧字段，不附带收回/死信痕迹。
        lease = _make_lease("L-OK", "W-OK")
        result, _ = SERVICES["lease"].run_action(lease["id"], "提交确认")
        assert result["status"] == "待确认"
        assert "死信编号" not in result
        assert "收回依据" not in result
        assert _deadletters_for(lease["id"]) == []

    def test_quota_decrement_is_durable_cross_module(self):
        # 重构后跨模块写入随主事务原子落库：配额扣减不再丢失。
        with store.edit("quota"):
            store.rows("quota").append(
                {
                    "id": 999,
                    "status": "已确认",
                    "pending": False,
                    "abnormal": False,
                    "配额名称": "Q-RECLAIM",
                    "周期类型": "天",
                    "最大调用": "10",
                    "剩余额度": "2",
                    "负责人": "",
                    "附注": "",
                }
            )
        entry, missing = SERVICES["lease"].create_entry(
            {
                "租约编号": "L-Q",
                "任务类型": "Q-RECLAIM",
                "分配时间": "2026-12-01 00:00",
                "过期时间": "2026-12-02 00:00",
                "负责人": "W-Q",
                "附注": "",
            }
        )
        assert missing == []
        quota = next(r for r in store.rows("quota") if r["配额名称"] == "Q-RECLAIM")
        assert quota["剩余额度"] == "1"
        assert entry["abnormal"] is False
