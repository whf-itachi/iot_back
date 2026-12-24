"""用户管理路由"""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from pydantic import BaseModel, model_validator
from ..database import get_db
from ..schemas.response import Result
from ..services import user_service, operation_log_service
from ..models.user import SysUser
from ..utils.security import (
    require_auth, require_admin, check_in_my_chain,
    ensure_can_grant_role, get_db_role, ADMIN_ROLES,
)
from ..utils.ip import get_client_ip

router = APIRouter(tags=["用户管理"])

ROLE_LABELS = {"employee": "员工", "admin": "管理员", "operateadmin": "实施管理员", "superadmin": "超级管理员"}


class AddUserRequest(BaseModel):
    username: str
    password: str = "123456"
    realname: str = ""
    roleType: str  # 创建时必须指定角色
    parentId: str | None = None
    tenantId: int | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_empty(cls, data: object) -> object:
        # 前端下拉「不分配 / 无上级」会传空字符串，统一转为 None
        if isinstance(data, dict):
            for k in ("parentId", "tenantId"):
                if data.get(k) in ("", None):
                    data[k] = None
        return data


class EditUserRequest(BaseModel):
    realname: str | None = None
    password: str | None = None


def _user_label(user) -> str:
    """生成用户可读标识：zhangsan（张三）[abc123]"""
    if not user:
        return "未知用户"
    return f"{user.username}（{user.realname or '未填姓名'}）[{user.id}]"


@router.get("/sys/user/list")
async def list_users(
    pageNo: int = Query(1, alias="pageNo"),
    pageSize: int = Query(200, alias="pageSize"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_auth),
):
    try:
        operator_id = current_user.get("sub", "")
        operator_role = await get_db_role(db, operator_id)
        data = await user_service.get_user_list(db, pageNo, pageSize, operator_id, operator_role)
        return Result.ok(data, "查询成功")
    except Exception as e:
        return Result.error(str(e))


@router.post("/sys/user/add")
async def add_user(
    req: AddUserRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    try:
        payload = req.model_dump()
        role_type = req.roleType
        operator_role = await ensure_can_grant_role(db, _admin, role_type)
        if operator_role not in ADMIN_ROLES:
            raise HTTPException(status_code=403, detail="仅管理员可新增用户")

        payload["roleType"] = role_type

        # 非超管只能使用自己所属的租户
        if operator_role != "superadmin":
            p_result = await db.execute(select(SysUser).where(SysUser.id == _admin.get("sub")))
            operator_row = p_result.scalar_one_or_none()
            own_tenant_id = operator_row.tenant_id if operator_row else None
            req_tenant_id = payload.get("tenantId")
            if req_tenant_id is not None and req_tenant_id != own_tenant_id:
                raise HTTPException(status_code=403, detail="只能选择您所属的租户")
            payload["tenantId"] = own_tenant_id

        if operator_role == "admin":
            # 管理员只能创建自己名下的员工
            payload["parentId"] = _admin.get("sub")
        elif role_type == "employee":
            parent_id = req.parentId or None
            if not parent_id:
                raise HTTPException(status_code=400, detail="员工账号必须指定所属管理员")
            if operator_role != "superadmin":
                await check_in_my_chain(db, _admin, parent_id)
            payload["parentId"] = parent_id
        else:
            # 非员工保留上下级链：未指定上级时默认挂在操作者名下；超管无上级
            if role_type == "superadmin":
                parent_id = None
            else:
                parent_id = req.parentId or _admin.get("sub")
                if req.parentId and operator_role != "superadmin":
                    await check_in_my_chain(db, _admin, parent_id)
            payload["parentId"] = parent_id

        result = await user_service.add_user(db, payload)
        await operation_log_service.create_log(
            db, account=_admin.get("username", ""), operation_type="新增用户",
            detail=f"新增用户 {req.username}（{req.realname or '未填姓名'}），角色：{ROLE_LABELS.get(role_type, role_type)}",
            ip_address=get_client_ip(request),
        )
        return Result.ok(result, "新增成功")
    except HTTPException:
        raise
    except ValueError as e:
        return Result.error(str(e))


@router.put("/sys/user/edit")
async def edit_user(
    req: EditUserRequest,
    request: Request,
    id: str = Query(..., alias="id"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """编辑用户基础信息：姓名、重置密码。角色调整走用户扩展接口。
    仅管理员/上级可重置下级账号；修改本人资料请走 /sys/user/changePassword。"""
    if id == current_user.get("sub", ""):
        raise HTTPException(status_code=403, detail="不能通过用户编辑接口修改自己的账号，请使用个人资料修改")
    await user_service.ensure_can_manage_user(db, current_user, id)

    try:
        result = await db.execute(select(SysUser).where(SysUser.id == id))
        user = result.scalar_one_or_none()
        if not user:
            raise ValueError("用户不存在")
        label = _user_label(user)

        updates = {}
        changes = []
        if req.realname is not None and req.realname != (user.realname or ""):
            updates["realname"] = req.realname
            changes.append(f"姓名：{user.realname or '无'} → {req.realname or '无'}")
        if req.password:
            updates["password"] = req.password
            changes.append("重置了密码")

        if not updates:
            return Result.ok(None, "无变更")

        await user_service.edit_user(db, id, updates)
        await operation_log_service.create_log(
            db, account=current_user.get("username", ""), operation_type="编辑用户",
            detail=f"编辑用户 {label}：" + "，".join(changes),
            ip_address=get_client_ip(request),
        )
        return Result.ok(None, "修改成功")
    except ValueError as e:
        return Result.error(str(e))


@router.delete("/sys/user/delete")
async def delete_user(
    request: Request,
    id: str = Query(..., alias="id"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    if id == current_user.get("sub"):
        raise HTTPException(status_code=400, detail="不能删除当前登录账号")
    await user_service.ensure_can_manage_user(db, current_user, id)
    try:
        result = await db.execute(select(SysUser).where(SysUser.id == id))
        user = result.scalar_one_or_none()
        if not user:
            raise ValueError("用户不存在")
        if user.role_type == "admin":
            emp_result = await db.execute(
                select(func.count()).select_from(SysUser).where(
                    SysUser.parent_id == id, SysUser.role_type == "employee"
                )
            )
            if (emp_result.scalar_one() or 0) > 0:
                raise ValueError("该管理员名下仍有员工账号，请先处理员工账号")
        child_result = await db.execute(
            select(func.count()).select_from(SysUser).where(SysUser.parent_id == id)
        )
        if (child_result.scalar_one() or 0) > 0:
            raise ValueError("该账号下仍有下级账号，请先处理下级账号")
        label = _user_label(user)
        await user_service.delete_user(db, id)
        await operation_log_service.create_log(
            db, account=current_user.get("username", ""), operation_type="删除用户",
            detail=f"删除用户 {label}",
            ip_address=get_client_ip(request),
        )
        return Result.ok(None, "删除成功")
    except ValueError as e:
        return Result.error(str(e))
