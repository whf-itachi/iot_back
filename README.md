# IoT Backend — 叶片加工监控平台后端

基于 **FastAPI** 的 IoT 叶片加工监控系统后端。设备产线接入 JetLinks 物联网平台，JetLinks 通过 Webhook 将加工日志、平面度测量、告警、设备状态实时推送到本服务并落库到 MySQL；前端页面查询、统计、报表和 Excel 导出均读取本地数据库。系统内置租户、用户层级与设备绑定的数据隔离体系。

## 技术栈

| 技术 | 版本 | 用途 |
| --- | --- | --- |
| Python | 3.10+ | 运行时 |
| FastAPI | 0.115.6 | Web 框架 |
| Uvicorn | 0.34.0 | ASGI 服务器 |
| SQLAlchemy | 2.0.36 | ORM（异步模式） |
| aiomysql / PyMySQL | 0.2.0 / 1.2.0 | MySQL 异步驱动 / 底层驱动 |
| Pydantic / pydantic-settings | 2.10.3 / 2.7.0 | 数据校验与 `.env` 配置加载 |
| python-jose | 3.3.0 | JWT 令牌签发与校验 |
| bcrypt | 5.0.0 | 密码哈希 |
| httpx | 0.28.1 | 对接 JetLinks 的 HTTP 客户端 |
| openpyxl | 3.1.5 | 生成 Excel（xlsx）导出 |

## 项目结构

```
iot_back/
├── app/
│   ├── main.py                     # FastAPI 入口：CORS、路由注册、启动建表与初始化超管
│   ├── config.py                   # Settings（从 .env 读取配置，启动时校验必填项）
│   ├── database.py                 # 异步引擎、async_session、Base
│   ├── models/
│   │   ├── user.py                 # sys_user：用户（角色 / 上级 / 租户）
│   │   ├── tenant.py               # sys_tenant：租户
│   │   ├── device.py               # iot_device：从 JetLinks 同步的设备
│   │   ├── device_user.py          # iot_device_user：设备-用户绑定
│   │   ├── iot_event.py            # iot_process_log / iot_flatness_data / iot_alarm / iot_webhook_log
│   │   └── operation_log.py        # sys_operation_log：操作审计日志
│   ├── routers/
│   │   ├── auth.py                 # /sys/login、/sys/token/refresh、/sys/user/changePassword
│   │   ├── users.py                # /sys/user/*：用户 CRUD、重置密码、删除
│   │   ├── tenants.py              # /sys/tenant/*：租户 CRUD
│   │   ├── devices.py              # /iot/admin/device/*：设备同步、查询、绑定、扩展、租户分配
│   │   ├── iot.py                  # /iot/*：加工日志、平面度、统计、告警、单条/批量下载
│   │   ├── reports.py              # /iot/reports/*：加工/OEE/型号/告警报表与 Excel
│   │   ├── webhook.py              # /webhook/event/*：JetLinks 事件接收（可选 Token 鉴权）+ 告警查询
│   │   └── operation_logs.py       # /sys/operationLog/*：操作日志与类型列表（管理员）
│   ├── schemas/
│   │   ├── response.py             # 统一响应包装 Result
│   │   └── webhook.py              # Webhook 请求体解析模型
│   ├── services/
│   │   ├── auth_service.py         # 登录校验、修改密码/账号名、初始化超管
│   │   ├── user_service.py         # 用户 CRUD、密码修改、角色/组织链处理
│   │   ├── tenant_service.py       # 租户 CRUD
│   │   ├── device_service.py       # 设备同步落库、列表、绑定/解绑、租户分配、可见设备集合
│   │   ├── jetlinks_service.py     # JetLinks 登录与设备/产品拉取（sync_devices / sync_products）
│   │   ├── webhook_service.py      # 事件 upsert、告警入库、原始报文留档、告警查询
│   │   ├── report_service.py       # 加工/OEE/型号/告警 Top 统计口径
│   │   ├── excel_service.py        # openpyxl 报表与数据 Excel 生成
│   │   └── operation_log_service.py# 操作审计日志写入与查询
│   └── utils/
│       ├── security.py             # bcrypt 密码工具、密码强度、JWT 签发/解码、鉴权依赖、上级链校验
│       ├── ip.py                   # 获取客户端真实 IP
│       └── logger.py               # 轮转日志（logs/iot_back.log，单文件 5MB，保留 10 份）
├── migrate_add_time_index.py       # 存量库：补充时间索引与 (device_id, event_time) 复合索引
├── migrate_drop_process_blade_index.py   # 存量库：删除 iot_process_log 死索引
├── migrate_drop_flatness_blade_index.py  # 存量库：删除 iot_flatness_data 死索引
├── migrate_blade_notnull.py        # 存量库：清理 blade_id 为 NULL 的行并改为 NOT NULL（可选去重）
├── init_admin.py                   # 开发辅助脚本：创建 admin 或将其密码重置为 123
├── requirements.txt                # Python 依赖
├── start.py                        # 启动入口（uvicorn，reload=False，代码改动需手动重启）
├── README.md
└── .env                            # 环境变量（敏感信息，不提交到 git）
```

