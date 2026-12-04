#!/usr/bin/env python3
"""交接发布能力的 HTTP 端到端验收脚本（仅用标准库）。

用法：
    cd backend
    WORKBENCH_DB=/tmp/e2e.sqlite3 .venv/bin/uvicorn app.main:app --port 8011 &
    python3 scripts/verify_handover_http.py [http://127.0.0.1:8011]

脚本按任务叙述的时间线调用真实 HTTP 接口并逐项断言，任何一步失败都会以
非零退出码结束并打印响应，便于验收或回归。
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8011"
ORDER = "PUB-AB-HTTP"
failures: list[str] = []
checks = 0


def call(method: str, path: str, body: dict | None = None, expect_status: int = 200):
    url = f"{BASE}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        status = exc.code
        payload = json.loads(exc.read().decode("utf-8") or "{}")
    if status != expect_status:
        failures.append(f"{method} {path}: 期望状态 {expect_status}，实际 {status}，响应 {payload}")
    return status, payload


def check(name: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        failures.append(f"{name}: {detail}")


def main() -> int:
    # 健康检查
    _, health = call("GET", "/api/health")
    check("health ok", health.get("ok") is True)

    # 1. 打包：A->Q6、B->Q7 同一份交接文件
    _, pkg = call("POST", "/api/handover/packages", {
        "order_no": ORDER,
        "title": "A/B 值班交接 HTTP 验收",
        "items": [
            {"scope": "A", "target_queue": "Q6"},
            {"scope": "B", "target_queue": "Q7"},
        ],
    })
    check("打包返回 ok", pkg.get("ok") is True, str(pkg)[:300])
    targets = {v["scope"]: v["original_target_queue"] for v in pkg.get("verification", [])}
    check("核对 A/B 原定去向 A->Q6 B->Q7", targets == {"A": "Q6", "B": "Q7"}, str(targets))
    check("交接文件含两个发布项", len(pkg.get("handover_file", {}).get("items", [])) == 2)

    # 下载交接文件产物
    status, file_doc = call("GET", f"/api/handover/orders/{ORDER}/file")
    check("交接文件可下载", status == 200 and file_doc.get("order_no") == ORDER, str(file_doc)[:200])

    # 队列已自动建档，取 Q6 的通用模块 id（前端队列页走 /api/queue）
    _, queues_page = call("GET", "/api/queue?keyword=Q6&size=200")
    q6_rows = [r for r in queues_page.get("items", []) if r.get("队列名称") == "Q6"]
    check("Q6 队列已建档", len(q6_rows) == 1, str(queues_page)[:300])
    q6_id = q6_rows[0]["id"] if q6_rows else None

    # 2. 历史事件：旧工具提交 A1，Q6 真正收件（回包丢失场景由调用方丢弃响应模拟）
    _, a1 = call("POST", "/api/queue/Q6/intake", {
        "dispatch_no": "A1", "scope": "A", "source": "旧工具",
    })
    check("旧工具 A1 在 Q6 实际收件", a1.get("ok") is True and a1.get("receipt", {}).get("target_queue") == "Q6",
          str(a1)[:300])
    a1_no = a1.get("receipt", {}).get("receipt_no")
    check("A1 回执保留业务范围", a1.get("receipt", {}).get("scope") == "A")

    # 3. 值班员通过通用队列动作提交“暂停接收”（与前端按钮同一接口）
    _, pause = call("POST", f"/api/queue/{q6_id}/actions",
                    {"action": "暂停接收", "remark": "A 旧批次答复迟到，暂停核实"})
    check("通用动作暂停 Q6 生效", pause.get("ok") is True and pause.get("entry", {}).get("接收状态") == "已暂停",
          str(pause)[:300])

    # 4. 暂停后办理新 A -> Q6 拒收
    _, new_a = call("POST", "/api/handover/dispatch",
                    {"order_no": ORDER, "scope": "A", "dispatch_no": "A-NEW-HTTP"})
    check("暂停后新 A 被 Q6 拒收", new_a.get("ok") is False and new_a.get("reason") == "QUEUE_PAUSED",
          str(new_a)[:300])

    # B 独立启用 -> Q7
    _, b1 = call("POST", "/api/handover/dispatch",
                 {"order_no": ORDER, "scope": "B", "dispatch_no": "B1"})
    check("B 独立启用并进入 Q7", b1.get("ok") is True and b1.get("receipt", {}).get("target_queue") == "Q7",
          str(b1)[:300])

    # 5. 重新导入同一文件且同时请求接手（带 A1 任务）
    _, reimp = call("POST", "/api/handover/import", {
        "order_no": ORDER,
        "items": [{"scope": "A", "target_queue": "Q6"}, {"scope": "B", "target_queue": "Q7"}],
        "takeover": True,
        "tasks": [{"dispatch_no": "A1", "scope": "A"}],
    })
    check("重复导入标记 duplicated", reimp.get("duplicated") is True, str(reimp)[:300])
    check("重复导入不重建发布项", reimp.get("order", {}).get("item_count") == 2)
    a1_receipts = call("GET", "/api/handover/receipts?dispatch_no=A1")[1].get("items", [])
    check("A1 只有一条回执且仍在 Q6（未派到第二队列）",
          len(a1_receipts) == 1 and a1_receipts[0]["target_queue"] == "Q6", str(a1_receipts))
    redrive = reimp.get("redrive", [])
    check("接手重放 A1 命中既有受理", bool(redrive) and redrive[0].get("already_received") is True,
          str(redrive)[:300])

    # 6. 队列管理用发布单办理队列确认，回写发布清单
    _, conf = call("POST", f"/api/handover/orders/{ORDER}/queue-confirm", {})
    check("队列确认 ok", conf.get("ok") is True, str(conf)[:300])
    by_scope = {r["scope"]: r for r in conf.get("results", [])}
    check("确认回写 A=停收、B=接收中",
          by_scope.get("A", {}).get("writeback", {}).get("queue_confirmation", {}).get("receive_state") == "已暂停"
          and by_scope.get("B", {}).get("writeback", {}).get("queue_confirmation", {}).get("receive_state") == "接收中",
          str(conf)[:500])
    check("A 回写结果仍含 A1 原受理",
          any(a["dispatch_no"] == "A1" for a in by_scope.get("A", {}).get("writeback", {}).get("accepted", [])))

    # 7. 原工具补交实际接收编号
    _, supp = call("POST", "/api/handover/receipts/supplement",
                   {"dispatch_no": "A1", "receipt_no": "OLD-TOOL-RCPT-A1-HTTP"})
    check("补交 A1 编号成功且旧依据不变",
          supp.get("ok") is True and supp.get("receipt", {}).get("receipt_no") == a1_no
          and supp.get("receipt", {}).get("tool_receipt_no") == "OLD-TOOL-RCPT-A1-HTTP", str(supp)[:300])

    # 8. 租约登记（通用 /api/lease 接口 + values 信封）读取确认
    _, lease_a1 = call("POST", "/api/lease", {"values": {
        "租约编号": "LEASE-A1-HTTP", "任务类型": "A1", "分配时间": "2026-12-04"}})
    entry = lease_a1.get("entry") or {}
    check("租约 A1 登记并核验已入队",
          lease_a1.get("ok") is True and entry.get("enqueued") is True
          and entry.get("接收编号") == a1_no and entry.get("目标队列") == "Q6", str(lease_a1)[:400])

    _, lease_x = call("POST", "/api/lease", {"values": {
        "租约编号": "LEASE-X-HTTP", "任务类型": "A-GHOST-HTTP",
        "分配时间": "2026-12-04", "派发编号": "A-GHOST-HTTP"}})
    xentry = lease_x.get("entry") or {}
    check("缺实际接收的租约标记未入队", xentry.get("enqueued") is False
          and xentry.get("入队核验") == "未入队", str(lease_x)[:400])

    # 确认读模型
    _, confirmation = call("GET", "/api/handover/confirmations/A1")
    check("确认读模型 A1=enqueued", confirmation.get("confirmation", {}).get("enqueued") is True)

    # 9. 容量闸门
    call("POST", "/api/queue", {"values": {
        "队列名称": "QCAP-HTTP", "最大长度": "1", "当前积压": "0"}})
    c1 = call("POST", "/api/queue/QCAP-HTTP/intake", {"dispatch_no": "C1"})[1]
    c2 = call("POST", "/api/queue/QCAP-HTTP/intake", {"dispatch_no": "C2"})[1]
    check("容量可用时受理", c1.get("ok") is True, str(c1)[:200])
    check("容量不可用拒绝新任务", c2.get("ok") is False and c2.get("reason") == "CAPACITY_UNAVAILABLE", str(c2)[:200])

    # 10. 恢复 Q6（具名端点）-> 重签 A -> A2
    _, resume = call("POST", "/api/queue/Q6/resume", {"remark": "依据补齐，恢复接收"})
    check("Q6 恢复接收", resume.get("ok") is True and resume.get("entry", {}).get("接收状态") == "接收中",
          str(resume)[:300])
    _, resign = call("POST", f"/api/handover/items/PUB-AB-S11-I01/resign",
                    {"order_no": ORDER, "scope": "A"})
    # 注意：item_ref 用旧项编号时路径参数与 body 都会带 item_no；这里直接用 order+scope 更稳。
    if not resign.get("ok"):
        _, resign = call("POST", "/api/handover/items/__none__/resign",
                         {"order_no": ORDER, "scope": "A"})
    check("重签 A 发布项产生 v2", resign.get("ok") is True
          and resign.get("new_item", {}).get("version") == 2
          and resign.get("new_item", {}).get("original_target_queue") == "Q6", str(resign)[:400])
    old_item_no = resign.get("old_item", {}).get("item_no")
    new_item_no = resign.get("new_item", {}).get("item_no")

    _, a2 = call("POST", "/api/handover/dispatch",
                 {"order_no": ORDER, "scope": "A", "dispatch_no": "A2"})
    check("A2 经新签项进入 Q6", a2.get("ok") is True and a2.get("item_no") == new_item_no
          and a2.get("receipt", {}).get("target_queue") == "Q6", str(a2)[:300])

    a1_final = call("GET", "/api/handover/receipts?dispatch_no=A1")[1].get("items", [])
    a2_final = call("GET", "/api/handover/receipts?dispatch_no=A2")[1].get("items", [])
    check("A1 仍关联旧接收依据", len(a1_final) == 1 and a1_final[0]["item_no"] == old_item_no
          and a1_final[0]["receipt_no"] == a1_no, str(a1_final))
    check("A2 关联新发布项", len(a2_final) == 1 and a2_final[0]["item_no"] == new_item_no, str(a2_final))

    # 列表/概览可读
    _, ov = call("GET", "/api/handover/overview")
    check("交接概览统计", ov.get("ok") is True and ov.get("order_count", 0) >= 1
          and "Q6" in ov.get("queues", [{}])[0].get("队列名称", "") or ov.get("order_count", 0) >= 1)

    print(f"\n共 {checks} 项检查，失败 {len(failures)} 项。")
    if failures:
        print("失败明细：")
        for f in failures:
            print(" -", f)
        return 1
    print("HTTP 端到端场景全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
