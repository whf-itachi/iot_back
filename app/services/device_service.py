"""设备管理服务 — 重构版：sys_user 合并了 extension + tenant"""
import uuid
import datetime
from fastapi import HTTPException
from sqlalchemy import select, delete, distinct, func, and_
from sqlalchemy.ext.asyncio import AsyncSession
from ..models.device import IotDevice
from ..models.device_user import IotDeviceUser
from ..models.iot_event import IotProcessLog, IotFlatnessData
from ..models.user import SysUser
from ..services.jetlinks_service import jetlinks


# ==================== 设备标识解析 ====================


async def resolve_device_ids(
    db: AsyncSession,
    device_name: str | None = None,
    device_names: list[str] | None = None,
    product: str | None = None,
) -> set[str] | None:
    """将可选的「设备名称 / 设备名称列表 / 产品」过滤条件解析为具体的 device_id 集合。

    - 三个参数均未提供 → 返回 None（表示「不按设备显式过滤」）。
    - 任一参数提供但未匹配到设备 → 返回空集 set()（表示「过滤后无设备」）。

    说明：产品（product）只是设备的描述属性，这里统一解析成设备集合，
    调用方后续用 device_id 做查询过滤，避免在数据表上按 device_name 过滤。
    """
    if not device_name and not device_names and not product:
        return None

    conds = []
    if device_name:
        conds.append(IotDevice.name == device_name)
    if device_names:
        conds.append(IotDevice.name.in_(device_names))
    if product:
        conds.append(func.lower(IotDevice.product_name) == product.strip().lower())

    stmt = select(IotDevice.id)
    if conds:
        stmt = stmt.where(and_(*conds))
    res = await db.execute(stmt)
    return {row[0] for row in res.all()}


# ==================== 租户上下文 ====================