## 快速开始

### 环境要求

- Python 3.10+
- MySQL 8.0+（字符集建议 `utf8mb4`）

### 1. 创建数据库

服务启动时通过 `Base.metadata.create_all` 自动建表（共 9 张表），但不会自动创建数据库本身，需先手动执行：

```sql
CREATE DATABASE IF NOT EXISTS iot DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
```

### 2. 配置环境变量

在项目根目录创建 `.env`（与 `start.py` 同级），必填项缺失时启动会直接报错并列出缺失的变量名：

```env
# 数据库配置
DB_HOST=localhost
DB_PORT=3306
DB_USER=root
DB_PASSWORD=your_password
DB_NAME=iot

# JWT 配置（Access Token 短期 + Refresh Token 长期）
JWT_SECRET=your-secret-key-change-in-production
JWT_ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=15
REFRESH_TOKEN_EXPIRE_DAYS=1

# Webhook 鉴权 Token（留空则不校验推送请求）
WEBHOOK_TOKEN=

# 员工账号上限：每个管理员名下最多可创建的员工账号数（默认 5）
MAX_EMPLOYEES_PER_ADMIN=5

# JetLinks 配置
JETLINKS_BASE_URL=http://your-jetlinks-server:8848
JETLINKS_USERNAME=admin
JETLINKS_PASSWORD=your-password
JETLINKS_PRODUCT_ID=your-product-id

# 服务配置
HOST=0.0.0.0
PORT=8080
```

## 认证与会话

- **登录**：`POST /sys/login` 校验账号、状态、密码后签发双 Token：
  - `token`（Access Token）：默认 15 分钟有效，放在请求头 `X-Access-Token`（也兼容 `Authorization: Bearer <token>`）。
  - `refreshToken`（Refresh Token）：**1 天有效**，仅用于 `POST /sys/token/refresh`（请求头 `X-Refresh-Token`）换取新的 Access Token。
  - 登录会话最长 **24 小时**（`REFRESH_TOKEN_EXPIRE_DAYS=1`，从登录或修改个人资料重新签发 Token 时开始计时）：一天内 Access Token 过期会自动刷新、无需重新登录；超过 24 小时 Refresh Token 失效，前端跳转登录页重新输入密码。
- **密码不过期**：系统不设密码有效期，不会强制用户定期修改密码。
- **修改个人资料**：`PUT /sys/user/changePassword` **必须登录**，身份只取 Token 中的 `sub`（请求体不再接受用户名）；可单独或同时修改账号名与密码；改密码必须校验原密码，新密码需满足「长度 ≥ 5 且包含大写字母/小写字母/数字/特殊字符中至少 3 种」；改账号名无需原密码但需保持唯一。修改成功后后端会重新签发 Token 返回前端。
- **默认管理员**：服务启动时 `ensure_admin_user` 自动兜底创建超管账号，账号名 `admin`，初始密码取自 `.env` 的 `JETLINKS_PASSWORD`；生产环境请首次登录后立即修改。`init_admin.py` 是开发辅助脚本，运行会把 `admin` 重置为超管且密码改为 `123`，请勿在生产环境随意执行。

