# 租约调度网关

接收执行请求，按任务类型分配带过期时间的租约并核对抗体回执与超时回收。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 接收端点 | `endpoint` | 接收端点 | 端点地址、协议类型、认证方式 |
| 租约分配 | `lease` | 租约 | 租约编号、任务类型、分配时间 |
| 回执核验 | `callback` | 回执 | 回执编号、关联租约、回执状态 |
| 超时回收 | `timeout` | 超时回收 | 租约编号、超时时长、回收时间 |
| 队列管理 | `queue` | 队列 | 队列名称、最大长度、当前积压 |
| 重试策略 | `retry` | 重试策略 | 策略名称、最大次数、退避间隔 |
| 流量控制 | `throttle` | 流量控制 | 控制名称、窗口时长、请求上限 |
| 执行器状态 | `worker` | 执行器 | 执行器编号、运行状态、当前任务 |
| 路由规则 | `routing` | 路由规则 | 规则名称、匹配条件、目标队列 |
| 审计日志 | `audit` | 审计日志 | 事件时间、事件类型、租约编号 |
| 黑名单 | `blacklist` | 黑名单 | 来源标识、封禁原因、封禁时间 |
| 配额配置 | `quota` | 配额 | 配额名称、周期类型、最大调用 |
| 定时任务 | `schedule` | 定时任务 | 任务名称、cron表达式、上次执行 |
| 依赖检查 | `dependency` | 依赖检查 | 检查名称、前置任务、超时阈值 |
| 优雅停服 | `drain` | 优雅停服 | 停服时间、排空窗口、未完成任务 |
| 告警规则 | `alert` | 告警规则 | 规则名称、监控指标、告警阈值 |
| 检查点 | `checkpoint` | 检查点 | 检查点名称、快照时间、恢复位置 |
| 死信队列 | `deadletter` | 死信 | 死信编号、原始队列、失败原因 |
| 命名空间 | `namespace` | 命名空间 | 空间名称、隔离级别、资源限制 |
| 熔断规则 | `circuit` | 熔断规则 | 规则名称、失败阈值、半开探测 |

## 值班交接：分批发布单（交接文件）

值班组缺少把复核过的线路配置交给另一班的入口。`routing` 之外新增了一套
**分批发布单 / 值班交接**办理能力（前端导航「交接发布」，后端
`app/services/handover.py` + `app/routers/handover.py`），把 A、B 的目标
写成**同一份交接文件**，并串起队列接收/停收核实、接收结果回写、租约入队核验、
幂等重导、补交接收编号与发布项重签。

核心不变量：

- 每个发布项与每条回执都保留 **业务范围**（A/B）和 **原目标队列**（Q6/Q7），
  办理时即使调用方改传其它队列，也强制沿原去向；
- 队列侧真正收件即生成带**派发编号**的实际接收回执（接收编号），回包丢失不影响
  队列侧依据；同一派发编号重复提交/重复导入只认逐项原受理结果，不会派到第二个队列；
- 队列运行态 `接收状态`（接收中/已暂停）与容量（`容量上限`/`已受理数`）是硬闸门：
  暂停接收或容量不可用的目标不受理新任务；
- 队列管理用发布单办理队列确认后，逐项接收结果回写发布清单；
- 登记租约（`POST /api/lease`）时自动沿 `派发编号` 读取该确认：有队列侧实际
  接收回执才标记 `已入队`，缺少实际接收的任务标记 `未入队`；
- 原工具补交实际接收编号只补链旧回执；为业务线**重签发布项**产生新版本
  （v2…），新任务走新版本，旧任务（如 A1）仍关联旧发布项与旧接收依据。

主要接口（均在 `/api` 下，专项路由先于通用 `/{module}` 注册）：

| 接口 | 作用 |
| --- | --- |
| `POST /api/handover/packages` | 打包交接文件并核对各业务范围原定去向 |
| `GET  /api/handover/orders` / `GET /api/handover/orders/{order_no}` | 发布单与发布清单（含逐项接收结果） |
| `GET  /api/handover/orders/{order_no}/file` | 下载同一份交接文件 JSON |
| `POST /api/handover/import` | 导入分批发布单；`duplicated=true` 表示重复导入，只认原受理结果；可带 `takeover:true` 与 `tasks` 同时请求接手 |
| `POST /api/handover/orders/{order_no}/takeover` | 接班核对：沿原派发编号对账并重放任务（幂等） |
| `POST /api/handover/orders/{order_no}/queue-confirm` | 队列管理用发布单办理队列确认，接收/停收结果回写清单 |
| `POST /api/handover/dispatch` | 值班工具带交接文件办理新任务（暂停/容量/幂等闸门） |
| `POST /api/queue/{queue_ref}/intake`、`POST /api/handover/intake` | 旧工具向队列提交任务，队列真正收件并落实际回执 |
| `POST /api/queue/{queue_ref}/pause` / `/resume` | 按队列名暂停/恢复接收（也可走通用 `POST /api/queue/{id}/actions`，动作 `暂停接收`/`恢复接收`） |
| `POST /api/handover/receipts/supplement` | 原工具补交实际接收编号 |
| `POST /api/handover/items/{item_ref}/resign` | 为重签发布项（新版本，原目标不变） |
| `GET  /api/handover/confirmations/{dispatch_no}` | 租约登记读取的入队确认 |
| `GET  /api/handover/queues`、`GET /api/handover/receipts` | 队列运行态与实际回执 |

验收场景脚本：`backend/tests/test_handover_scenario.py`（pytest，独立临时库）
与 `backend/scripts/verify_handover_http.py`（对运行中的服务跑完整 A/B 叙事，
可经 Vite 代理 `http://127.0.0.1:5173` 或直连 `http://127.0.0.1:8000`）。

```bash
cd backend
.venv/bin/python -m pytest tests/test_handover_scenario.py -q
# 起服务后：
.venv/bin/python scripts/verify_handover_http.py http://127.0.0.1:8000
```

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