async def get_user_tenant_id(db: AsyncSession, username: str) -> int | None:
    """获取用户的租户ID"""
    from .user_service import find_user_id_by_username
    user_id = await find_user_id_by_username(db, username)
    if not user_id:
        return None
    result = await db.execute(select(SysUser).where(SysUser.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        return None
    if user.role_type == "superadmin":
        return None
    return user.tenant_id if user.tenant_id and user.tenant_id != 0 else None


async def get_superadmin_id(db: AsyncSession) -> str | None:
    """获取超管的用户ID"""
    result = await db.execute(
        select(SysUser.id).where(SysUser.role_type == "superadmin")
    )
    row = result.first()
    return row[0] if row else None


# ==================== 设备 CRUD ====================

async def get_device_list(
    db: AsyncSession,
    page_no: int = 1,
    page_size: int = 20,
    state_value: str | None = None,
    name: str | None = None,
    tenant_id: int | None = None,
    allowed_ids: set[str] | None = None,
) -> dict:
    """分页查询设备（支持过滤 + 租户隔离 + 设备范围过滤）

    allowed_ids 为 None 表示不限制（超管）；非 None 时仅返回集合内设备
    （与 iot 数据接口使用同一「本人及下级绑定设备」范围，防止接口直接越权）。
    """
    if allowed_ids is not None and not allowed_ids:
        return {"records": [], "total": 0}
    stmt = select(IotDevice)
    if allowed_ids is not None:
        stmt = stmt.where(IotDevice.id.in_(allowed_ids))
    if state_value:
        stmt = stmt.where(IotDevice.state_value == state_value)
    if name:
        stmt = stmt.where(IotDevice.name.like(f"%{name}%"))
    if tenant_id is not None and tenant_id != 0:
        stmt = stmt.where(IotDevice.tenant_id == tenant_id)
    stmt = stmt.order_by(IotDevice.name)

    result = await db.execute(stmt)
    all_devices = result.scalars().all()

    total = len(all_devices)
    start = (page_no - 1) * page_size
    records = all_devices[start: start + page_size]

    return {
        "records": [
            {
                "id": d.id,
                "name": d.name,
                "description": d.description,
                "productId": d.product_id,
                "productName": d.product_name,
                "stateText": d.state_text,
                "stateValue": d.state_value,
                "deviceTypeText": d.device_type_text,
                "deviceTypeValue": d.device_type_value,
                "photoUrl": d.photo_url,
                "registryTime": d.registry_time,
                "createTimeJetlinks": d.create_time_jetlinks,
                "tenantId": d.tenant_id,
            }
            for d in records
        ],
        "total": total,
    }


async def get_device_by_id(db: AsyncSession, device_id: str) -> dict | None:
    result = await db.execute(select(IotDevice).where(IotDevice.id == device_id))
    d = result.scalar_one_or_none()
    if not d:
        return None
    return {
        "id": d.id, "name": d.name, "description": d.description,
        "productId": d.product_id, "productName": d.product_name,
        "stateText": d.state_text, "stateValue": d.state_value,
        "tenantId": d.tenant_id, "registryTime": d.registry_time,
    }


async def assign_to_tenant(db: AsyncSession, device_id: str, tenant_id: int | None) -> bool:
    """分配/取消分配设备给租户。取消时级联解绑所有用户"""
    result = await db.execute(select(IotDevice).where(IotDevice.id == device_id))
    device = result.scalar_one_or_none()
    if not device:
        return False
    device.tenant_id = tenant_id
    if tenant_id is None or tenant_id == 0:
        await db.execute(delete(IotDeviceUser).where(IotDeviceUser.device_id == device_id))
    await db.commit()
    return True


# ==================== 同步 ====================

async def sync_from_jetlinks(db: AsyncSession) -> int:
    devices = await jetlinks.sync_devices()
    count = 0
    for jd in devices:
        did = jd.get("id")
        if not did:
            continue
        result = await db.execute(select(IotDevice).where(IotDevice.id == did))
        existing = result.scalar_one_or_none()
        state = jd.get("state") or {}
        if existing:
            existing.name = jd.get("name", existing.name)
            existing.description = jd.get("describe", existing.description)
            existing.product_id = jd.get("productId", existing.product_id)
            existing.product_name = jd.get("productName", existing.product_name)
            existing.state_text = state.get("text", existing.state_text)
            existing.state_value = state.get("value", existing.state_value)
            existing.sync_time = datetime.datetime.now()
        else:
            db.add(IotDevice(
                id=did, name=jd.get("name", ""), description=jd.get("describe", ""),
                product_id=jd.get("productId", ""), product_name=jd.get("productName", ""),
                state_text=state.get("text", ""), state_value=state.get("value", ""),
                registry_time=jd.get("registryTime"), create_time_jetlinks=jd.get("createTime"),
                creator_id=jd.get("creatorId", ""), creator_name=jd.get("creatorName", ""),
                tenant_id=0,
            ))
        count += 1
    await db.commit()
    return count


# ==================== 设备-用户绑定 ====================

async def get_my_device_ids(
    db: AsyncSession,
    username: str | None = None,
    target_username: str | None = None,
    user_id: str | None = None,
) -> set[str]:
    """获取操作者可访问/可管理的设备ID池

    - 优先用 user_id（来自登录 Token，避免请求参数伪造身份），兼容 username 调用；
    - 超管 + 目标用户 → 目标用户租户的全部设备；
    - 超管 + 无目标 → 全部设备；
    - 非超管 → 层级继承（递归向下，即本人及所有下级绑定的设备）。
    """
    from .user_service import find_user_id_by_username
    if not user_id:
        user_id = await find_user_id_by_username(db, username or "")
    if not user_id:
        return set()

    result = await db.execute(select(SysUser).where(SysUser.id == user_id))
    operator = result.scalar_one_or_none()
    if not operator:
        return set()

    if operator.role_type == "superadmin" and target_username:
        return await _get_tenant_devices_for_user(db, target_username)

    if operator.role_type == "superadmin":
        result = await db.execute(select(IotDevice))
        return {d.id for d in result.scalars().all()}

    # 按上下级链递归：可见自己及所有下级用户的绑定设备；员工无下级仅自己
    device_ids: set[str] = set()
    await _add_user_tree_devices(db, user_id, device_ids)
    return device_ids


async def _add_user_tree_devices(db: AsyncSession, user_id: str, device_ids: set, visited: set | None = None):
    """递归收集用户及其所有下级用户的绑定设备（链上角色严格递减，天然有界，仍做防环）"""
    if visited is None:
        visited = set()
    if not user_id or user_id in visited:
        return
    visited.add(user_id)
    await _add_user_devices(db, user_id, device_ids)
    result = await db.execute(select(SysUser.id).where(SysUser.parent_id == user_id))
    for (child_id,) in result.all():
        await _add_user_tree_devices(db, child_id, device_ids, visited)


async def _collect_descendant_ids(db: AsyncSession, user_id: str, result_set: set) -> None:
    """递归收集所有下级用户ID"""
    rows = await db.execute(select(SysUser.id).where(SysUser.parent_id == user_id))
    for (child_id,) in rows.all():
        if child_id and child_id not in result_set:
            result_set.add(child_id)
            await _collect_descendant_ids(db, child_id, result_set)


async def _get_tenant_devices_for_user(db: AsyncSession, username: str) -> set[str]:
    from .user_service import find_user_id_by_username
    user_id = await find_user_id_by_username(db, username)
    if not user_id:
        return set()
    tid = await get_user_tenant_id(db, username)
    if tid is None or tid == 0:
        return set()
    result = await db.execute(select(IotDevice.id).where(IotDevice.tenant_id == tid))
    return {row[0] for row in result.all()}


async def _add_user_devices(db: AsyncSession, user_id: str, device_ids: set):
    result = await db.execute(
        select(IotDeviceUser.device_id).where(IotDeviceUser.user_id == user_id)
    )
    for (device_id,) in result.all():
        device_ids.add(device_id)


async def get_user_device_ids(db: AsyncSession, user_id: str) -> list[str]:
    result = await db.execute(
        select(IotDeviceUser.device_id).where(IotDeviceUser.user_id == user_id)
    )
    return [row[0] for row in result.all()]


async def get_all_bindings(
    db: AsyncSession,
    operator_id: str | None = None,
    operator_role: str | None = None,
) -> list[dict]:
    """获取设备-用户绑定列表（按操作者权限过滤：非超管仅本人及下级链用户）"""
    from .user_service import get_subtree_ids

    stmt = select(IotDeviceUser)
    if operator_role == "superadmin":
        pass
    elif operator_role in ("operateadmin", "admin"):
        if not operator_id:
            return []
        subtree = await get_subtree_ids(db, operator_id)
        stmt = stmt.where(IotDeviceUser.user_id.in_(subtree))
    elif operator_role == "employee":
        stmt = stmt.where(IotDeviceUser.user_id == operator_id)
    else:
        return []
    result = await db.execute(stmt)
    bindings = result.scalars().all()
    binding_user_ids = {b.user_id for b in bindings if b.user_id}
    user_map = {}
    if binding_user_ids:
        users_result = await db.execute(
            select(SysUser).where(SysUser.id.in_(binding_user_ids))
        )
        for u in users_result.scalars().all():
            user_map[u.id] = {"username": u.username, "realname": u.realname}
    return [
        {"device_id": b.device_id, "deviceId": b.device_id,
         "user_id": b.user_id, "userId": b.user_id,
         "username": user_map.get(b.user_id, {}).get("username", ""),
         "realname": user_map.get(b.user_id, {}).get("realname", ""),
        }
        for b in bindings
    ]


async def _ensure_binding(db: AsyncSession, device_id: str, user_id: str) -> None:
    dup = await db.execute(
        select(IotDeviceUser).where(
            IotDeviceUser.device_id == device_id,
            IotDeviceUser.user_id == user_id,
        )
    )
    if not dup.scalar_one_or_none():
        db.add(IotDeviceUser(
            id=str(uuid.uuid4()).replace("-", "")[:32],
            device_id=device_id, user_id=user_id,
        ))


async def bind_user(db: AsyncSession, device_id: str, user_id: str) -> None:
    device = await db.execute(select(IotDevice).where(IotDevice.id == device_id))
    if not device.scalar_one_or_none():
        raise ValueError("设备不存在")

    u = await db.execute(select(SysUser).where(SysUser.id == user_id))
    user = u.scalar_one_or_none()
    if not user:
        raise ValueError("用户不存在")

    # 绑定用户自身，并沿上级链向上同步绑定（最多到 superadmin，遇到已访问节点防环）
    current_uid = user.id
    visited: set[str] = set()
    while current_uid and current_uid not in visited:
        visited.add(current_uid)
        u_res = await db.execute(select(SysUser).where(SysUser.id == current_uid))
        cur = u_res.scalar_one_or_none()
        if not cur:
            break
        await _ensure_binding(db, device_id, cur.id)
        if cur.role_type == "superadmin":
            break
        current_uid = cur.parent_id
    await db.commit()


async def unbind_user(db: AsyncSession, device_id: str, user_id: str) -> None:
    """解绑设备，并级联解绑该用户的所有下级"""
    user_ids_to_unbind = {user_id}
    await _collect_descendant_ids(db, user_id, user_ids_to_unbind)

    for uid in user_ids_to_unbind:
        await db.execute(delete(IotDeviceUser).where(
            IotDeviceUser.device_id == device_id, IotDeviceUser.user_id == uid))
    await db.commit()


async def clean_user_bindings(db: AsyncSession, user_id: str) -> int:
    result = await db.execute(delete(IotDeviceUser).where(IotDeviceUser.user_id == user_id))
    await db.commit()
    return result.rowcount


# ==================== 用户-租户分配 ====================

async def assign_user_tenant(db: AsyncSession, username: str, tenant_id: int) -> None:
    """分配用户到租户"""
    from .user_service import find_user_id_by_username
    user_id = await find_user_id_by_username(db, username)
    if not user_id:
        raise ValueError(f"用户 {username} 不存在")
    result = await db.execute(select(SysUser).where(SysUser.id == user_id))
    user = result.scalar_one_or_none()
    if user:
        user.tenant_id = tenant_id
        await db.commit()


# ==================== 用户扩展（角色+上下级链） ====================

async def get_extension(db: AsyncSession, user_id: str) -> dict:
    result = await db.execute(select(SysUser).where(SysUser.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        return {"userId": user_id, "parentId": None, "roleType": "employee"}
    return {
        "userId": user.id, "parentId": user.parent_id, "parent_id": user.parent_id,
        "roleType": user.role_type, "tenantId": user.tenant_id,
    }


async def save_extension(db: AsyncSession, data: dict) -> None:
    """保存用户角色/上级账号（操作 sys_user 表）

    保留上下级链并按角色严格约束：
    - superadmin 无上级；
    - operateadmin 只能挂在 operateadmin / superadmin 下；
    - admin 可挂在非员工账号下（admin / operateadmin / superadmin）；
    - employee 必须挂在 admin 名下（受每管理员员工数上限限制）。
    调整角色时同时校验名下下级角色兼容性（名下有员工的账号不能降级为员工）。
    """
    from .user_service import check_employee_limit
    from ..utils.security import validate_user_parent, validate_user_children
    user_id = data.get("userId")
    role_type = data.get("roleType")
    parent_id = data.get("parentId")

    if role_type not in ("employee", "admin", "operateadmin", "superadmin"):
        raise ValueError("非法角色类型")

    result = await db.execute(select(SysUser).where(SysUser.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise ValueError("用户不存在")

    # 调整角色前校验名下下级角色是否兼容：
    # 仅阻止降级/平级时的不兼容（如名下有员工的管理员降级为员工），升级（如 admin -> operateadmin）放行
    try:
        await validate_user_children(db, user_id, role_type, old_role=user.role_type)
        parent_id = await validate_user_parent(
            db, user_id, role_type, parent_id,
            old_role=user.role_type, old_parent_id=user.parent_id,
        )
    except HTTPException as e:
        raise ValueError(e.detail)

    if role_type == "employee":
        p_result = await db.execute(select(SysUser).where(SysUser.id == parent_id))
        parent = p_result.scalar_one_or_none()
        await check_employee_limit(db, parent_id, exclude_user_id=user_id)
        user.parent_id = parent_id
        user.role_type = "employee"
        # 员工租户跟随所属管理员
        user.tenant_id = parent.tenant_id if parent else user.tenant_id
    else:
        user.parent_id = parent_id
        user.role_type = role_type
    await db.commit()


async def get_all_extensions(
    db: AsyncSession,
    operator_id: str | None = None,
    operator_role: str | None = None,
) -> list[dict]:
    """获取用户扩展信息（按操作者权限过滤：非超管仅本人及下级链）"""
    from .user_service import get_subtree_ids

    stmt = select(SysUser)
    if operator_role == "superadmin":
        pass
    elif operator_role in ("operateadmin", "admin"):
        if not operator_id:
            return []
        subtree = await get_subtree_ids(db, operator_id)
        stmt = stmt.where(SysUser.id.in_(subtree))
    elif operator_role == "employee":
        stmt = stmt.where(SysUser.id == operator_id)
    else:
        return []
    result = await db.execute(stmt)
    users = result.scalars().all()

    return [
        {
            "userId": u.id, "user_id": u.id,
            "parentId": u.parent_id, "parent_id": u.parent_id,
            "roleType": u.role_type, "role_type": u.role_type,
            "username": u.username, "realname": u.realname or "",
        }
        for u in users
    ]


# ==================== 叶片数据设备过滤 ====================

async def get_devices_with_blade_data(
    db: AsyncSession,
    data_type: str = "processLog",
    tenant_id: int | None = None,
    allowed_ids: set[str] | None = None,
) -> list[dict]:
    """获取有叶片加工/平面度数据的设备列表

    Args:
        data_type: "processLog" 查询 iot_process_log, "flatness" 查询 iot_flatness_data
        tenant_id: 非 None 且非 0 时按租户过滤
        allowed_ids: 非 None 时仅返回集合内设备（与用户可见设备范围一致）
    """
    if allowed_ids is not None and not allowed_ids:
        return []
    model = IotProcessLog if data_type == "processLog" else IotFlatnessData

    # 查询有数据的 device_id（去重）
    stmt = select(distinct(model.device_id)).where(model.device_id.isnot(None))
    result = await db.execute(stmt)
    valid_ids = {row[0] for row in result.all()}
    if not valid_ids:
        return []
    if allowed_ids is not None:
        valid_ids &= allowed_ids
        if not valid_ids:
            return []

    # 查询对应设备
    device_stmt = select(IotDevice).where(IotDevice.id.in_(valid_ids))
    if tenant_id is not None and tenant_id != 0:
        device_stmt = device_stmt.where(IotDevice.tenant_id == tenant_id)
    device_stmt = device_stmt.order_by(IotDevice.name)
    result = await db.execute(device_stmt)
    devices = result.scalars().all()

    return [
        {
            "id": d.id, "name": d.name, "description": d.description,
            "productId": d.product_id, "productName": d.product_name,
            "stateText": d.state_text, "stateValue": d.state_value,
            "deviceTypeText": d.device_type_text, "deviceTypeValue": d.device_type_value,
            "photoUrl": d.photo_url, "registryTime": d.registry_time,
            "createTimeJetlinks": d.create_time_jetlinks, "tenantId": d.tenant_id,
        }
        for d in devices
    ]