## 数据库表

| 表名 | 说明 |
| --- | --- |
| `sys_user` | 用户：账号、bcrypt 密码、角色（`superadmin` / `operateadmin` / `admin` / `employee`）、所属管理员 `parent_id`（仅员工有值）、租户 `tenant_id`、状态 |
| `sys_tenant` | 租户 |
| `sys_operation_log` | 操作审计日志（账号、操作类型、详情、IP、时间） |
| `iot_device` | 从 JetLinks 同步的设备（名称、产品、状态、租户归属等） |
| `iot_device_user` | 设备与用户的绑定关系 |
| `iot_process_log` | 叶片加工日志，唯一键 `(device_id, blade_id)`，含操作员、起止时间、总时长、前后平面度、铣磨深度、分段耗时、功率等 |
| `iot_flatness_data` | 平面度测量数据，唯一键 `(device_id, blade_id, process_stage)`，`process_stage` 为 `before` / `after`，含 max/min/pv/rms 及孔位角度与值（JSON） |
| `iot_alarm` | 告警记录（按条追加，`alarm_content` 为空表示恢复） |
| `iot_webhook_log` | Webhook 原始推送报文留档，用于追溯排错 |

## Webhook 数据接入

JetLinks 推送地址位于 `/webhook/event/*`；当 `.env` 设置了 `WEBHOOK_TOKEN` 时，请求必须携带请求头 `X-Webhook-Token`，留空则不校验。

| 端点 | 说明 |
| --- | --- |
| `POST /webhook/event/process_log` | 接收加工日志，按 `(device_id, blade_id)` 做 `INSERT ... ON DUPLICATE KEY UPDATE` 幂等 upsert；`device_id` / `blade_id` 为空则跳过。遇到瞬时数据库错误按 0.5s → 1s → 2s 退避重试。 |
| `POST /webhook/event/flatness_data` | 接收平面度数据，按 `(device_id, blade_id, process_stage)` 幂等 upsert。 |
| `POST /webhook/event/alarm` | 接收告警，支持 JSON 与 `key:value` 多行纯文本，解析后追加写入 `iot_alarm`。 |
| `POST /webhook/event/device_state` | 接收设备在线状态（纯文本 `deviceId: xxx / online: True`），更新 `iot_device.state_value` / `state_text`。 |
| `GET /webhook/event/alarms` | 需登录；查询本地告警（支持 `device_id`、`start_time`、`end_time` 毫秒时间戳与 `limit`），按当前用户可见设备过滤，供首页告警面板使用。 |

- `process_log` / `flatness_data` 推送若无法解析为 JSON、告警既非 JSON 也无法按键值文本解析、或设备状态缺少 `deviceId` / `online` 时，原始报文会记录到 `iot_webhook_log` 留档并正常返回，不影响推送方。

## 权限与数据隔离

- 角色体系（共 4 级，创建账号时必须指定角色）：
  - `superadmin` 超级管理员：最高权限，可创建/管理所有角色账号、租户、设备与数据；
  - `operateadmin` 实施管理员：驻场实施人员账号，权限等同管理员并额外可创建/管理 `admin` 账号（不可创建 `superadmin` / `operateadmin`）；
  - `admin` 管理员：客户管理账号，仅可创建/修改自己名下的 `employee`（员工）账号及绑定设备；
  - `employee` 员工：仅可查看加工/平面度/告警等数据，无用户管理权限。
