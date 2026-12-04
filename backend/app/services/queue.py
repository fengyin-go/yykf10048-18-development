"""队列管理领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

除通用生命周期（草稿/待确认/已确认/已撤回）外，队列还持有值班交接需要的
运行态：``接收状态``（接收中/已暂停）与容量（``容量上限``/``最大长度``、``已受理数``）。
暂停接收与恢复接收是运行态动作，不改写队列记录的生命周期状态。
"""
from __future__ import annotations

import re
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


RECEIVING = "接收中"
PAUSED = "已暂停"

# 兼容中文动作别名：值班员提交的“暂停接收请求”与旧工具的“停收”都落到同一状态。
RECEIVE_ACTION_STATES: dict[str, str] = {
    "暂停接收": PAUSED,
    "暂停": PAUSED,
    "停收": PAUSED,
    "停止接收": PAUSED,
    "恢复接收": RECEIVING,
    "恢复": RECEIVING,
    "启用接收": RECEIVING,
    "开始接收": RECEIVING,
}

_PAUSED_TOKENS = {"已暂停", "暂停", "停收", "停止接收", "paused", "stopped"}


def parse_capacity(entry: dict[str, Any], default: int = 100) -> int:
    """从 容量上限 / 最大长度 中解析容量；样例占位文本或缺失时回退默认值。"""
    for key in ("容量上限", "容量", "最大长度", "max_length", "capacity"):
        raw = entry.get(key)
        if raw is None:
            continue
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return max(0, int(raw))
        match = re.search(r"\d+", str(raw))
        if match:
            return max(0, int(match.group()))
    return default


def accepted_count(entry: dict[str, Any]) -> int:
    raw = entry.get("已受理数", entry.get("accepted", 0))
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def is_paused(entry: dict[str, Any]) -> bool:
    state = str(entry.get("接收状态") or RECEIVING).strip()
    return state in _PAUSED_TOKENS or state == PAUSED


def capacity_available(entry: dict[str, Any]) -> bool:
    return accepted_count(entry) < parse_capacity(entry)


class QueueService(BaseModuleService):
    MODULE = "queue"
    ENTITY = "队列"
    OPERATION_TERM = "队列确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "队列名称", "最大长度", "当前积压", "消费速率",
        "接收状态", "容量上限", "已受理数", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["队列名称", "最大长度", "当前积压"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "队列确认": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "暂停接收": PAUSED,
        "恢复接收": RECEIVING,
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _run_action(self, entry_id: int, action: str, remark: str | None = None):
        if action in RECEIVE_ACTION_STATES:
            return self._apply_receive_state(
                entry_id, RECEIVE_ACTION_STATES[action], action, remark
            )
        return super()._run_action(entry_id, action, remark)

    def _apply_receive_state(
        self,
        entry_id: int,
        state: str,
        action: str,
        remark: str | None,
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        entry["接收状态"] = state
        if state == PAUSED:
            entry["暂停时间"] = entry.get("暂停时间") or _now()
            if remark:
                entry["暂停原因"] = remark
            message = f"队列「{entry.get('队列名称', entry_id)}」已暂停接收，新任务不予受理"
        else:
            entry["恢复时间"] = _now()
            if remark:
                entry["恢复备注"] = remark
            message = f"队列「{entry.get('队列名称', entry_id)}」已恢复接收"
        return entry, message

    def apply_receive_by_ref(
        self, ref: str | int, state: str, remark: str | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        """按队列 id 或队列名称设置接收状态，供交接路由的具名端点调用。"""
        entry = self.resolve_queue(ref)
        if entry is None:
            return None, f"队列「{ref}」不存在，请先在队列管理建档"
        with store.edit(self.MODULE):
            target = store.find(self.MODULE, entry["id"])
            action = "暂停接收" if state == PAUSED else "恢复接收"
            return self._apply_receive_state(target["id"], state, action, remark)

    def resolve_queue(self, ref: str | int | None) -> dict[str, Any] | None:
        """按 id（数字）或队列名称解析队列；同名时优先带运行态字段、id 最大的记录。"""
        if ref is None or str(ref).strip() == "":
            return None
        text = str(ref).strip()
        rows = store.rows(self.MODULE)
        if text.isdigit():
            found = store.find(self.MODULE, int(text))
            if found is not None:
                return found
        name_matches = [r for r in rows if str(r.get("队列名称", "")).strip() == text]
        if name_matches:
            def rank(row: dict[str, Any]) -> tuple[int, int]:
                return (1 if row.get("接收状态") else 0, int(row.get("id", 0)))
            return sorted(name_matches, key=rank, reverse=True)[0]
        # 允许用 Q6 这类编号匹配“Q6 队列”之类的名称。
        fuzzy = [
            r for r in rows
            if text.casefold() in str(r.get("队列名称", "")).casefold()
        ]
        if fuzzy:
            return sorted(fuzzy, key=lambda r: int(r.get("id", 0)), reverse=True)[0]
        return None

    def ensure_queue(
        self,
        name: str,
        *,
        capacity: int | None = None,
        remark: str = "交接发布单引用队列，自动建档",
    ) -> dict[str, Any]:
        """交接打包/导入时确保目标队列存在；已存在则原样返回（不覆盖运行态）。"""
        existing = self.resolve_queue(name)
        if existing is not None:
            return existing
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            qid = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            cap = capacity if capacity is not None else 100
            entry = {
                "id": qid,
                "status": "已确认",
                "pending": False,
                "abnormal": False,
                "队列名称": name,
                "最大长度": str(cap),
                "当前积压": "0",
                "消费速率": "",
                "接收状态": RECEIVING,
                "容量上限": cap,
                "已受理数": 0,
                "负责人": "值班交接",
                "附注": remark,
            }
            rows.append(entry)
            return entry


def _now() -> str:
    from datetime import datetime

    return datetime.now().isoformat(timespec="seconds")


queue_service = QueueService()
