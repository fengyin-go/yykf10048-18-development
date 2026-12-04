"""S11 值班交接：分批发布单（交接文件）端到端场景验收。

严格对应任务叙述的时间线：
1. A→Q6、B→Q7 打包进同一份交接文件，核对各自原定去向；
2. 旧批次 A1 先在 Q6 实际收件（回包丢失）——这是停收请求的起因；
3. 值班员暂停 Q6 后再办理新 A，Q6 拒收；B→Q7 独立启用；
4. 重新导入同一发布单并同时请求接手，沿原派发编号核对，A1 不会进第二个队列；
5. 原工具补交实际接收编号；为 A 重签发布项后可办理 A2，A1 仍关联旧接收依据；
6. 队列管理用发布单做队列确认，接收结果回写发布清单；
7. 登记租约读取确认：有实际接收的 A1 算入队，缺实际接收的任务不算入队；
8. 容量不可用目标不受理新任务；重复导入只认逐项原受理结果。

每个用例使用独立临时库，并把服务模块持有的 store 单例替换到临时库，
因此本文件可与仓库既有测试同进程运行而不污染 runtime 库。
"""
from __future__ import annotations

import pytest

from app.store import Store
import app.store as store_module
import app.services.base as base_module
import app.services.handover as handover_module
import app.services.queue as queue_module
from app.services.handover import HandoverService
from app.services.queue import QueueService
from app.services.lease import LeaseService


ORDER_NO = "PUB-AB-S11"
A_TARGET = "Q6"
B_TARGET = "Q7"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    fresh = Store(tmp_path / "handover_scenario.sqlite3")
    monkeypatch.setattr(store_module, "store", fresh)
    monkeypatch.setattr(base_module, "store", fresh)
    monkeypatch.setattr(handover_module, "store", fresh)
    monkeypatch.setattr(queue_module, "store", fresh)
    # 重新构造服务，确保它们通过模块全局 store 访问临时库。
    return {
        "store": fresh,
        "handover": HandoverService(),
        "queue": QueueService(),
        "lease": LeaseService(),
    }


def _package_ab(world):
    return world["handover"].package_order({
        "order_no": ORDER_NO,
        "title": "A/B 线路复核交接文件",
        "batch_no": "BATCH-AB-20261204",
        "from_shift": "白班",
        "to_shift": "夜班",
        "items": [
            {"scope": "A", "business_scope": "A", "target_queue": A_TARGET},
            {"scope": "B", "business_scope": "B", "target_queue": B_TARGET},
        ],
    })