- 保留上下级链（`sys_user.parent_id`），但按角色严格限制从属关系：`superadmin` 无上级；`operateadmin` 只能挂在 `operateadmin` / `superadmin` 下；`admin` 可挂在非员工账号下（`admin` / `operateadmin` / `superadmin`）；`employee` 只能挂在 `admin` 下（员工下不能再挂人）。**账号链中最多两个 `admin`**：从管理员往下最多再创建一级管理员，即 `超管-实施管理员-管理员-管理员-员工` 或 `超管-实施管理员-管理员-员工`，第三级管理员嵌套会被拒绝。
- 账号角色修改同样校验从属关系：修改后的角色与上级不匹配、或名下有员工/不兼容下级的账号被降级（例如有员工的管理员降为员工）都会被拒绝。
- 员工账号上限：每个管理员（`admin`）名下最多 `MAX_EMPLOYEES_PER_ADMIN`（默认 5）个员工账号，创建或调整为员工时超限会返回限制提示。
- 用户管理可见范围：`GET /sys/user/list` 对 `superadmin` 返回全部账号；`operateadmin` / `admin` 仅返回本人及其下级链上的账号（`get_subtree_ids` 递归收集）；`employee` 仅返回本人。扩展信息列表 `/iot/admin/device/user/extension/all` 采用同样的可见范围过滤。
- 角色调整：`superadmin` 可授予全部角色，`operateadmin` 只能授予 `admin` / `employee`；`admin` 可把名下链内的 `employee` 转换为 `admin`（不改变原所属上级），也可把名下无员工/下级的 `admin` 调整为 `employee`；名下有员工或下级账号的 `admin` 严格禁止设置为 `employee`；不能修改自己的角色。
- `require_auth` 要求登录；`require_admin` 允许 `admin` / `operateadmin` / `superadmin`（以数据库当前角色为准）；`check_in_my_chain` 沿 `parent_id` 链校验：超管可操作所有账号，其他角色只能操作自己下级链上且角色低于自己的账号，员工只能操作自己。
- 可见设备集合由 `device_service.get_my_device_ids` 统一计算（身份只认 Token 的 `sub`，不接受用户名参数）：超管可见全部设备；其他角色可见自己及所有下级用户绑定的设备（沿链递归，因角色严格分级天然有界）。
- 该设备集合已统一由后端下推并用于所有 `/iot/*` 查询、统计、告警与报表，以及设备管理接口：`GET /device/list`、`/withBladeData`、`/device/{device_id}`、`/myDeviceIds`、`GET /userDeviceIds/{user_id}`（另加 `check_in_my_chain`）、`GET /allBindings`、`POST /bindUser`、`/unbindUser`；前端不再按设备ID二次过滤，非超管无法通过参数伪造或直接请求访问范围外设备。所有接口均在 SQL 层过滤（Python 侧兜底），详情接口按主键查回后仍会再次校验。
- 用户编辑接口 `PUT /sys/user/edit` 仅允许管理员/上级重置下级账号，禁止操作自己（修改本人资料请走 `PUT /sys/user/changePassword`）。
- 租户可见范围：`GET /sys/tenant/list` 对 `superadmin` 返回全部租户；`operateadmin` / `admin` / `employee` 仅返回自己所属的租户（`tenant_id` 为空时返回空列表）。租户新增/编辑/删除、设备分配租户（`PUT /iot/admin/device/assign/{device_id}`）及设备同步（`/syncAll`、`/sync`、`/syncProducts`）仅 `superadmin` 可调用。
- 用户租户分配：`POST /sys/user/add` 中非超管只能使用自己所属租户（传入其他租户返回 403，未传时自动取操作者所属租户）；`POST /iot/admin/device/user/assignTenant` 同样限制非超管只能分配自己所属的租户。前端用户管理里 `admin` 不展示租户选择，`operateadmin` 只显示自己所属租户。
- 设备绑定/解绑：非超管只能在自身可见设备集合内操作；绑定沿上级链向上同步绑定（最多到超管），解绑递归清理所有下级用户的绑定。写操作都会记录到 `sys_operation_log`。
- 查询下推：设备列表 `GET /device/list`、用户列表 `GET /sys/user/list`、统计分页 `GET /statistics/flatness`、告警列表 `GET /iot/alarms`、设备加工详情 `GET /statistics/device-detail`（`page` / `page_size`）、平面度叶片列表 `GET /flatness/blades` 均在 SQL 层完成 `COUNT` + `LIMIT/OFFSET`；其中平面度叶片列表先在 SQL 按 `(device_id, blade_id)` 聚合出 `before` / `after` 主键并过滤完整叶片，分组与分页在同一次查询用窗口函数带回总数（仅越界空页才补 COUNT），不再按原始行偏移补页。
- 聚合去重：首页 `GET /statistics/flatness/summary` 用一条按日分桶的 SQL 同时算出总量、今日量、均值、合格数与趋势基数；加工统计用一次按设备分组聚合同时得到整体与分设备指标；OEE 复用同一次分组聚合，并用一次 `DISTINCT(设备, 日期)` 同时得到生产天数与设备数（共 2 条 SQL）；型号统计 1 条 SQL；告警 Top 用一条递归 CTE SQL 完成按内容分组、按 `-` 拆分与计数（只返回各故障项次数 + 总数），不再把全表或全量明细读入内存，也不重复扫描/递归。
- 权限设备池：`get_my_device_ids` 非超管路径改为单条递归 CTE + 绑定表 `DISTINCT` 查询，替代按用户层级逐级 N+1 查询。
- 索引前提：上述时间排序/时间过滤查询依赖 `iot_process_log` / `iot_flatness_data` 的 `event_time`、`(device_id, event_time)` 索引（模型已声明；存量库必须执行 `python migrate_add_time_index.py --apply` 才会真正存在，否则仍是全表扫描 + filesort）。
- 修改账号名：必须登录，仅可修改 Token 对应账号自身的账号名。

