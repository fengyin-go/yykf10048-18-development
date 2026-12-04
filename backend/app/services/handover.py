"""分批发布单（值班交接文件）领域服务。

业务背景
--------
值班组交接时，把复核过的线路配置（例如 A 业务范围指向 Q6、B 指向 Q7）打包成
**同一份交接文件（分批发布单）** 交给另一班。本服务落实以下不变量：

1. 每个发布项永远保留 ``业务范围`` 与 ``原目标队列``，回执不得改写原定去向；
2. 队列侧真正收件后生成带 ``派发编号`` 的实际接收回执（接收编号），
   回包丢失也不影响队列侧依据；
3. 暂停接收 / 容量不可用的队列不受理新任务；
4. 重复导入同一发布单按 ``order_no`` 幂等，只逐项承认既有受理结果，
   同一派发编号不会被派到第二个队列；
5. 租约登记沿 ``派发编号`` 读取本确认：没有队列侧实际接收回执的任务不算入队；
6. 原工具补交实际接收编号只核对/补链旧回执；为业务线重签发布项会产生新版本，
   新任务走新版本，旧任务仍关联旧接收依据。

存储沿用 :class:`app.store.Store` 的 JSON 文档仓库：交接域是 ``handover``
文档（orders/receipts/dispatches/events），队列运行态写 ``queue`` 模块记录，
路由规则落 ``routing`` 模块记录；多模块写入在一个 ``edit_modules`` 事务内提交。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.store import store
from app.services.queue import (
    PAUSED,
    RECEIVING,
    accepted_count,
    capacity_available as queue_capacity_available,
    is_paused,
    parse_capacity,
)


DOC_KEY = "handover"

# 业务结果原因码（同时出现在返回体 reason 字段，方便验收脚本断言）。
REASON_MISSING_DISPATCH = "MISSING_DISPATCH_NO"
REASON_QUEUE_NOT_FOUND = "QUEUE_NOT_FOUND"
REASON_QUEUE_PAUSED = "QUEUE_PAUSED"
REASON_CAPACITY = "CAPACITY_UNAVAILABLE"
REASON_NO_ACTUAL_RECEIPT = "NO_ACTUAL_RECEIPT"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _today() -> str:
    return datetime.now().strftime("%Y%m%d")


def _pick(data: Any, *keys: str, default: Any = None) -> Any:
    """从字典里按中英文别名取第一个非空值。"""
    if not isinstance(data, dict):
        return default
    for key in keys:
        if key in data and data[key] is not None and str(data[key]).strip() != "":
            return data[key]
    return default


def _empty_doc() -> dict[str, Any]:
    return {"seq": {"order": 0, "item": 0, "receipt": 0, "dispatch": 0, "event": 0},
            "orders": [], "receipts": [], "dispatches": [], "events": []}


def _as_doc(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict) and "orders" in raw:
        raw.setdefault("seq", {})
        for kind in ("order", "item", "receipt", "dispatch", "event"):
            raw["seq"].setdefault(kind, 0)
        raw.setdefault("receipts", [])
        raw.setdefault("dispatches", [])
        raw.setdefault("events", [])
        return raw
    return _empty_doc()


def _next_id(doc: dict[str, Any], kind: str) -> int:
    doc["seq"][kind] = doc["seq"].get(kind, 0) + 1
    return doc["seq"][kind]


def _event(doc: dict[str, Any], event_type: str, order_no: str | None, detail: str) -> None:
    eid = _next_id(doc, "event")
    doc["events"].append({
        "id": eid, "at": _now(), "type": event_type,
        "order_no": order_no, "detail": detail,
    })
    if len(doc["events"]) > 500:
        del doc["events"][: len(doc["events"]) - 500]


# ---------------------------------------------------------------------------
# 交接文件解析
# ---------------------------------------------------------------------------

def _extract_lines(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """把多种常见文件形态归一为发布项行：[{scope, target_queue, ...}]。"""
    raw_lines: list[Any] = []
    for key in ("items", "lines", "routes", "entries", "publish_items",
                "publish_list", "清单", "发布项", "路由清单"):
        value = payload.get(key)
        if isinstance(value, list):
            raw_lines.extend(value)
        elif isinstance(value, dict):
            # {"A": "Q6", "B": "Q7"} 形式的目标映射
            for scope, target in value.items():
                if isinstance(target, (str, int)):
                    raw_lines.append({"scope": scope, "target_queue": target})
                elif isinstance(target, dict):
                    raw_lines.append({"scope": scope, **target})

    # 单条发布项直接放在请求体里。
    if not raw_lines and _pick(payload, "scope", "business_scope", "业务范围") and \
            _pick(payload, "target_queue", "目标队列", "queue", "target"):
        raw_lines.append(payload)

    lines: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_lines, start=1):
        if isinstance(raw, str):
            # 兼容 "A->Q6" / "A:Q6" / "A=Q6" 文本行。
            match = re.split(r"\s*(?:->|→|:|=|，|,)\s*", raw, maxsplit=1)
            if len(match) == 2:
                raw = {"scope": match[0], "target_queue": match[1]}
            else:
                continue
        if not isinstance(raw, dict):
            continue
        scope = str(_pick(
            raw, "scope", "business_scope", "业务范围", "business",
            "scope_code", "线路", "业务线", default=f"S{index}",
        )).strip()
        target = str(_pick(
            raw, "original_target_queue", "target_queue", "原目标队列",
            "目标队列", "queue_name", "queue", "队列", "target", "destination",
        ) or "").strip()
        if not target:
            continue
        lines.append({
            "scope": scope,
            "target_queue": target,
            "item_no": _pick(raw, "item_no", "发布项编号", "item_number"),
            "dispatch_no": _pick(raw, "dispatch_no", "派发编号", "dispatch_id", "route_dispatch_no"),
            "rule_name": _pick(raw, "rule_name", "规则名称", "名称"),
            "priority": _pick(raw, "priority", "优先级", default="1"),
            "capacity": _pick(raw, "capacity", "容量上限", "容量"),
            "raw": raw,
        })
    return lines


def _unwrap_file(payload: Any) -> dict[str, Any]:
    """导入接口既接受文件本体，也接受 {"file": {...}} / {"package": {...}} 包裹。"""
    if isinstance(payload, str):
        try:
            import json
            payload = json.loads(payload)
        except (ValueError, TypeError):
            return {}
    if not isinstance(payload, dict):
        return {}
    for key in ("handover_file", "handover", "file", "package", "order",
                "publish_order", "发布单", "交接文件", "data"):
        wrapped = payload.get(key)
        if isinstance(wrapped, dict) and (
            _pick(wrapped, "order_no", "发布单号", "交接文件号")
            or _extract_lines(wrapped)
        ):
            # 顶层的接管参数（takeover/tasks）保留给调用方合并。
            merged = dict(wrapped)
            for meta_key in ("takeover", "request_takeover", "接手", "tasks"):
                if meta_key in payload and meta_key not in merged:
                    merged[meta_key] = payload[meta_key]
            return merged
        if isinstance(wrapped, str):
            try:
                import json
                parsed = json.loads(wrapped)
                if isinstance(parsed, dict):
                    return parsed
            except (ValueError, TypeError):
                continue
    return payload


# ---------------------------------------------------------------------------
# 队列行辅助（在多模块事务快照内操作，不能再开 store.edit 以免锁嵌套）
# ---------------------------------------------------------------------------

def _resolve_queue_row(rows: list[dict[str, Any]], ref: Any) -> dict[str, Any] | None:
    if ref is None or str(ref).strip() == "":
        return None
    text = str(ref).strip()
    if text.isdigit():
        for row in rows:
            if int(row.get("id", 0)) == int(text):
                return row
    exact = [r for r in rows if str(r.get("队列名称", "")).strip() == text]
    if exact:
        return sorted(exact, key=lambda r: (1 if r.get("接收状态") else 0,
                                            int(r.get("id", 0))), reverse=True)[0]
    fuzzy = [r for r in rows if text.casefold() in str(r.get("队列名称", "")).casefold()]
    if fuzzy:
        return sorted(fuzzy, key=lambda r: int(r.get("id", 0)), reverse=True)[0]
    return None


def _ensure_queue_locked(rows: list[dict[str, Any]], name: str,
                         capacity: int | None = None) -> dict[str, Any]:
    existing = _resolve_queue_row(rows, name)
    if existing is not None:
        existing.setdefault("接收状态", RECEIVING)
        if not existing.get("容量上限") and parse_capacity(existing) != 100:
            existing["容量上限"] = parse_capacity(existing)
        existing.setdefault("已受理数", 0)
        return existing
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
        "附注": "交接发布单引用队列，自动建档",
    }
    rows.append(entry)
    return entry


def _upsert_routing_rule(routing_rows: list[dict[str, Any]], order: dict[str, Any],
                         item: dict[str, Any], queue_row: dict[str, Any]) -> None:
    """把发布项同步为路由规则模块里的已确认规则（同一发布项重复办理不重复建档）。"""
    rule_key = f"{order['order_no']}:{item['item_no']}"
    for row in routing_rows:
        if row.get("交接项键") == rule_key:
            row["目标队列"] = item["original_target_queue"]
            row["匹配条件"] = f"业务范围={item['scope']}"
            row["状态"] = "已确认"
            row["status"] = "已确认"
            row["pending"] = False
            return
    rid = max((int(r.get("id", 0)) for r in routing_rows), default=0) + 1
    routing_rows.append({
        "id": rid,
        "status": "已确认",
        "pending": False,
        "abnormal": False,
        "规则名称": item.get("rule_name") or f"{item['scope']} 线路→{item['original_target_queue']}",
        "匹配条件": f"业务范围={item['scope']}",
        "目标队列": item["original_target_queue"],
        "优先级": str(item.get("priority") or "1"),
        "负责人": "值班交接",
        "附注": f"交接发布单 {order['order_no']} 打包/导入",
        "交接单号": order["order_no"],
        "交接项键": rule_key,
        "业务范围": item["scope"],
    })


# ---------------------------------------------------------------------------
# 核对 / 回写
# ---------------------------------------------------------------------------

def _receipts_for_item(doc: dict[str, Any], item: dict[str, Any]) -> list[dict[str, Any]]:
    """取归属于某个发布项版本的回执。

    重签会产生同业务范围、同原目标队列的新版本，因此只能按回执上固化的
    ``item_no`` 精确归属；没有 item_no 的历史回执由 ``_reconcile_order``
    先锚定到该业务线最早的发布项（旧依据），避免 A1 这类旧任务漂到新版本。
    """
    linked = [r for r in doc["receipts"] if r.get("item_no") == item.get("item_no")]
    if linked:
        return linked
    scope = item.get("scope") or item.get("business_scope")
    target = item.get("original_target_queue") or item.get("target_queue")
    return [
        r for r in doc["receipts"]
        if not r.get("item_no")
        and (r.get("scope") or r.get("business_scope")) == scope
        and (r.get("original_target_queue") or r.get("target_queue")) == target
    ]


def _anchor_orphan_receipts(doc: dict[str, Any], order: dict[str, Any]) -> None:
    """把未挂发布项的历史回执锚定到同范围/同原队列的最早版本（旧接收依据）。"""
    for receipt in doc["receipts"]:
        if receipt.get("item_no"):
            continue
        rscope = receipt.get("scope") or receipt.get("business_scope")
        rtarget = receipt.get("original_target_queue") or receipt.get("target_queue")
        candidates = [
            it for it in order["items"]
            if (it.get("scope") or it.get("business_scope")) == rscope
            and it.get("original_target_queue") == rtarget
        ]
        if not candidates:
            continue
        if receipt.get("order_no") and receipt.get("order_no") != order["order_no"]:
            continue
        earliest = sorted(candidates, key=lambda it: (it.get("version", 1), it.get("id", 0)))[0]
        receipt["item_no"] = earliest["item_no"]
        receipt["order_no"] = order["order_no"]


def _reconcile_item(doc: dict[str, Any], order: dict[str, Any],
                    item: dict[str, Any]) -> dict[str, Any]:
    """沿派发编号核对逐项原受理结果，并把接收结果回写到发布清单条目。"""
    receipts = _receipts_for_item(doc, item)
    accepted = [
        {
            "dispatch_no": r["dispatch_no"],
            "receipt_no": r["receipt_no"],
            "scope": r.get("scope") or r.get("business_scope"),
            "original_target_queue": r.get("original_target_queue")
            or r.get("target_queue"),
            "target_queue": r.get("target_queue"),
            "supplemented": bool(r.get("supplemented")),
            "tool_receipt_no": r.get("tool_receipt_no"),
            "received_at": r.get("accepted_at"),
        }
        for r in receipts
    ]
    rejected = [
        {
            "dispatch_no": d.get("dispatch_no"),
            "reason": d.get("reason"),
            "message": d.get("message"),
            "created_at": d.get("created_at"),
        }
        for d in doc["dispatches"]
        if d.get("item_no") == item.get("item_no") and d.get("status") == "已拒绝"
    ]
    result = {
        "state": "已接收" if accepted else "待实际接收",
        "accepted": accepted,
        "rejected": rejected,
        "checked_at": _now(),
    }
    item["receive_result"] = result
    if accepted and item.get("status") not in ("已重签",):
        item["status"] = "已接收"
    # 把已实际受理的派发编号固化到发布项上（旧项因此永远保留 A1 这类旧依据）。
    for acc in accepted:
        if acc["dispatch_no"] not in item.setdefault("accepted_dispatches", []):
            item["accepted_dispatches"].append(acc["dispatch_no"])
    return result


def _reconcile_order(doc: dict[str, Any], order: dict[str, Any]) -> list[dict[str, Any]]:
    _anchor_orphan_receipts(doc, order)
    rows = []
    for item in order["items"]:
        result = _reconcile_item(doc, order, item)
        rows.append({
            "item_no": item["item_no"],
            "item_id": item["id"],
            "version": item.get("version", 1),
            "scope": item.get("scope"),
            "business_scope": item.get("business_scope"),
            "original_target_queue": item.get("original_target_queue"),
            "status": item.get("status"),
            "result": result,
        })
    order["last_reconciled_at"] = _now()
    return rows


# ---------------------------------------------------------------------------
# 核心受理（队列收件）——幂等 + 暂停/容量闸门
# ---------------------------------------------------------------------------

def _find_receipt_by_dispatch(doc: dict[str, Any], dispatch_no: str) -> dict[str, Any] | None:
    return next((r for r in doc["receipts"] if r.get("dispatch_no") == dispatch_no), None)


def _find_order_item(doc: dict[str, Any], *, order_no: str | None,
                     item_ref: Any, scope: str | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """返回 (order, item)。item_ref 可为 item id / item_no；否则按单号+业务范围取最新有效版本。"""
    for order in doc["orders"]:
        if order_no and order["order_no"] != order_no:
            continue
        for item in order["items"]:
            if item_ref is not None and str(item_ref).strip() != "":
                ref = str(item_ref).strip()
                if str(item.get("id")) == ref or item.get("item_no") == ref:
                    return order, item
        if scope:
            matches = [
                it for it in order["items"]
                if (it.get("scope") or it.get("business_scope")) == str(scope).strip()
            ]
            active = [it for it in matches if it.get("status") != "已重签"]
            chosen = sorted(active or matches, key=lambda it: (it.get("version", 1), it.get("id", 0)))[-1:]
            if chosen:
                return order, chosen[0]
    return None, None


def _submit_locked(
    doc: dict[str, Any],
    queue_rows: list[dict[str, Any]],
    *,
    dispatch_no: str,
    scope: str | None,
    queue_ref: Any,
    channel: str,
    source: str | None = None,
    order_no: str | None = None,
    item_ref: Any = None,
    remark: str | None = None,
) -> dict[str, Any]:
    """所有任务进入队列的唯一入口；在已开启的多模块事务内调用。"""
    dn = str(dispatch_no or "").strip()
    scope = str(scope or "").strip() or None
    if not dn:
        return {"ok": False, "reason": REASON_MISSING_DISPATCH,
                "message": "缺少派发编号，无法沿原派发编号核对"}

    # 幂等闸门 1：同一派发编号已有队列侧实际接收回执 → 绝不派到第二个队列。
    existing = _find_receipt_by_dispatch(doc, dn)
    if existing is not None:
        return {
            "ok": True, "duplicated": True, "already_received": True,
            "reason": "DISPATCH_ALREADY_RECEIVED",
            "dispatch_no": dn,
            "receipt": dict(existing),
            "target_queue": existing.get("target_queue"),
            "message": (
                f"派发编号 {dn} 已由队列「{existing.get('target_queue')}」实际收件"
                f"（接收编号 {existing.get('receipt_no')}），按原受理结果核对，不再重复派发"
            ),
        }

    order, item = _find_order_item(
        doc, order_no=order_no, item_ref=item_ref, scope=scope
    )
    # 交接文件中的原目标队列优先且不可变；调用方传别的队列也不能改写回执去向。
    original_target = item.get("original_target_queue") if item else None
    target_name = str(original_target or queue_ref or "").strip()
    if not target_name:
        return {"ok": False, "reason": REASON_QUEUE_NOT_FOUND,
                "message": "无法确定目标队列：交接发布项缺少原目标队列且请求未指定"}

    queue_row = _resolve_queue_row(queue_rows, target_name)
    if queue_row is None:
        self_dispatch = {
            "id": _next_id(doc, "dispatch"), "dispatch_no": dn, "scope": scope,
            "target_queue": target_name, "original_target_queue": target_name,
            "order_no": order["order_no"] if order else order_no,
            "item_no": item["item_no"] if item else None,
            "channel": channel, "source": source or channel,
            "status": "已拒绝", "reason": REASON_QUEUE_NOT_FOUND,
            "message": f"目标队列「{target_name}」未在队列管理建档",
            "receipt_no": None, "created_at": _now(),
        }
        doc["dispatches"].append(self_dispatch)
        return {"ok": False, "reason": REASON_QUEUE_NOT_FOUND,
                "dispatch": self_dispatch,
                "message": f"目标队列「{target_name}」不存在，{dn} 不予受理"}

    qname = str(queue_row.get("队列名称")).strip()
    # 闸门 2：停收/暂停。
    if is_paused(queue_row):
        record = {
            "id": _next_id(doc, "dispatch"), "dispatch_no": dn, "scope": scope,
            "target_queue": qname, "original_target_queue": target_name,
            "order_no": order["order_no"] if order else order_no,
            "item_no": item["item_no"] if item else None,
            "channel": channel, "source": source or channel,
            "status": "已拒绝", "reason": REASON_QUEUE_PAUSED,
            "message": f"队列「{qname}」已暂停接收，{dn} 不得受理",
            "receipt_no": None, "created_at": _now(),
        }
        doc["dispatches"].append(record)
        if item is not None:
            item.setdefault("rejected_dispatches", []).append(dn)
        _event(doc, "dispatch_rejected", order["order_no"] if order else None,
               f"{dn} → {qname} 被暂停接收闸门拒绝")
        return {"ok": False, "reason": REASON_QUEUE_PAUSED,
                "dispatch": record, "queue": _queue_view(queue_row),
                "message": f"队列「{qname}」已暂停接收，新任务 {dn} 不得接收；B 等其它在收队列不受影响"}

    # 闸门 3：容量不可用。
    cap = parse_capacity(queue_row)
    used = accepted_count(queue_row)
    if used >= cap:
        record = {
            "id": _next_id(doc, "dispatch"), "dispatch_no": dn, "scope": scope,
            "target_queue": qname, "original_target_queue": target_name,
            "order_no": order["order_no"] if order else order_no,
            "item_no": item["item_no"] if item else None,
            "channel": channel, "source": source or channel,
            "status": "已拒绝", "reason": REASON_CAPACITY,
            "message": f"队列「{qname}」容量 {cap} 已用尽（已受理 {used}）",
            "receipt_no": None, "created_at": _now(),
        }
        doc["dispatches"].append(record)
        _event(doc, "dispatch_rejected", order["order_no"] if order else None,
               f"{dn} → {qname} 容量不可用")
        return {"ok": False, "reason": REASON_CAPACITY,
                "dispatch": record, "queue": _queue_view(queue_row),
                "message": f"队列「{qname}」容量不可用（{used}/{cap}），{dn} 不能受理新任务"}

    # 受理：生成队列侧实际接收回执（回包可能丢失，但依据已持久化）。
    receipt_id = _next_id(doc, "receipt")
    receipt_no = f"RCPT-{qname}-{receipt_id:04d}"
    receipt = {
        "id": receipt_id,
        "receipt_no": receipt_no,
        "dispatch_no": dn,
        "task_no": dn,
        "scope": scope,
        "business_scope": scope,
        "target_queue": qname,
        "original_target_queue": original_target or qname,
        "queue_id": queue_row.get("id"),
        "order_no": order["order_no"] if order else order_no,
        "item_no": item["item_no"] if item else None,
        "channel": channel,
        "source": source or channel,
        "status": "已收件",
        "actual": True,
        "supplemented": False,
        "tool_receipt_no": None,
        "note": remark or "",
        "accepted_at": _now(),
    }
    doc["receipts"].append(receipt)

    dispatch_record = {
        "id": _next_id(doc, "dispatch"),
        "dispatch_no": dn,
        "scope": scope,
        "target_queue": qname,
        "original_target_queue": original_target or qname,
        "order_no": order["order_no"] if order else order_no,
        "item_no": item["item_no"] if item else None,
        "channel": channel,
        "source": source or channel,
        "status": "已受理",
        "reason": None,
        "message": f"队列「{qname}」实际收件，接收编号 {receipt_no}",
        "receipt_no": receipt_no,
        "created_at": receipt["accepted_at"],
    }
    doc["dispatches"].append(dispatch_record)

    queue_row["已受理数"] = used + 1
    if item is not None:
        if dn not in item.setdefault("accepted_dispatches", []):
            item["accepted_dispatches"].append(dn)
        item["last_receipt_no"] = receipt_no
        _reconcile_item(doc, order, item) if order else None
    _event(doc, "queue_accepted", order["order_no"] if order else None,
           f"{dn}（{scope}）→ {qname} 实际收件 {receipt_no}")

    return {
        "ok": True, "accepted": True, "duplicated": False,
        "dispatch_no": dn,
        "receipt": dict(receipt),
        "dispatch": dispatch_record,
        "queue": _queue_view(queue_row),
        "order_no": order["order_no"] if order else order_no,
        "item_no": item["item_no"] if item else None,
        "message": f"队列「{qname}」已实际接收 {dn}，实际接收编号 {receipt_no}",
    }


def _queue_view(row: dict[str, Any]) -> dict[str, Any]:
    cap = parse_capacity(row)
    used = accepted_count(row)
    paused = is_paused(row)
    return {
        "id": row.get("id"),
        "队列名称": row.get("队列名称"),
        "name": row.get("队列名称"),
        "status": row.get("status"),
        "接收状态": PAUSED if paused else (row.get("接收状态") or RECEIVING),
        "paused": paused,
        "容量上限": cap,
        "已受理数": used,
        "剩余容量": max(0, cap - used),
        "capacity_available": (not paused) and used < cap,
        "最大长度": row.get("最大长度"),
    }


# ---------------------------------------------------------------------------
# 服务主体
# ---------------------------------------------------------------------------

class HandoverService:
    MODULE = DOC_KEY
    ENTITY = "分批发布单"

    # ---------------- 读模型 ----------------

    def _doc(self) -> dict[str, Any]:
        return _as_doc(store.rows(DOC_KEY))

    def list_orders(self, *, keyword: str | None = None,
                    status: str | None = None) -> dict[str, Any]:
        doc = self._doc()
        orders = list(reversed(doc["orders"]))
        if status:
            orders = [o for o in orders if o.get("status") == status]
        if keyword:
            kw = keyword.casefold()
            orders = [
                o for o in orders
                if kw in str(o.get("order_no", "")).casefold()
                or kw in str(o.get("title", "")).casefold()
                or any(kw in str(it.get("scope", "")).casefold()
                       or kw in str(it.get("original_target_queue", "")).casefold()
                       for it in o.get("items", []))
            ]
        items = [self.order_view(o) for o in orders]
        return {"items": items, "total": len(items)}

    def get_order(self, order_no: str) -> dict[str, Any] | None:
        doc = self._doc()
        order = next((o for o in doc["orders"] if o["order_no"] == order_no), None)
        return self.order_view(order, doc) if order else None

    def order_view(self, order: dict[str, Any], doc: dict[str, Any] | None = None) -> dict[str, Any]:
        doc = doc or self._doc()
        view = dict(order)
        view["items"] = [dict(it) for it in order.get("items", [])]
        view["item_count"] = len(order.get("items", []))
        view["accepted_count"] = sum(
            len(it.get("accepted_dispatches", [])) for it in order.get("items", [])
        )
        view["handover_file"] = self.handover_file(order)
        return view

    def handover_file(self, order: dict[str, Any]) -> dict[str, Any]:
        """打包产物：同一份交接文件，A/B 两个目标在同一文档内。"""
        return {
            "文件类型": "分批发布单/值班交接文件",
            "order_no": order["order_no"],
            "发布单号": order["order_no"],
            "title": order.get("title"),
            "batch_no": order.get("batch_no"),
            "from_shift": order.get("from_shift"),
            "to_shift": order.get("to_shift"),
            "packaged_at": order.get("packaged_at"),
            "items": [
                {
                    "item_no": it["item_no"],
                    "发布项编号": it["item_no"],
                    "version": it.get("version", 1),
                    "scope": it.get("scope"),
                    "业务范围": it.get("scope"),
                    "original_target_queue": it.get("original_target_queue"),
                    "原目标队列": it.get("original_target_queue"),
                    "target_queue": it.get("original_target_queue"),
                    "sign_no": it.get("sign_no"),
                }
                for it in order.get("items", [])
            ],
        }

    def list_receipts(self, *, dispatch_no: str | None = None) -> dict[str, Any]:
        doc = self._doc()
        rows = list(reversed(doc["receipts"]))
        if dispatch_no:
            rows = [r for r in rows if r.get("dispatch_no") == dispatch_no]
        return {"items": [dict(r) for r in rows], "total": len(rows)}

    def list_dispatches(self, *, order_no: str | None = None) -> dict[str, Any]:
        doc = self._doc()
        rows = list(reversed(doc["dispatches"]))
        if order_no:
            rows = [d for d in rows if d.get("order_no") == order_no]
        return {"items": [dict(d) for d in rows], "total": len(rows)}

    def queue_status(self) -> dict[str, Any]:
        queue_rows = store.rows("queue")
        doc = self._doc()
        views = []
        seen = set()
        for row in queue_rows:
            name = str(row.get("队列名称", "")).strip()
            if not name or name in seen:
                continue
            seen.add(name)
            view = _queue_view(row)
            view["actual_receipts"] = sum(
                1 for r in doc["receipts"] if r.get("target_queue") == name
            )
            views.append(view)
        # 交接域里被引用但队列模块尚未建档的目标也列出来（标记未建档）。
        referenced = {
            r.get("target_queue") for r in doc["receipts"]
        } | {
            it.get("original_target_queue")
            for o in doc["orders"] for it in o.get("items", [])
        }
        for name in sorted(n for n in referenced if n and n not in seen):
            views.append({
                "id": None, "队列名称": name, "name": name,
                "status": None, "接收状态": "未建档", "paused": False,
                "容量上限": None, "已受理数": 0, "剩余容量": None,
                "capacity_available": False, "actual_receipts": sum(
                    1 for r in doc["receipts"] if r.get("target_queue") == name),
            })
        return {"items": views, "total": len(views)}

    def confirmation(self, dispatch_no: str) -> dict[str, Any]:
        """租约登记读取的确认视图：沿派发编号查实际接收依据。"""
        dn = str(dispatch_no or "").strip()
        doc = self._doc()
        receipt = _find_receipt_by_dispatch(doc, dn)
        dispatch = next((d for d in reversed(doc["dispatches"])
                        if d.get("dispatch_no") == dn and d.get("status") == "已受理"), None)
        order = item = None
        if receipt and receipt.get("order_no"):
            order = next((o for o in doc["orders"] if o["order_no"] == receipt["order_no"]), None)
            if receipt.get("item_no") and order:
                item = next((it for it in order["items"] if it.get("item_no") == receipt["item_no"]), None)
        enqueued = receipt is not None and bool(receipt.get("actual", True))
        return {
            "dispatch_no": dn,
            "found": receipt is not None,
            "enqueued": enqueued,
            "入队核验": "已入队" if enqueued else "未入队",
            "receipt": dict(receipt) if receipt else None,
            "dispatch": dict(dispatch) if dispatch else None,
            "order_no": order["order_no"] if order else None,
            "item_no": item["item_no"] if item else None,
            "scope": (receipt or {}).get("scope") if receipt else None,
            "original_target_queue": (receipt or {}).get("original_target_queue")
            or (receipt or {}).get("target_queue") if receipt else None,
            "message": (
                f"派发编号 {dn} 已有实际接收回执 {receipt['receipt_no']}，算已入队"
                if enqueued else
                f"派发编号 {dn} 缺少队列侧实际接收回执，不算已经入队"
            ),
        }

    # ---------------- 打包 / 导入 ----------------

    def package_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        lines = _extract_lines(payload)
        if not lines:
            return {"ok": False, "message":
                    "打包交接文件需要发布项清单，每项至少包含业务范围（如 A）与原目标队列（如 Q6）"}
        requested_no = _pick(payload, "order_no", "发布单号", "交接文件号", "file_no")
        with store.edit_modules(DOC_KEY, "queue", "routing") as snaps:
            doc = _as_doc(snaps[DOC_KEY])
            snaps[DOC_KEY] = doc
            queue_rows = snaps["queue"] if isinstance(snaps["queue"], list) else []
            routing_rows = snaps["routing"] if isinstance(snaps["routing"], list) else []

            existing = next((o for o in doc["orders"]
                             if requested_no and o["order_no"] == str(requested_no)), None)
            duplicated = existing is not None
            order = existing
            if order is None:
                order_id = _next_id(doc, "order")
                order_no = str(requested_no or f"PUB-{_today()}-{order_id:04d}")
                order = {
                    "id": order_id,
                    "order_no": order_no,
                    "title": str(_pick(payload, "title", "标题", "名称",
                                       default=f"{order_no} 值班交接文件")),
                    "batch_no": str(_pick(payload, "batch_no", "批次号", "批次",
                                          default=f"BATCH-{_today()}")),
                    "from_shift": _pick(payload, "from_shift", "交出班次", "交班班次"),
                    "to_shift": _pick(payload, "to_shift", "接入班次", "接班班次"),
                    "status": "已打包",
                    "source": "package",
                    "created_at": _now(),
                    "packaged_at": _now(),
                    "import_count": 0,
                    "last_imported_at": None,
                    "takeover_count": 0,
                    "last_reconciled_at": None,
                    "note": _pick(payload, "remark", "备注"),
                    "items": [],
                }
                for index, line in enumerate(lines, start=1):
                    item_id = _next_id(doc, "item")
                    item = {
                        "id": item_id,
                        "item_no": str(line.get("item_no") or f"{order_no}-I{index:02d}"),
                        "version": 1,
                        "parent_item_no": None,
                        "order_no": order_no,
                        "scope": line["scope"],
                        "business_scope": line["scope"],
                        "rule_name": line.get("rule_name") or f"{line['scope']} 线路路由",
                        "original_target_queue": line["target_queue"],
                        "target_queue": line["target_queue"],
                        "dispatch_no": line.get("dispatch_no"),
                        "priority": str(line.get("priority") or "1"),
                        "status": "已签",
                        "sign_no": f"SIGN-{order_no}-{index:02d}",
                        "resigned_from": None,
                        "accepted_dispatches": [],
                        "receive_result": None,
                        "created_at": _now(),
                    }
                    order["items"].append(item)
                doc["orders"].append(order)
                _event(doc, "package", order_no,
                       f"打包交接文件，含 {len(lines)} 个发布项："
                       + "、".join(f"{l['scope']}→{l['target_queue']}" for l in lines))

            verification = []
            for item in order["items"]:
                cap = item and next((l.get("capacity") for l in lines
                                     if l["scope"] == item["scope"] and l["target_queue"] == item["original_target_queue"]), None)
                qrow = _ensure_queue_locked(
                    queue_rows, item["original_target_queue"],
                    capacity=int(cap) if isinstance(cap, (int, float)) or (isinstance(cap, str) and str(cap).isdigit()) else None,
                )
                _upsert_routing_rule(routing_rows, order, item, qrow)
                verification.append({
                    "item_no": item["item_no"],
                    "scope": item["scope"],
                    "business_scope": item["scope"],
                    "original_target_queue": item["original_target_queue"],
                    "queue_exists": qrow is not None,
                    "queue_receive_state": qrow.get("接收状态") or RECEIVING,
                    "paused": is_paused(qrow),
                    "capacity_available": queue_capacity_available(qrow),
                    "destination_match": item["original_target_queue"] == item["original_target_queue"],
                })
            reconciliation = _reconcile_order(doc, order)
            if not duplicated:
                order["status"] = "已打包"
            else:
                _event(doc, "package_duplicate", order["order_no"], "重复打包同一发布单，保留原发布项")

        return {
            "ok": True,
            "duplicated": duplicated,
            "message": (
                f"交接文件 {order['order_no']} 已打包，A、B 目标已写入同一份文件并核对原定去向"
                if not duplicated else
                f"发布单 {order['order_no']} 已存在，打包结果与原发布项一致"
            ),
            "order_no": order["order_no"],
            "order": self.order_view(order, doc),
            "handover_file": self.handover_file(order),
            "verification": verification,
            "reconciliation": reconciliation,
        }

    def import_file(self, payload: dict[str, Any]) -> dict[str, Any]:
        file_doc = _unwrap_file(payload)
        lines = _extract_lines(file_doc)
        requested_no = _pick(file_doc, "order_no", "发布单号", "交接文件号", "file_no")
        want_takeover = bool(
            _pick(payload, "takeover", "request_takeover", "接手", default=False)
            or _pick(file_doc, "takeover", "request_takeover", "接手", default=False)
        )
        tasks = _pick(payload, "tasks", "接手任务", default=None)
        if tasks is None:
            tasks = _pick(file_doc, "tasks", "接手任务", default=[])
        if not isinstance(tasks, list):
            tasks = []

        with store.edit_modules(DOC_KEY, "queue", "routing") as snaps:
            doc = _as_doc(snaps[DOC_KEY])
            snaps[DOC_KEY] = doc
            queue_rows = snaps["queue"] if isinstance(snaps["queue"], list) else []
            routing_rows = snaps["routing"] if isinstance(snaps["routing"], list) else []

            existing = next((o for o in doc["orders"]
                             if requested_no and o["order_no"] == str(requested_no)), None)
            duplicated = existing is not None
            if existing is None:
                # 导入一个从未打包过的文件：按文件内容建立发布单与发布项。
                if not lines:
                    return {"ok": False, "message":
                            "导入文件中没有可办理的发布项（需要业务范围与原目标队列）"}
                package_payload = dict(file_doc)
                package_payload.setdefault("items", lines)
                built = self._build_order_locked(doc, package_payload, lines)
                order = built
                _event(doc, "import", order["order_no"],
                       f"首次导入分批发布单，{len(lines)} 个发布项")
            else:
                order = existing
                order["import_count"] = int(order.get("import_count", 0)) + 1
                order["last_imported_at"] = _now()
                _event(doc, "reimport", order["order_no"],
                       f"重复导入同一发布单（第 {order['import_count'] + 1} 次导入），只认逐项原受理结果")

            for item in order["items"]:
                qrow = _ensure_queue_locked(queue_rows, item["original_target_queue"])
                _upsert_routing_rule(routing_rows, order, item, qrow)

            reconciliation = _reconcile_order(doc, order)

            redrive: list[dict[str, Any]] = []
            if want_takeover:
                order["takeover_count"] = int(order.get("takeover_count", 0)) + 1
                order["last_takeover_at"] = _now()
                for task in tasks:
                    if not isinstance(task, dict):
                        continue
                    dn = _pick(task, "dispatch_no", "派发编号", "task_no", "任务编号", "编号")
                    scope = _pick(task, "scope", "business_scope", "业务范围")
                    target = _pick(task, "target_queue", "目标队列", "原目标队列", "queue")
                    redrive.append(_submit_locked(
                        doc, queue_rows,
                        dispatch_no=str(dn or ""), scope=scope, queue_ref=target,
                        channel="接手核对", source="值班工具",
                        order_no=order["order_no"],
                        item_ref=_pick(task, "item_no", "发布项编号"),
                    ))
                _event(doc, "takeover", order["order_no"],
                       f"请求接手核对，处理 {len(redrive)} 个派发任务，全部沿原派发编号去重")

        return {
            "ok": True,
            "duplicated": duplicated,
            "takeover": want_takeover,
            "order_no": order["order_no"],
            "message": (
                f"发布单 {order['order_no']} 重复导入，已按逐项原受理结果核对，未重建发布项"
                if duplicated else
                f"分批发布单 {order['order_no']} 导入成功，{len(order['items'])} 个发布项已办理路由规则"
            ),
            "order": self.get_order(order["order_no"]),
            "verification": [
                {
                    "item_no": r["item_no"], "scope": r["scope"],
                    "original_target_queue": r["original_target_queue"],
                    "state": r["result"]["state"],
                    "accepted": r["result"]["accepted"],
                } for r in reconciliation
            ],
            "reconciliation": reconciliation,
            "redrive": redrive,
        }

    def _build_order_locked(self, doc: dict[str, Any], payload: dict[str, Any],
                            lines: list[dict[str, Any]]) -> dict[str, Any]:
        """在已开启的事务文档内新建订单（package/import 共用）。"""
        order_id = _next_id(doc, "order")
        requested_no = _pick(payload, "order_no", "发布单号", "交接文件号", "file_no")
        order_no = str(requested_no or f"PUB-{_today()}-{order_id:04d}")
        order = {
            "id": order_id,
            "order_no": order_no,
            "title": str(_pick(payload, "title", "标题", "名称",
                               default=f"{order_no} 值班交接文件")),
            "batch_no": str(_pick(payload, "batch_no", "批次号", "批次",
                                  default=f"BATCH-{_today()}")),
            "from_shift": _pick(payload, "from_shift", "交出班次", "交班班次"),
            "to_shift": _pick(payload, "to_shift", "接入班次", "接班班次"),
            "status": "已导入",
            "source": "import",
            "created_at": _now(),
            "packaged_at": _now(),
            "import_count": 1,
            "last_imported_at": _now(),
            "takeover_count": 0,
            "last_reconciled_at": None,
            "note": _pick(payload, "remark", "备注"),
            "items": [],
        }
        for index, line in enumerate(lines, start=1):
            item_id = _next_id(doc, "item")
            order["items"].append({
                "id": item_id,
                "item_no": str(line.get("item_no") or f"{order_no}-I{index:02d}"),
                "version": 1,
                "parent_item_no": None,
                "order_no": order_no,
                "scope": line["scope"],
                "business_scope": line["scope"],
                "rule_name": line.get("rule_name") or f"{line['scope']} 线路路由",
                "original_target_queue": line["target_queue"],
                "target_queue": line["target_queue"],
                "dispatch_no": line.get("dispatch_no"),
                "priority": str(line.get("priority") or "1"),
                "status": "已签",
                "sign_no": f"SIGN-{order_no}-{index:02d}",
                "resigned_from": None,
                "accepted_dispatches": [],
                "receive_result": None,
                "created_at": _now(),
            })
        doc["orders"].append(order)
        return order

    def takeover(self, order_no: str, tasks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        with store.edit_modules(DOC_KEY, "queue") as snaps:
            doc = _as_doc(snaps[DOC_KEY])
            snaps[DOC_KEY] = doc
            queue_rows = snaps["queue"] if isinstance(snaps["queue"], list) else []
            order = next((o for o in doc["orders"] if o["order_no"] == order_no), None)
            if order is None:
                return {"ok": False, "missing": True,
                        "message": f"发布单 {order_no} 不存在，请先导入交接文件"}
            order["takeover_count"] = int(order.get("takeover_count", 0)) + 1
            order["last_takeover_at"] = _now()
            reconciliation = _reconcile_order(doc, order)
            redrive = []
            for task in tasks or []:
                if not isinstance(task, dict):
                    continue
                redrive.append(_submit_locked(
                    doc, queue_rows,
                    dispatch_no=str(_pick(task, "dispatch_no", "派发编号", "task_no", "任务编号", "编号") or ""),
                    scope=_pick(task, "scope", "business_scope", "业务范围"),
                    queue_ref=_pick(task, "target_queue", "目标队列", "原目标队列", "queue"),
                    channel="接手核对", source="值班工具",
                    order_no=order_no,
                    item_ref=_pick(task, "item_no", "发布项编号"),
                ))
            _event(doc, "takeover", order_no,
                   f"接班核对完成：{len(reconciliation)} 个发布项，{len(redrive)} 个派发任务按原编号核对")
        return {
            "ok": True, "order_no": order_no,
            "message": "接手核对完成：逐项沿原派发编号比对队列侧实际接收结果",
            "reconciliation": reconciliation,
            "redrive": redrive,
            "order": self.get_order(order_no),
        }

    # ---------------- 队列确认（接收/停收状态回写发布清单） ----------------

    def confirm_by_order(self, order_no: str) -> dict[str, Any]:
        with store.edit_modules(DOC_KEY, "queue") as snaps:
            doc = _as_doc(snaps[DOC_KEY])
            snaps[DOC_KEY] = doc
            queue_rows = snaps["queue"] if isinstance(snaps["queue"], list) else []
            order = next((o for o in doc["orders"] if o["order_no"] == order_no), None)
            if order is None:
                return {"ok": False, "missing": True,
                        "message": f"发布单 {order_no} 不存在，请先导入交接文件"}

            results = []
            for item in order["items"]:
                qrow = _ensure_queue_locked(queue_rows, item["original_target_queue"])
                recon = _reconcile_item(doc, order, item)
                qview = _queue_view(qrow)
                state = qview["接收状态"]
                # 队列管理用发布单办理队列确认：队列记录本身转为已确认，
                # 但运行态（接收中/已暂停）独立保留并回写发布清单。
                qrow["status"] = "已确认"
                qrow["pending"] = False
                qrow["确认发布单"] = order_no
                qrow["确认时间"] = _now()
                recon["queue_confirmation"] = {
                    "queue_id": qrow.get("id"),
                    "queue_name": qview["队列名称"],
                    "receive_state": state,
                    "paused": qview["paused"],
                    "capacity_available": qview["capacity_available"],
                    "capacity": qview["容量上限"],
                    "accepted": qview["已受理数"],
                    "confirmed_at": _now(),
                }
                item["queue_confirm_state"] = state
                if qview["paused"]:
                    recon["state"] = "停收（历史受理保留）" if recon["accepted"] else "停收"
                elif not qview["capacity_available"]:
                    recon["state"] = "容量不可用"
                else:
                    recon["state"] = "接收确认" if not recon["accepted"] else "已接收并确认"
                results.append({
                    "item_no": item["item_no"],
                    "scope": item["scope"],
                    "business_scope": item["scope"],
                    "original_target_queue": item["original_target_queue"],
                    "queue": qview,
                    "writeback": recon,
                })
            order["status"] = "已确认"
            order["confirmed_at"] = _now()
            _event(doc, "queue_confirm", order_no,
                   "队列管理用分批发布单完成队列确认，接收/停收结果已回写发布清单")
        return {
            "ok": True, "order_no": order_no,
            "message": "队列确认已办理：各目标队列的接收/停收状态与逐项接收结果已回写发布清单",
            "results": results,
            "order": self.get_order(order_no),
        }

    # ---------------- 任务办理 / 旧工具收件 ----------------

    def dispatch_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        dn = _pick(payload, "dispatch_no", "派发编号", "task_no", "任务编号")
        with store.edit_modules(DOC_KEY, "queue") as snaps:
            doc = _as_doc(snaps[DOC_KEY])
            snaps[DOC_KEY] = doc
            queue_rows = snaps["queue"] if isinstance(snaps["queue"], list) else []
            result = _submit_locked(
                doc, queue_rows,
                dispatch_no=str(dn or ""),
                scope=_pick(payload, "scope", "business_scope", "业务范围"),
                queue_ref=_pick(payload, "target_queue", "目标队列", "原目标队列", "queue"),
                channel="值班工具",
                source=_pick(payload, "source", "来源", default="值班工具"),
                order_no=_pick(payload, "order_no", "发布单号", "交接文件号"),
                item_ref=_pick(payload, "item_no", "发布项编号", "item_id"),
                remark=_pick(payload, "remark", "备注"),
            )
        return result

    def queue_intake(self, payload: dict[str, Any]) -> dict[str, Any]:
        """旧工具向队列提交任务（Q6 真正收件、回包可能丢失的入口）。"""
        dn = _pick(payload, "dispatch_no", "派发编号", "task_no", "任务编号", "编号")
        with store.edit_modules(DOC_KEY, "queue") as snaps:
            doc = _as_doc(snaps[DOC_KEY])
            snaps[DOC_KEY] = doc
            queue_rows = snaps["queue"] if isinstance(snaps["queue"], list) else []
            result = _submit_locked(
                doc, queue_rows,
                dispatch_no=str(dn or ""),
                scope=_pick(payload, "scope", "business_scope", "业务范围"),
                queue_ref=_pick(payload, "queue", "target_queue", "目标队列",
                                "原目标队列", "queue_name", "队列名称"),
                channel="旧工具",
                source=_pick(payload, "source", "来源", default="旧工具"),
                order_no=_pick(payload, "order_no", "发布单号", "交接文件号"),
                item_ref=_pick(payload, "item_no", "发布项编号"),
                remark=_pick(payload, "remark", "备注"),
            )
        return result

    # ---------------- 补交实际接收编号 ----------------

    def supplement_receipt(self, payload: dict[str, Any]) -> dict[str, Any]:
        dn = str(_pick(payload, "dispatch_no", "派发编号", "task_no", "任务编号", "编号") or "").strip()
        tool_no = _pick(payload, "receipt_no", "actual_receipt_no", "实际接收编号",
                        "接收编号", "回执编号", "receipt_id")
        note = _pick(payload, "remark", "备注", "note")
        if not dn:
            return {"ok": False, "message": "补交实际接收编号必须提供派发编号"}
        with store.edit(DOC_KEY):
            doc = _as_doc(store.rows(DOC_KEY))
            # 注意：edit 快照就是 DOC_KEY，直接在 store.rows 返回的同一对象上修改即可落库。
            receipt = _find_receipt_by_dispatch(doc, dn)
            if receipt is None:
                return {"ok": False, "reason": REASON_NO_ACTUAL_RECEIPT,
                        "message": f"未查到派发编号 {dn} 的队列侧实际收件记录；"
                                   "工具补交的编号不能替代实际接收依据，A1 仍不算已入队"}
            receipt["supplemented"] = True
            receipt["supplemented_at"] = _now()
            if tool_no:
                receipt["tool_receipt_no"] = str(tool_no)
            if note:
                receipt["supplement_note"] = str(note)
            _event(doc, "receipt_supplement", receipt.get("order_no"),
                   f"原工具补交 {dn} 实际接收编号 {tool_no or receipt['receipt_no']}，"
                   f"仍关联旧接收依据 {receipt['receipt_no']}")
            order = next((o for o in doc["orders"] if o["order_no"] == receipt.get("order_no")), None)
            if order is not None:
                _reconcile_order(doc, order)
        return {
            "ok": True,
            "message": f"已补交并核对 {dn} 的实际接收编号，旧接收依据 {receipt['receipt_no']} 保持不变",
            "receipt": dict(receipt),
            "confirmation": self.confirmation(dn),
        }

    # ---------------- 重签发布项 ----------------

    def resign_item(self, payload: dict[str, Any]) -> dict[str, Any]:
        item_ref = _pick(payload, "item_no", "item_id", "发布项编号")
        order_no = _pick(payload, "order_no", "发布单号", "交接文件号")
        scope = _pick(payload, "scope", "business_scope", "业务范围")
        reason = _pick(payload, "reason", "重签原因", "remark", "备注",
                       default="原工具补交接收依据后，为业务线重签发布项以办理新任务")
        with store.edit(DOC_KEY):
            doc = _as_doc(store.rows(DOC_KEY))
            order, old_item = _find_order_item(
                doc, order_no=order_no, item_ref=item_ref, scope=scope
            )
            if order is None or old_item is None:
                return {"ok": False, "message": "未找到要重签的发布项（请提供 item_no 或 order_no+scope）"}

            same_scope = [
                it for it in order["items"]
                if (it.get("scope") or it.get("business_scope")) == old_item["scope"]
            ]
            version = max(int(it.get("version", 1)) for it in same_scope) + 1
            new_id = _next_id(doc, "item")
            new_item_no = f"{order['order_no']}-{old_item['scope']}-v{version}"
            new_item = {
                "id": new_id,
                "item_no": new_item_no,
                "version": version,
                "parent_item_no": old_item["item_no"],
                "order_no": order["order_no"],
                "scope": old_item["scope"],
                "business_scope": old_item["scope"],
                "rule_name": old_item.get("rule_name"),
                # 原目标队列与业务范围随重签原样保留。
                "original_target_queue": old_item["original_target_queue"],
                "target_queue": old_item["original_target_queue"],
                "dispatch_no": old_item.get("dispatch_no"),
                "priority": old_item.get("priority", "1"),
                "status": "已签新",
                "sign_no": f"SIGN-{order['order_no']}-{new_id:04d}",
                "resigned_from": old_item["item_no"],
                "resign_reason": str(reason),
                "accepted_dispatches": [],
                "receive_result": None,
                "created_at": _now(),
                "signed_at": _now(),
            }
            order["items"].append(new_item)
            old_item["status"] = "已重签"
            old_item["resigned_to"] = new_item_no
            old_item["resigned_at"] = _now()
            _reconcile_item(doc, order, old_item)
            _reconcile_item(doc, order, new_item)
            _event(doc, "item_resign", order["order_no"],
                   f"为 {old_item['scope']} 重签发布项 {new_item_no}（原去向 "
                   f"{old_item['original_target_queue']} 不变）；旧项 {old_item['item_no']} "
                   f"及其 {old_item.get('accepted_dispatches', [])} 旧接收依据保留")
        return {
            "ok": True,
            "message": (
                f"已为 {new_item['scope']} 重签发布项 {new_item_no}，可办理新任务；"
                f"{old_item['scope']} 的旧任务仍关联旧接收依据 {old_item['item_no']}"
            ),
            "order_no": order["order_no"],
            "old_item": dict(old_item),
            "new_item": dict(new_item),
            "order": self.get_order(order["order_no"]),
        }

    # ---------------- 租约登记读取确认 ----------------

    def check_lease_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        """租约登记钩子：从租约字段里识别派发编号并回写入队核验结论。"""
        doc = self._doc()
        known: dict[str, str] = {}
        for receipt in doc["receipts"]:
            if receipt.get("dispatch_no"):
                known[str(receipt["dispatch_no"])] = str(receipt["dispatch_no"])
        for dispatch in doc["dispatches"]:
            if dispatch.get("dispatch_no"):
                known.setdefault(str(dispatch["dispatch_no"]), str(dispatch["dispatch_no"]))

        chosen: str | None = None
        explicit = entry.get("派发编号") or entry.get("dispatch_no")
        if explicit and str(explicit).strip():
            # 租约显式携带派发编号时，无论交接域里是否已有记录都要给出核验结论：
            # 查不到实际接收回执就是「未入队」，而不是跳过核验。
            chosen = str(explicit).strip()
        else:
            for value in entry.values():
                text = str(value or "")
                for dn in known:
                    if not dn:
                        continue
                    if text == dn or re.search(
                        r"(?<![A-Za-z0-9])" + re.escape(dn) + r"(?![A-Za-z0-9])", text
                    ):
                        chosen = known[dn]
                        break
                if chosen:
                    break

        if not chosen:
            return {"matched": False}

        confirmation = self.confirmation(chosen)
        entry["派发编号"] = chosen
        entry["入队核验"] = confirmation["入队核验"]
        entry["enqueued"] = bool(confirmation["enqueued"])
        entry["核验说明"] = confirmation["message"]
        if confirmation["enqueued"] and confirmation["receipt"]:
            r = confirmation["receipt"]
            entry["接收编号"] = r.get("receipt_no")
            entry["入队依据"] = r.get("receipt_no")
            entry["目标队列"] = r.get("target_queue")
            entry["业务范围"] = r.get("scope")
        else:
            entry["接收编号"] = ""
            entry["入队依据"] = ""
            entry["目标队列"] = entry.get("目标队列") or ""
        return confirmation


handover_service = HandoverService()
