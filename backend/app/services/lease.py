"""租约分配领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

登记租约时会沿 ``派发编号`` 读取分批发布单的队列确认：只有队列侧存在
实际接收回执的任务才算已入队；缺少实际接收依据的 A1 类任务会被标记为
「未入队」，下一次接手仍可沿原派发编号核对。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class LeaseService(BaseModuleService):
    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["租约编号", "任务类型", "派发编号", "分配时间", "过期时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"租约确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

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

        # 租约登记读取交接发布单的接收确认：沿原派发编号核对是否真正入队。
        from app.services.handover import handover_service
        handover_service.check_lease_entry(entry)

    def after_action(self, entry, action):
        from app.store import store
        if action == "回收确认" or entry.get("status") == "已撤回":
            dr = store.rows("deadletter")
            did = max((int(r.get("id", 0)) for r in dr), default=0) + 1
            dr.append({"id": did, "死信编号": f"DL-{entry['id']}",
                "原始队列": entry.get("任务类型", ""), "失败原因": "租约超时未确认",
                "重投次数": 0, "负责人": entry.get("负责人", ""), "附注": "",
                "status": "草稿", "pending": True, "abnormal": True})