## API 一览

返回结构说明：认证、用户、租户、设备管理、操作日志与 Webhook 接口使用 `schemas/response.py` 的 `Result` 包装（`success` / `code` / `message` / `result`，失败时多返回 `code=500`）；`/iot/*` 数据、统计、告警接口与 `/iot/reports/*` 报表接口直接返回业务字典（如 `{success, results, total, page, pageSize}`、`{success, rows}` 或 `{success, data}`），失败时返回 `{success: false, message}`，具体结构以 `/docs` 为准。

| 模块 | 路径前缀 | 主要端点 |
| --- | --- | --- |
| 根路径 | `/` | `GET /` 服务状态 |
| 认证 | `/sys` | `POST /sys/login`、`POST /sys/token/refresh`、`PUT /sys/user/changePassword` |
| 用户管理 | `/sys/user` | `GET /sys/user/list`（按角色过滤可见范围）、`POST /add`（创建时指定 `roleType`）、`PUT /edit`（姓名/重置密码）、`DELETE /delete` |
| 租户管理 | `/sys/tenant` | `GET /list`、`POST /add`、`PUT /edit`、`DELETE /delete` |
| 设备管理 | `/iot/admin/device` | `POST /syncAll`、`/sync`、`/syncProducts`；`GET /list`、`/withBladeData`、`/myDeviceIds`、`/userDeviceIds/{user_id}`、`/{device_id}`、`/allBindings`、`/user/extension/all`、`/user/extension/{user_id}`；`POST /bindUser`、`/unbindUser`、`/cleanUserBindings/{user_id}`、`/user/assignTenant`、`/user/extension`（调整角色/所属管理员）；`PUT /assign/{device_id}`（设备分配租户） |
| IoT 数据 | `/iot` | `GET /process-log/blades`、`/process-log/detail/{log_id}`、`/flatness/blades`、`/flatness/detail/{flatness_id}`；`GET /process-log/download`、`/flatness/download`；`POST /process-log/batch-download`、`/flatness/batch-download` |
| 统计与告警 | `/iot` | `GET /statistics/flatness`（`offset` / `limit` 分页，默认 0/20）、`/statistics/flatness/summary`（首页聚合摘要）、`/statistics/device-detail`（`page` / `page_size` 分页 + 全量汇总统计）、`/statistics/device-names`、`/alarms`（`page` / `page_size` 分页） |
| 报表中心 | `/iot/reports` | `GET /processing`、`/oee`、`/model`、`/alarm-top` 及各自 `/excel`；`GET /all/excel` 四合一工作簿。OEE 支持 `plannedHours`、`idealCycle` 参数，告警 Top 支持 `top` 参数；时间范围 `startTime` / `endTime`，筛选 `product` / `deviceName` |
| Webhook | `/webhook/event` | 见「Webhook 数据接入」 |

