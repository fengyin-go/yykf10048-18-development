"""业务路由汇总：交接发布等专项路由在前，通用资源路由兜底按模块分派。"""
from __future__ import annotations

from app.routers import handover, resource

# 顺序敏感：handover 提供 /api/handover/... 与 /api/queue/<名>/... 专项接口，
# 必须先于 resource 的 /api/{module}/{entry_id} 动态路由注册。
ROUTERS = [handover, resource]
