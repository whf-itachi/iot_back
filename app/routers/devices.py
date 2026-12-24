"""设备管理路由 — /api/iot/admin/device/*"""
from fastapi import APIRouter, Depends, HTTPException, Query, Body, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from ..database import get_db
from ..schemas.response import Result
from ..utils.security import (
    require_auth, require_admin, check_in_my_chain,
    ensure_can_grant_role, get_db_role, validate_user_parent,
)
from ..utils.ip import get_client_ip
from ..services import device_service, operation_log_service, user_service
from ..models.user import SysUser
from ..models.device import IotDevice
from ..models.tenant import SysTenant
from .iot import _get_allowed_device_ids

router = APIRouter(tags=["设备管理"])


async def _user_label(db: AsyncSession, user_id: str) -> str:
    """获取用户可读标识"""
    if not user_id:
        return "未知用户"
    result = await db.execute(select(SysUser).where(SysUser.id == user_id))
    u = result.scalar_one_or_none()
    return f"{u.username}（{u.realname or ''}）" if u else user_id


async def _device_label(db: AsyncSession, device_id: str) -> str:
    """获取设备可读标识"""
    if not device_id:
        return "未知设备"
    result = await db.execute(select(IotDevice).where(IotDevice.id == device_id))
    d = result.scalar_one_or_none()
    return f"「{d.name}」" if d else device_id


async def _tenant_label(db: AsyncSession, tenant_id: int) -> str:
    """获取租户可读标识"""
    if not tenant_id:
        return "无租户"
    result = await db.execute(select(SysTenant).where(SysTenant.id == tenant_id))
    t = result.scalar_one_or_none()
    return f"「{t.name}」" if t else f"ID:{tenant_id}"


async def _device_scope(db: AsyncSession, current_user: dict) -> set[str] | None:
    """当前用户可访问/可管理的设备ID范围（复用 iot 路由的 _get_allowed_device_ids，
    身份只取 Token sub：超管返回 None 表示不限制，其他角色仅本人及下级绑定设备）。"""
    return await _get_allowed_device_ids(db, current_user)


# ==================== 同步 ====================