说明：
- 列表与详情分离：加工日志 / 平面度列表接口仅返回摘要并支持后端分页（`page` / `pageSize`），点击某条后再按主键请求详情。
- 平面度列表按 `(device_id, blade_id)` 聚合并只展示 `before` / `after` 均存在的叶片；分页在分组聚合结果上用 SQL `LIMIT/OFFSET` 完成，`total` 为完整叶片总数，翻页不缺失不重复。
- 合格标准全项目统一为加工后平面度 `after_flatness ≤ 0.5mm`。
- 注册顺序上，设备模块所有字面路径均写在 `/{device_id}` 之前，避免被路径参数误匹配。

## 数据库迁移脚本（存量环境）

全新环境建表时 `Base.metadata.create_all` 会按模型创建表与索引，无需运行迁移脚本；**已存在数据的存量库**不会自动补索引或改列属性，需要按需执行。所有脚本默认只做预检、不改动数据库，确认后再加 `--apply` / `--force`。

> ⚠️ 执行前请先完整备份数据库；部分脚本会删除历史数据或修改表结构。

| 脚本 | 用途 | 用法 |
| --- | --- | --- |
| `migrate_add_time_index.py` | 为 `iot_process_log` / `iot_flatness_data` 补 `event_time` 与 `(device_id, event_time)` 索引 | `python migrate_add_time_index.py --apply` |
| `migrate_drop_process_blade_index.py` | 删除 `iot_process_log` 上已失效的 `(device_id, blade_id, event_time)` 死索引 | `python migrate_drop_process_blade_index.py --apply` |
| `migrate_drop_flatness_blade_index.py` | 删除 `iot_flatness_data` 上已失效的 `(device_id, blade_id, event_time)` 死索引 | `python migrate_drop_flatness_blade_index.py --apply` |
| `migrate_blade_notnull.py` | 清理 `blade_id` 为 NULL 的历史行并将两表 `blade_id` 改为 NOT NULL；`--dedup` 可按唯一键去重只留最新一条 | `python migrate_blade_notnull.py --dedup --force` |

脚本需在 `iot_back` 目录下、已激活虚拟环境并配置好 `.env` 后运行：

```bash
cd iot_back
source .venv/bin/activate   # Windows: .venv\Scripts\activate

python migrate_add_time_index.py            # 预检
python migrate_add_time_index.py --apply    # 执行
python migrate_blade_notnull.py             # 预检 NULL 行
python migrate_blade_notnull.py --dedup     # 预检 NULL 行 + 重复行
python migrate_blade_notnull.py --dedup --force
```

## 启动与部署

### 开发启动

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python start.py
```

服务启动后：

| 地址 | 说明 |
| --- | --- |
| http://localhost:8080 | API 服务 |
| http://localhost:8080/docs | Swagger API 文档 |
| http://localhost:8080/redoc | ReDoc API 文档 |

> 启动日志写入 `logs/iot_back.log`（自动轮转）。若数据库连接失败，服务会以降级模式启动并在 stderr 提示，数据库相关接口不可用。

### 生产部署

`start.py` 固定 `reload=False`，`iot_back.sh` 直接启动即可用于生产；本地开发修改代码后手动重启进程。生产环境如需多进程，可改用多 worker 启动：

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers 4

# 或使用 gunicorn + uvicorn worker
gunicorn app.main:app -w 4 -k uvicorn.workers.UvicornWorker -b 0.0.0.0:8080
```

注意事项：
- 后端路由本身不带 `/api` 前缀，由 Nginx 反代时去掉前缀（例如 `location /api/ { proxy_pass http://127.0.0.1:8080/; }`）。
- `main.py` 中 CORS 目前为 `allow_origins=["*"]` 且 `allow_credentials=True`，生产环境建议改为明确的前端域名白名单。
- `.env` 含数据库与 JetLinks 真实密码，切勿提交到代码仓库。
