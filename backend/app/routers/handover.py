"""分批发布单 / 值班交接 / 队列接收核对 的 HTTP 接口。

路由在通用资源路由之前注册，避免 ``/api/handover/...`` 被 ``/{module}/{entry_id}``
抢先匹配。业务判断全部在 ``app.services.handover`` 与 ``app.services.queue``。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import JSONResponse

from app.services.handover import handover_service
from app.services.queue import PAUSED, RECEIVING, queue_service


router = APIRouter(prefix="/api", tags=["值班交接·分批发布单"])


def _not_found(order_no: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"分批发布单 {order_no} 不存在，请先导入交接文件")


# ---------------------------------------------------------------------------
# 交接文件 / 发布单查询
# ---------------------------------------------------------------------------

@router.get("/handover/overview")
def handover_overview() -> dict[str, Any]:
    orders = handover_service.list_orders()["items"]
    receipts = handover_service.list_receipts()["items"]
    queues = handover_service.queue_status()["items"]
    return {
        "ok": True,
        "order_count": len(orders),
        "item_count": sum(o.get("item_count", 0) for o in orders),
        "receipt_count": len(receipts),
        "paused_queues": [q["队列名称"] for q in queues if q.get("paused")],
        "queues": queues,
    }


@router.get("/handover/orders")
def list_orders(keyword: str | None = None, status: str | None = None) -> dict[str, Any]:
    return handover_service.list_orders(keyword=keyword, status=status)


@router.get("/handover/orders/{order_no}")
def get_order(order_no: str) -> dict[str, Any]:
    order = handover_service.get_order(order_no)
    if order is None:
        raise _not_found(order_no)
    return {"ok": True, "order": order}


@router.get("/handover/orders/{order_no}/file")
def download_handover_file(order_no: str) -> JSONResponse:
    """导出打包产物：同一份交接文件（A、B 目标在同一文档内）。"""
    order = handover_service.get_order(order_no)
    if order is None:
        raise _not_found(order_no)
    content = order["handover_file"]
    return JSONResponse(
        content=content,
        headers={
            "Content-Disposition": f'attachment; filename="handover-{order_no}.json"',
        },
    )


@router.get("/handover/receipts")
def list_receipts(dispatch_no: str | None = None) -> dict[str, Any]:
    return handover_service.list_receipts(dispatch_no=dispatch_no)


@router.get("/handover/dispatches")
def list_dispatches(order_no: str | None = None) -> dict[str, Any]:
    return handover_service.list_dispatches(order_no=order_no)


@router.get("/handover/queues")
def queue_status() -> dict[str, Any]:
    return handover_service.queue_status()


@router.get("/handover/confirmations/{dispatch_no}")
def get_confirmation(dispatch_no: str) -> dict[str, Any]:
    """租约登记读取的那份接收确认：沿原派发编号核对。"""
    return {"ok": True, "confirmation": handover_service.confirmation(dispatch_no)}


# ---------------------------------------------------------------------------
# 打包 / 导入 / 接手 / 队列确认
# ---------------------------------------------------------------------------

@router.post("/handover/packages")
def package_handover(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """把 A→Q6、B→Q7 等已复核线路打包成同一份交接文件并核对原定去向。"""
    return handover_service.package_order(payload)


@router.post("/handover/package")
def package_handover_alias(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return handover_service.package_order(payload)


@router.post("/handover/import")
def import_publish_order(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """导入分批发布单（交接文件）；重复导入同一单号只认逐项原受理结果。

    可同时带 ``takeover: true`` 与 ``tasks: [{dispatch_no, scope}]``，
    在同一调用里完成“重新导入 + 请求接手核对”。
    """
    return handover_service.import_file(payload)


@router.post("/handover/orders/{order_no}/takeover")
def takeover_order(order_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    tasks = payload.get("tasks") if isinstance(payload, dict) else None
    result = handover_service.takeover(order_no, tasks if isinstance(tasks, list) else None)
    if result.get("missing"):
        raise _not_found(order_no)
    return result


@router.post("/handover/orders/{order_no}/queue-confirm")
def confirm_order_queue(order_no: str) -> dict[str, Any]:
    """队列管理用分批发布单办理队列确认，接收/停收结果回写发布清单。"""
    result = handover_service.confirm_by_order(order_no)
    if result.get("missing"):
        raise _not_found(order_no)
    return result


@router.post("/handover/orders/{order_no}/confirm-queue")
def confirm_order_queue_alias(order_no: str) -> dict[str, Any]:
    result = handover_service.confirm_by_order(order_no)
    if result.get("missing"):
        raise _not_found(order_no)
    return result


# ---------------------------------------------------------------------------
# 任务办理 / 旧工具收件 / 补交编号 / 重签
# ---------------------------------------------------------------------------

@router.post("/handover/dispatch")
def dispatch_task(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """值班工具带着交接文件办理新任务：按发布项原目标队列投递，过暂停/容量/幂等闸门。"""
    return handover_service.dispatch_task(payload)


@router.post("/handover/intake")
def queue_intake(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """旧工具向队列提交任务的统一收件口（队列真正收件即落实际接收回执）。"""
    return handover_service.queue_intake(payload)


@router.post("/handover/receipts/supplement")
def supplement_receipt(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """原工具补交实际接收编号：只补链/核对旧回执，不新建接收依据。"""
    return handover_service.supplement_receipt(payload)


@router.post("/handover/items/{item_ref}/resign")
def resign_item(item_ref: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """为 A 这类业务线重签发布项：产生新版本，新任务走新版，旧任务仍关联旧依据。"""
    payload = dict(payload or {})
    payload.setdefault("item_no", item_ref)
    return handover_service.resign_item(payload)


# ---------------------------------------------------------------------------
# 队列管理的具名运行态操作（与 /api/queue/{id}/actions 等价的按名入口）
# ---------------------------------------------------------------------------

@router.post("/queue/{queue_ref}/pause")
def pause_queue(queue_ref: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, message = queue_service.apply_receive_by_ref(
        queue_ref, PAUSED, (payload or {}).get("remark") or (payload or {}).get("reason")
    )
    if entry is None:
        raise HTTPException(status_code=404, detail=message)
    return {"ok": True, "message": message, "entry": entry, "queue": queue_service.resolve_queue(queue_ref)}


@router.post("/queue/{queue_ref}/resume")
def resume_queue(queue_ref: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, message = queue_service.apply_receive_by_ref(
        queue_ref, RECEIVING, (payload or {}).get("remark") or (payload or {}).get("reason")
    )
    if entry is None:
        raise HTTPException(status_code=404, detail=message)
    return {"ok": True, "message": message, "entry": entry, "queue": queue_service.resolve_queue(queue_ref)}


@router.post("/queue/{queue_ref}/intake")
def queue_named_intake(queue_ref: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """旧工具向具名队列提交 A1 等任务：路径里的队列名即原目标队列。"""
    payload = dict(payload or {})
    payload.setdefault("queue", queue_ref)
    return handover_service.queue_intake(payload)


# ---------------------------------------------------------------------------
# 路由规则模块的便捷别名：把“导入分批发布单”挂到路由规则办理入口下
# ---------------------------------------------------------------------------

@router.post("/routing/import-publish")
def routing_import_publish(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return handover_service.import_file(payload)


@router.post("/routing/handover/package")
def routing_package_handover(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return handover_service.package_order(payload)


@router.post("/routing/dispatch")
def routing_dispatch(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return handover_service.dispatch_task(payload)


@router.post("/queue/confirm-publish")
def queue_confirm_publish(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    order_no = payload.get("order_no") or payload.get("发布单号") or payload.get("交接文件号")
    if not order_no:
        raise HTTPException(status_code=422, detail="缺少 order_no（分批发布单号）")
    return handover_service.confirm_by_order(str(order_no))