class TestHandoverScenario:
    def test_full_shift_handover_narrative(self, world):
        h = world["handover"]
        q = world["queue"]
        lease = world["lease"]

        # ---- 步骤 1：打包同一份交接文件并核对 A、B 原定去向 ----
        pkg = _package_ab(world)
        assert pkg["ok"] is True
        assert pkg["duplicated"] is False
        order = pkg["order"]
        assert order["item_count"] == 2
        targets = {v["scope"]: v["original_target_queue"] for v in pkg["verification"]}
        assert targets == {"A": "Q6", "B": "Q7"}
        # 同一份文件里同时有 A、B 两个目标。
        file_doc = pkg["handover_file"]
        assert {it["业务范围"]: it["原目标队列"] for it in file_doc["items"]} == {
            "A": "Q6", "B": "Q7"}
        # 路由规则模块同步出现两条已确认规则。
        routing = world["store"].rows("routing")
        route_targets = {r["业务范围"]: r["目标队列"] for r in routing
                         if r.get("交接单号") == ORDER_NO}
        assert route_targets == {"A": "Q6", "B": "Q7"}

        # ---- 步骤 2（历史事实）：旧工具提交 A1，Q6 真正收件，回包丢失 ----
        a1 = h.queue_intake({
            "queue": A_TARGET, "scope": "A", "dispatch_no": "A1", "source": "旧工具",
        })
        assert a1["ok"] is True, a1
        assert a1["receipt"]["target_queue"] == "Q6"
        assert a1["receipt"]["scope"] == "A"
        a1_receipt_no = a1["receipt"]["receipt_no"]
        # 回执保留原目标队列与业务范围。
        assert a1["receipt"]["original_target_queue"] == "Q6"

        # ---- 步骤 3：值班员提交 Q6 暂停接收请求并生效 ----
        q6 = q.resolve_queue("Q6")
        assert q6 is not None
        entry, msg = q.run_action(q6["id"], "暂停接收", "A 旧批次答复迟到，先停收核实")
        assert entry["接收状态"] == "已暂停"
        assert "暂停" in msg
        q7 = q.resolve_queue("Q7")
        assert q7["接收状态"] == "接收中"

        # ---- 步骤 4：Q6 暂停后再次办理新 A，Q6 不得接收 ----
        new_a = h.dispatch_task({
            "order_no": ORDER_NO, "scope": "A", "dispatch_no": "A-NEW-1",
        })
        assert new_a["ok"] is False
        assert new_a["reason"] == "QUEUE_PAUSED"
        assert "Q6" in new_a["message"] and "A-NEW-1" in new_a["message"]
        # 被拒任务没有产生任何接收回执。
        assert h.list_receipts(dispatch_no="A-NEW-1")["total"] == 0

        # ---- B 可独立启用：B1 正常进入 Q7 ----
        b1 = h.dispatch_task({
            "order_no": ORDER_NO, "scope": "B", "dispatch_no": "B1",
        })
        assert b1["ok"] is True, b1
        assert b1["receipt"]["target_queue"] == "Q7"
        assert b1["receipt"]["scope"] == "B"

        # ---- 步骤 5：重新导入同一文件且同时请求接手（任务含 A1）----
        reimport = h.import_file({
            "order_no": ORDER_NO,
            "items": [
                {"scope": "A", "target_queue": "Q6"},
                {"scope": "B", "target_queue": "Q7"},
            ],
            "takeover": True,
            "tasks": [{"dispatch_no": "A1", "scope": "A"}],
        })
        assert reimport["ok"] is True
        assert reimport["duplicated"] is True          # 重复导入只认原单
        assert reimport["order"]["item_count"] == 2   # 不重建发布项
        a1_receipts = h.list_receipts(dispatch_no="A1")["items"]
        assert len(a1_receipts) == 1                   # A1 只有一条实际接收依据
        assert a1_receipts[0]["target_queue"] == "Q6"  # 没有被派到第二个队列
        redrive_a1 = reimport["redrive"][0]
        assert redrive_a1["already_received"] is True
        assert redrive_a1["receipt"]["receipt_no"] == a1_receipt_no

        # 再次纯重复导入：仍然逐项认原受理结果。
        again = h.import_file({
            "order_no": ORDER_NO,
            "items": [
                {"scope": "A", "target_queue": "Q6"},
                {"scope": "B", "target_queue": "Q7"},
            ],
        })
        assert again["duplicated"] is True
        assert h.get_order(ORDER_NO)["item_count"] == 2
        assert len(h.list_receipts(dispatch_no="A1")["items"]) == 1

        # 显式接手核对视图同样沿原派发编号给出结论。
        takeover = h.takeover(ORDER_NO, [{"dispatch_no": "A1", "scope": "A"}])
        assert takeover["ok"] is True
        assert takeover["redrive"][0]["already_received"] is True

        # ---- 步骤 6：队列管理用发布单办理队列确认，结果回写发布清单 ----
        confirmed = h.confirm_by_order(ORDER_NO)
        assert confirmed["ok"] is True
        by_scope = {r["scope"]: r for r in confirmed["results"]}
        a_wb = by_scope["A"]["writeback"]
        b_wb = by_scope["B"]["writeback"]
        assert a_wb["queue_confirmation"]["receive_state"] == "已暂停"
        assert b_wb["queue_confirmation"]["receive_state"] == "接收中"
        accepted_a = {a["dispatch_no"]: a for a in a_wb["accepted"]}
        assert "A1" in accepted_a
        assert accepted_a["A1"]["original_target_queue"] == "Q6"
        assert accepted_a["A1"]["receipt_no"] == a1_receipt_no
        # 队列记录本身被发布单确认。
        assert q.resolve_queue("Q6")["status"] == "已确认"
        assert q.resolve_queue("Q6").get("确认发布单") == ORDER_NO

        # ---- 步骤 7：原工具补交实际接收编号（只补链，不改旧依据）----
        supp = h.supplement_receipt({
            "dispatch_no": "A1", "receipt_no": "OLD-TOOL-RCPT-A1",
            "remark": "原工具从 Q6 收件日志补到编号",
        })
        assert supp["ok"] is True
        assert supp["receipt"]["receipt_no"] == a1_receipt_no  # 系统旧依据不变
        assert supp["receipt"]["tool_receipt_no"] == "OLD-TOOL-RCPT-A1"
        assert supp["receipt"]["supplemented"] is True

        # 补交一个队列侧不存在的编号不能凭空创造接收依据。
        bad_supp = h.supplement_receipt({
            "dispatch_no": "A-GHOST", "receipt_no": "FAKE-RCPT",
        })
        assert bad_supp["ok"] is False
        assert bad_supp["reason"] == "NO_ACTUAL_RECEIPT"

        # ---- 步骤 8：登记租约读取确认 ----
        lease_a1, missing = lease.create_entry({
            "租约编号": "LEASE-A1", "任务类型": "A1", "分配时间": "2026-12-04",
        })
        assert missing == []
        assert lease_a1["enqueued"] is True
        assert lease_a1["入队核验"] == "已入队"
        assert lease_a1["接收编号"] == a1_receipt_no
        assert lease_a1["目标队列"] == "Q6"
        assert lease_a1["派发编号"] == "A1"

        # 缺少实际接收的任务不算已经入队。
        lease_missing, _ = lease.create_entry({
            "租约编号": "LEASE-A-MISSING", "任务类型": "A-MISSING",
            "分配时间": "2026-12-04", "派发编号": "A-MISSING",
        })
        assert lease_missing["enqueued"] is False
        assert lease_missing["入队核验"] == "未入队"
        assert "缺少" in lease_missing["核验说明"]

        # 确认读模型与租约看到的一致。
        assert h.confirmation("A1")["enqueued"] is True
        assert h.confirmation("A-MISSING")["enqueued"] is False

        # ---- 步骤 9：容量不可用的目标不能受理新任务 ----
        q.ensure_queue("QCAP", capacity=1)
        cap1 = h.queue_intake({"queue": "QCAP", "dispatch_no": "C1"})
        cap2 = h.queue_intake({"queue": "QCAP", "dispatch_no": "C2"})
        assert cap1["ok"] is True
        assert cap2["ok"] is False
        assert cap2["reason"] == "CAPACITY_UNAVAILABLE"

        # ---- 步骤 10：恢复 Q6，为 A 重签发布项，处理新 A2 ----
        resumed, msg = q.apply_receive_by_ref("Q6", "接收中")
        assert resumed["接收状态"] == "接收中"

        resign = h.resign_item({"order_no": ORDER_NO, "scope": "A",
                                "reason": "补交实际接收编号后重签 A 发布项"})
        assert resign["ok"] is True
        old_item = resign["old_item"]
        new_item = resign["new_item"]
        assert old_item["status"] == "已重签"
        assert new_item["version"] == 2
        assert new_item["parent_item_no"] == old_item["item_no"]
        # 重签不改原目标队列与业务范围。
        assert new_item["original_target_queue"] == "Q6"
        assert new_item["scope"] == "A"
        assert new_item["sign_no"].startswith("SIGN-")

        a2 = h.dispatch_task({"order_no": ORDER_NO, "scope": "A", "dispatch_no": "A2"})
        assert a2["ok"] is True, a2
        assert a2["item_no"] == new_item["item_no"]      # A2 走新版本
        assert a2["receipt"]["target_queue"] == "Q6"
        assert a2["receipt"]["scope"] == "A"

        # A1 仍关联旧接收依据，未被重签/重导移动。
        a1_now = h.list_receipts(dispatch_no="A1")["items"]
        assert len(a1_now) == 1
        assert a1_now[0]["item_no"] == old_item["item_no"]
        assert a1_now[0]["receipt_no"] == a1_receipt_no
        # A2 关联新发布项。
        a2_now = h.list_receipts(dispatch_no="A2")["items"]
        assert len(a2_now) == 1
        assert a2_now[0]["item_no"] == new_item["item_no"]

        # 发布单现在有 3 个 A/B 项（A 旧版 + A 新版 + B），并回读最新关联。
        final_order = h.get_order(ORDER_NO)
        assert final_order["item_count"] == 3
        final_items = {it["item_no"]: it for it in final_order["items"]}
        assert "A1" in final_items[old_item["item_no"]]["accepted_dispatches"]
        assert "A2" in final_items[new_item["item_no"]]["accepted_dispatches"]
        # 旧项的接收结果里只有 A1，新版本项里只有 A2，版本依据不串。
        old_result_dns = {a["dispatch_no"] for a in
                          final_items[old_item["item_no"]]["receive_result"]["accepted"]}
        new_result_dns = {a["dispatch_no"] for a in
                         final_items[new_item["item_no"]]["receive_result"]["accepted"]}
        assert old_result_dns == {"A1"}
        assert new_result_dns == {"A2"}

    def test_import_accepts_shorthand_and_file_wrapping(self, world):
        h = world["handover"]
        # 顶层映射形态 {"A": "Q6", "B": "Q7"} 也能打包。
        pkg = h.package_order({"order_no": "PUB-SHORT", "routes": {"A": "Q6", "B": "Q7"}})
        assert pkg["ok"] is True
        assert {v["scope"]: v["original_target_queue"] for v in pkg["verification"]} == {
            "A": "Q6", "B": "Q7"}
        # 导入包裹形态 {"file": {...}}。
        imp = h.import_file({"file": {"order_no": "PUB-WRAP", "items": [
            {"scope": "A", "target_queue": "Q6"}]}})
        assert imp["ok"] is True and imp["duplicated"] is False
        assert h.get_order("PUB-WRAP")["item_count"] == 1

    def test_dispatch_forces_original_target_and_dedupes(self, world):
        h = world["handover"]
        h.package_order({"order_no": "PUB-FORCE", "items": [
            {"scope": "A", "target_queue": "Q6"}]})
        # 调用方谎称目标 Q7，回执仍必须落原目标 Q6。
        r1 = h.dispatch_task({"order_no": "PUB-FORCE", "scope": "A",
                              "dispatch_no": "D1", "target_queue": "Q7"})
        assert r1["ok"] is True
        assert r1["receipt"]["target_queue"] == "Q6"
        assert r1["receipt"]["original_target_queue"] == "Q6"
        # 同一派发编号再次办理：幂等返回旧依据，不产生第二条回执。
        r2 = h.dispatch_task({"order_no": "PUB-FORCE", "scope": "A",
                              "dispatch_no": "D1", "target_queue": "Q7"})
        assert r2["ok"] is True and r2["duplicated"] is True
        assert len(h.list_receipts(dispatch_no="D1")["items"]) == 1

    def test_dispatch_requires_dispatch_number(self, world):
        h = world["handover"]
        h.package_order({"order_no": "PUB-NODN", "items": [
            {"scope": "A", "target_queue": "Q6"}]})
        result = h.dispatch_task({"order_no": "PUB-NODN", "scope": "A"})
        assert result["ok"] is False
        assert result["reason"] == "MISSING_DISPATCH_NO"

    def test_overview_tolerates_handover_document(self, world):
        # 交接域在 modules 表中是文档对象，通用概览不应因它而 500。
        world["handover"].package_order({"order_no": "PUB-OV", "items": [
            {"scope": "A", "target_queue": "Q6"}]})
        overview = world["store"].overview()
        assert overview["cards"][0]["label"] == "业务模块"
        assert all(m["name"] != "handover" for m in overview["modules"])

    def test_persistence_across_store_instances(self, world, tmp_path):
        h = world["handover"]
        h.package_order({"order_no": "PUB-PERSIST", "items": [
            {"scope": "A", "target_queue": "Q6"}]})
        h.queue_intake({"queue": "Q6", "dispatch_no": "P1"})
        # 用同一库文件新开 Store，已提交的发布单与回执仍在。
        import json
        reopened = Store(world["store"].path)
        with reopened.connect() as db:
            raw = db.execute("SELECT records FROM modules WHERE name='handover'").fetchone()[0]
        doc = json.loads(raw)
        assert [o["order_no"] for o in doc["orders"]] == ["PUB-PERSIST"]
        assert [r["dispatch_no"] for r in doc["receipts"]] == ["P1"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