@router.post("/iot/admin/device/syncAll")
async def sync_all(
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    import traceback, sys
    try:
        if await get_db_role(db, _admin.get("sub", "")) != "superadmin":
            raise HTTPException(status_code=403, detail="仅超级管理员可同步设备")
        count = await device_service.sync_from_jetlinks(db)
        return Result.ok(f"同步完成：设备 {count} 台", "同步成功")
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        return Result.error(f"{type(e).__name__}: {e}" if str(e) else f"{type(e).__name__}（无异常信息，请查看服务端控制台）")


@router.post("/iot/admin/device/sync")
async def sync_devices(
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    try:
        if await get_db_role(db, _admin.get("sub", "")) != "superadmin":
            raise HTTPException(status_code=403, detail="仅超级管理员可同步设备")
        count = await device_service.sync_from_jetlinks(db)
        return Result.ok(f"成功同步 {count} 台设备")
    except HTTPException:
        raise
    except Exception as e:
        return Result.error(str(e))


@router.post("/iot/admin/device/syncProducts")
async def sync_products(
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    from ..services.jetlinks_service import jetlinks
    try:
        if await get_db_role(db, _admin.get("sub", "")) != "superadmin":
            raise HTTPException(status_code=403, detail="仅超级管理员可同步产品")
        products = await jetlinks.sync_products()
        return Result.ok(f"成功同步 {len(products)} 个产品")
    except HTTPException:
        raise
    except Exception as e:
        return Result.error(str(e))


# ==================== 设备列表（字面路径，必须在 /{device_id} 之前） ====================

@router.get("/iot/admin/device/withBladeData")
async def device_with_blade_data(
    dataType: str = Query("processLog", alias="dataType"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_auth),
):
    """获取有叶片加工/平面度数据的设备"""
    try:
        tenant_id: int | None = None
        if current_user and current_user.get("username"):
            tenant_id = await device_service.get_user_tenant_id(db, current_user["username"])
        scope = await _device_scope(db, current_user)
        data = await device_service.get_devices_with_blade_data(
            db, dataType, tenant_id, allowed_ids=scope
        )
        return Result.ok(data, "查询成功")
    except Exception as e:
        return Result.error(str(e))


@router.get("/iot/admin/device/list")
async def device_list(
    pageNo: int = Query(1, alias="pageNo"),
    pageSize: int = Query(20, alias="pageSize"),
    stateValue: str | None = Query(None, alias="stateValue"),
    name: str | None = Query(None, alias="name"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_auth),
):
    try:
        # 租户过滤：非超管用户只看自己租户的设备
        tenant_id: int | None = None
        if current_user and current_user.get("username"):
            tenant_id = await device_service.get_user_tenant_id(db, current_user["username"])
        scope = await _device_scope(db, current_user)

        data = await device_service.get_device_list(
            db, pageNo, pageSize, stateValue, name, tenant_id, allowed_ids=scope
        )
        return Result.ok(data, "查询成功")
    except Exception as e:
        return Result.error(str(e))


# ==================== 设备-用户绑定（字面路径，必须在 /{device_id} 之前） ====================

@router.get("/iot/admin/device/myDeviceIds")
async def my_device_ids(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_auth),
):
    """获取当前用户可访问的设备ID池（身份只取 Token 的 sub，不接受用户名/目标用户参数）"""
    try:
        ids = await device_service.get_my_device_ids(
            db, user_id=current_user.get("sub", "")
        )
        return Result.ok(list(ids))
    except Exception as e:
        return Result.error(str(e))


@router.get("/iot/admin/device/userDeviceIds/{user_id}")
async def user_device_ids(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    try:
        await user_service.ensure_can_manage_user(db, current_user, user_id)
        ids = await device_service.get_user_device_ids(db, user_id)
        return Result.ok(ids)
    except HTTPException:
        raise
    except Exception as e:
        return Result.error(str(e))


@router.get("/iot/admin/device/allBindings")
async def all_bindings(
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    try:
        operator_id = _admin.get("sub", "")
        operator_role = await get_db_role(db, operator_id)
        data = await device_service.get_all_bindings(
            db, operator_id=operator_id, operator_role=operator_role
        )
        return Result.ok(data)
    except Exception as e:
        return Result.error(str(e))


@router.post("/iot/admin/device/bindUser")
async def bind_user(
    request: Request,
    body: dict = Body(...),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    try:
        device_id = body.get("deviceId")
        user_id = body.get("userId")
        await user_service.ensure_can_manage_user(db, current_user, user_id)
        scope = await _device_scope(db, current_user)
        if scope is not None and device_id not in scope:
            raise HTTPException(status_code=403, detail="无权操作该设备")
        device_label = await _device_label(db, device_id)
        user_label = await _user_label(db, user_id)
        await device_service.bind_user(db, device_id, user_id)
        await operation_log_service.create_log(
            db, account=current_user.get("username", ""), operation_type="设备绑定用户",
            detail=f"设备 {device_label} 绑定用户 {user_label}",
            ip_address=get_client_ip(request),
        )
        return Result.ok(None, "绑定成功")
    except HTTPException:
        raise
    except ValueError as e:
        return Result.error(str(e))


@router.post("/iot/admin/device/unbindUser")
async def unbind_user(
    request: Request,
    body: dict = Body(...),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    try:
        device_id = body.get("deviceId")
        user_id = body.get("userId")
        await user_service.ensure_can_manage_user(db, current_user, user_id)
        scope = await _device_scope(db, current_user)
        if scope is not None and device_id not in scope:
            raise HTTPException(status_code=403, detail="无权操作该设备")
        device_label = await _device_label(db, device_id)
        user_label = await _user_label(db, user_id)
        await device_service.unbind_user(db, device_id, user_id)
        await operation_log_service.create_log(
            db, account=current_user.get("username", ""), operation_type="设备解绑用户",
            detail=f"设备 {device_label} 解绑用户 {user_label}",
            ip_address=get_client_ip(request),
        )
        return Result.ok(None, "解绑成功")
    except HTTPException:
        raise
    except Exception as e:
        return Result.error(str(e))


@router.post("/iot/admin/device/cleanUserBindings/{user_id}")
async def clean_bindings(
    user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    try:
        await user_service.ensure_can_manage_user(db, current_user, user_id)
        n = await device_service.clean_user_bindings(db, user_id)
        if n > 0:
            user_label = await _user_label(db, user_id)
            await operation_log_service.create_log(
                db, account=current_user.get("username", ""), operation_type="清理用户设备绑定",
                detail=f"清理了用户 {user_label} 的 {n} 条设备绑定",
                ip_address=get_client_ip(request),
            )
        return Result.ok(f"已清理 {n} 条绑定")
    except Exception as e:
        return Result.error(str(e))


# ==================== 用户-租户 ====================

@router.post("/iot/admin/device/user/assignTenant")
async def assign_user_tenant(
    request: Request,
    body: dict = Body(...),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    try:
        username = body.get("username")
        tenant_id = body.get("tenantId")
        if tenant_id in ("", None):
            tenant_id = None
        elif not isinstance(tenant_id, int):
            try:
                tenant_id = int(tenant_id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="非法租户ID")
        # 非超管只能给用户分配自己所属的租户
        operator_id = current_user.get("sub", "")
        operator_role = await get_db_role(db, operator_id)
        if operator_role != "superadmin":
            own_row = (await db.execute(
                select(SysUser.tenant_id).where(SysUser.id == operator_id)
            )).first()
            own_tenant_id = own_row[0] if own_row else None
            if tenant_id != own_tenant_id:
                raise HTTPException(status_code=403, detail="只能选择您所属的租户")
        # 查目标用户 ID 做权限检查
        target_result = await db.execute(select(SysUser.id).where(SysUser.username == username))
        target_row = target_result.first()
        if target_row:
            await user_service.ensure_can_manage_user(db, current_user, target_row[0])
        # 检查是否真正发生变化
        old_result = await db.execute(select(SysUser.tenant_id).where(SysUser.username == username))
        old_row = old_result.first()
        old_tid = old_row[0] if old_row else None
        if old_tid == tenant_id:
            return Result.ok(None, "租户未变化，无需更新")

        tenant_label = await _tenant_label(db, tenant_id)
        old_label = await _tenant_label(db, old_tid)
        await device_service.assign_user_tenant(db, username, tenant_id)
        await operation_log_service.create_log(
            db, account=current_user.get("username", ""), operation_type="用户分配租户",
            detail=f"用户 {username} 租户：{old_label} → {tenant_label}",
            ip_address=get_client_ip(request),
        )
        return Result.ok(None, "分配成功")
    except ValueError as e:
        return Result.error(str(e))


# ==================== 用户扩展（角色+层级） ====================

@router.get("/iot/admin/device/user/extension/all")
async def all_extensions(
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    try:
        operator_role = await get_db_role(db, _admin.get("sub", ""))
        data = await device_service.get_all_extensions(
            db, operator_id=_admin.get("sub", ""), operator_role=operator_role
        )
        return Result.ok(data)
    except Exception as e:
        return Result.error(str(e))


@router.get("/iot/admin/device/user/extension/{user_id}")
async def get_extension(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_auth),
):
    """查询用户扩展信息（仅本人或管理员查询自己链内账号）"""
    try:
        if user_id != current_user.get("sub", ""):
            operator_role = await get_db_role(db, current_user.get("sub", ""))
            if operator_role not in ("admin", "operateadmin", "superadmin"):
                raise HTTPException(status_code=403, detail="无权查看该用户信息")
            await user_service.ensure_can_manage_user(db, current_user, user_id)
        data = await device_service.get_extension(db, user_id)
        return Result.ok(data)
    except HTTPException:
        raise
    except Exception as e:
        return Result.error(str(e))


@router.post("/iot/admin/device/user/extension")
async def save_extension(
    request: Request,
    body: dict = Body(...),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_auth),
):
    """调整用户角色 / 上级账号。

    规则：
    - superadmin / operateadmin 可按授予范围调整角色；admin 可把名下链内的
      employee 转换为 admin，也可把名下无员工/下级的 admin 调整为 employee；
    - 不能修改自己的角色；
    - 保留上下级链：operateadmin 挂在 operateadmin / superadmin 下，admin 可挂在非员工账号下
      （admin / operateadmin / superadmin），员工只能挂在 admin 下；superadmin 无上级；
      非 superadmin 只能把用户挂到自己或自己链内账号下；角色调整需通过从属关系与下级兼容性校验；
    - 严格限制：名下有员工（或下级）账号的 admin 账号不能设置为 employee；
    - admin 仅能在自己下级链内调整账号的角色与所属上级（上级只能选自己或自己名下的管理员）。
    """
    try:
        user_id = body.get("userId")
        role_type = body.get("roleType")
        parent_id = body.get("parentId")
        operator_id = current_user.get("sub", "")

        if not user_id or not role_type:
            raise HTTPException(status_code=400, detail="缺少 userId 或 roleType")

        db_operator_role = await get_db_role(db, operator_id)
        if db_operator_role == "admin":
            # admin 仅可把名下员工转为管理员，或在名下员工/管理员间调整
            if role_type not in ("employee", "admin"):
                raise HTTPException(status_code=403, detail="管理员只能将名下员工调整为管理员或员工")
            operator_role = "admin"
        else:
            operator_role = await ensure_can_grant_role(db, current_user, role_type)
            if operator_role not in ("operateadmin", "superadmin"):
                raise HTTPException(status_code=403, detail="仅管理员及以上可调整用户角色")

        await user_service.ensure_can_manage_user(db, current_user, user_id)
        if user_id == operator_id:
            raise HTTPException(status_code=403, detail="不能修改自己的角色")

        old = await device_service.get_extension(db, user_id)
        old_role = old.get("roleType") if old else None
        old_parent = old.get("parentId") if old else None

        # 严格限制：名下有员工（或下级）账号的 admin 账号不能设置为员工
        if role_type == "employee" and old_role == "admin":
            child_roles = (await db.execute(
                select(SysUser.role_type).where(SysUser.parent_id == user_id)
            )).scalars().all()
            if any((r or "") == "employee" for r in child_roles):
                raise HTTPException(status_code=400, detail="该管理员名下仍有员工账号，不能设置为员工")
            if child_roles:
                raise HTTPException(status_code=400, detail="该管理员名下仍有下级账号，不能设置为员工")

        if operator_role == "admin":
            # 管理员可在自己名下链内调整账号的所属上级（候选范围：自己或自己名下的管理员账号），
            # 但目标账号必须始终留在自己的下级链内，不能挂到链外
            if "parentId" in body:
                parent_id = parent_id or None
            else:
                parent_id = old_parent
            if not parent_id:
                raise HTTPException(status_code=400, detail="该账号未挂在管理员名下，无法调整角色")
            subtree = await user_service.get_subtree_ids(db, operator_id)
            if parent_id not in subtree:
                raise HTTPException(status_code=403, detail="只能将账号挂在自己或自己名下的管理员账号下")
        elif role_type == "superadmin":
            parent_id = None
        elif role_type == "employee":
            if parent_id == "":
                parent_id = None
            # 未传上级时保留原上级（仅当原上级是管理员时才有意义）
            if parent_id is None:
                parent_id = old_parent
            if not parent_id:
                raise HTTPException(status_code=400, detail="员工账号必须指定所属管理员")
            if parent_id == user_id:
                raise HTTPException(status_code=400, detail="所属管理员不能是用户本人")
        else:
            # 非员工保留上级关系，不强制清空
            if "parentId" in body:
                parent_id = parent_id or None
            else:
                parent_id = old_parent
            if not parent_id:
                # 未指定上级时，默认挂到当前操作者名下（超管创建可无上级）
                parent_id = operator_id if operator_role != "superadmin" else None

        parent_id = await validate_user_parent(
            db, user_id, role_type, parent_id,
            old_role=old_role, old_parent_id=old_parent,
        )
        if parent_id and operator_role not in ("superadmin", "admin"):
            await check_in_my_chain(db, current_user, parent_id)

        if old_role == role_type and (old_parent or None) == (parent_id or None):
            return Result.ok("未变化，无需更新")

        user_label = await _user_label(db, user_id)
        await device_service.save_extension(db, {**body, "roleType": role_type, "parentId": parent_id})

        changes = []
        if old_role != role_type:
            changes.append(f"角色：{old_role or '无'} → {role_type}")
        if (old_parent or None) != (parent_id or None):
            old_parent_label = await _user_label(db, old_parent) if old_parent else "无"
            new_parent_label = await _user_label(db, parent_id) if parent_id else "无"
            changes.append(f"上级：{old_parent_label} → {new_parent_label}")

        await operation_log_service.create_log(
            db, account=current_user.get("username", ""), operation_type="保存用户扩展信息",
            detail=f"用户 {user_label} " + "，".join(changes),
            ip_address=get_client_ip(request),
        )
        return Result.ok("ok")
    except HTTPException:
        raise
    except ValueError as e:
        return Result.error(str(e))
    except Exception as e:
        return Result.error(str(e))


# ==================== 单个设备操作（参数化路径，必须在所有字面路径之后） ====================

@router.get("/iot/admin/device/{device_id}")
async def device_detail(
    device_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_auth),
):
    try:
        scope = await _device_scope(db, current_user)
        if scope is not None and device_id not in scope:
            raise HTTPException(status_code=403, detail="无权查看该设备")
        data = await device_service.get_device_by_id(db, device_id)
        if data:
            return Result.ok(data)
        return Result.error("设备不存在")
    except HTTPException:
        raise
    except Exception as e:
        return Result.error(str(e))


@router.put("/iot/admin/device/assign/{device_id}")
async def assign_to_tenant(
    device_id: str,
    request: Request,
    body: dict = Body(...),
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    try:
        if await get_db_role(db, _admin.get("sub", "")) != "superadmin":
            raise HTTPException(status_code=403, detail="仅超级管理员可分配设备租户")
        tenant_id = body.get("tenantId")
        # 检查是否真正发生变化
        old = await device_service.get_device_by_id(db, device_id)
        old_tid = old.get("tenantId") if old else None
        if old_tid == tenant_id:
            return Result.ok(None, "租户未变化，无需更新")

        device_label = await _device_label(db, device_id)
        ok = await device_service.assign_to_tenant(db, device_id, tenant_id)
        detail = f"设备 {device_label} "
        if tenant_id:
            tenant_label = await _tenant_label(db, tenant_id)
            old_label = await _tenant_label(db, old_tid)
            detail += f"租户：{old_label} → {tenant_label}"
        else:
            detail += "取消租户分配"
        await operation_log_service.create_log(
            db, account=_admin.get("username", ""), operation_type="设备分配租户",
            detail=detail, ip_address=get_client_ip(request),
        )
        return Result.ok(None, "分配成功" if ok else "设备不存在")
    except HTTPException:
        raise
    except Exception as e:
        return Result.error(str(e))
