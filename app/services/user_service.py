"""用户管理服务 — 角色层级：superadmin -> operateadmin -> admin -> employee"""
import uuid
import datetime
from fastapi import HTTPException
from sqlalchemy import select, func, literal
from sqlalchemy.ext.asyncio import AsyncSession
from ..config import settings
from ..models.user import SysUser
from ..utils.security import (
    hash_password, check_password_strength, ROLE_LEVEL, validate_user_parent,
    get_db_role, check_in_my_chain,
)

# 上下级链最大深度（防御异常数据成环；正常业务链远小于该值）
_MAX_SUBTREE_DEPTH = 100


def _subtree_cte(root_id: str):
    """构造递归 CTE：root_id 本人及其所有下级账号的 id 集合（在数据库内递归，不把全表读进内存）。"""
    base = (
        select(SysUser.id.label("id"), literal(0).label("depth"))
        .where(SysUser.id == root_id)
        .cte(name="visible_subtree", recursive=True)
    )
    recursive = (
        select(SysUser.id.label("id"), (base.c.depth + 1).label("depth"))
        .where(
            SysUser.parent_id == base.c.id,
            base.c.depth < _MAX_SUBTREE_DEPTH,
        )
    )
    return base.union_all(recursive)


async def get_subtree_ids(db: AsyncSession, root_id: str) -> set[str]:
    """查询 root_id 本人及其所有下级账号的 ID 集合（递归 CTE 下推数据库，带深度防环）。"""
    if not root_id:
        return set()
    subtree = _subtree_cte(root_id)
    result = await db.execute(select(subtree.c.id))
    return {row[0] for row in result.all()}


async def ensure_can_manage_user(db: AsyncSession, operator: dict, target_user_id: str) -> None:
    """校验操作者是否有权管理目标用户。

    - superadmin / operateadmin / employee：沿用 check_in_my_chain 规则；
    - admin：可管理自己下级链上的员工与下级管理员（admin 可从属于 admin），
      但只能操作下级链内的 employee / admin，不能操作链外或更高级别账号。
    """
    operator_id = operator.get("sub", "")
    if operator_id == target_user_id:
        return
    operator_role = await get_db_role(db, operator_id)
    if operator_role != "admin":
        await check_in_my_chain(db, operator, target_user_id)
        return
    result = await db.execute(
        select(SysUser.role_type, SysUser.parent_id).where(SysUser.id == target_user_id)
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="目标用户不存在")
    target_role, parent_id = row[0] or "", row[1]
    if target_role not in ("employee", "admin"):
        raise HTTPException(status_code=403, detail="无权操作该账号")
    visited = {target_user_id}
    cur = parent_id
    while cur and cur not in visited:
        if cur == operator_id:
            return
        visited.add(cur)
        r = await db.execute(select(SysUser.parent_id).where(SysUser.id == cur))
        rr = r.first()
        cur = rr[0] if rr else None
    raise HTTPException(status_code=403, detail="该用户不在您名下，无权操作")


async def get_user_list(
    db: AsyncSession,
    page_no: int = 1,
    page_size: int = 200,
    operator_id: str | None = None,
    operator_role: str | None = None,
) -> dict:
    """按操作者角色过滤可见用户并在 SQL 层完成计数 + 分页。

    - superadmin：全部用户；
    - operateadmin / admin：本人 + 名下所有下级（递归 CTE 作为子查询）；
    - employee：仅自己。
    """
    page_no = max(1, page_no)
    page_size = max(1, page_size)

    conditions = []
    if operator_role == "superadmin":
        pass
    elif operator_role in ("operateadmin", "admin"):
        if not operator_id:
            return {"records": [], "total": 0}
        subtree = _subtree_cte(operator_id)
        conditions.append(SysUser.id.in_(select(subtree.c.id)))
    elif operator_role == "employee":
        if not operator_id:
            return {"records": [], "total": 0}
        conditions.append(SysUser.id == operator_id)
    else:
        return {"records": [], "total": 0}

    count_stmt = select(func.count()).select_from(SysUser)
    if conditions:
        count_stmt = count_stmt.where(*conditions)
    total = (await db.execute(count_stmt)).scalar() or 0

    stmt = (
        select(SysUser)
        .order_by(SysUser.create_time.desc(), SysUser.id.desc())
        .offset((page_no - 1) * page_size)
        .limit(page_size)
    )
    if conditions:
        stmt = stmt.where(*conditions)
    records = (await db.execute(stmt)).scalars().all()

    return {
        "records": [
            {
                "id": u.id, "username": u.username, "realname": u.realname,
                "status": u.status,
                "roleType": u.role_type,
                "parentId": u.parent_id,
                "relTenantIds": str(u.tenant_id) if u.tenant_id else None,
                "createTime": u.create_time.isoformat() if u.create_time else None,
                "pwdUpdateTime": u.pwd_update_time.isoformat() if u.pwd_update_time else None,
            }
            for u in records
        ],
        "total": total,
    }


async def check_employee_limit(
    db: AsyncSession, admin_id: str, exclude_user_id: str | None = None
) -> None:
    """校验某管理员名下员工数量是否已达上限（MAX_EMPLOYEES_PER_ADMIN，默认 5）"""
    conds = [SysUser.parent_id == admin_id, SysUser.role_type == "employee"]
    if exclude_user_id:
        conds.append(SysUser.id != exclude_user_id)
    count_result = await db.execute(select(func.count()).select_from(SysUser).where(*conds))
    count = count_result.scalar_one() or 0
    if count >= settings.max_employees_per_admin:
        raise ValueError(
            f"该管理员名下员工账号已达上限（{settings.max_employees_per_admin} 个），无法继续创建"
        )


async def add_user(db: AsyncSession, data: dict) -> dict:
    result = await db.execute(select(SysUser).where(SysUser.username == data["username"]))
    if result.scalar_one_or_none():
        raise ValueError(f"账号名 {data['username']} 已存在")

    role_type = data.get("roleType") or "employee"
    if role_type not in ROLE_LEVEL:
        raise ValueError("非法角色类型")

    parent_id = data.get("parentId") or None
    try:
        parent_id = await validate_user_parent(db, None, role_type, parent_id)
    except Exception as e:
        msg = getattr(e, "detail", None) or str(e)
        raise ValueError(msg)

    tenant_id = data.get("tenantId")
    if role_type == "employee":
        # 员工必须挂在管理员名下，受每管理员员工数上限限制，租户跟随管理员
        p_result = await db.execute(select(SysUser).where(SysUser.id == parent_id))
        parent = p_result.scalar_one_or_none()
        await check_employee_limit(db, parent_id)
        tenant_id = parent.tenant_id if parent else tenant_id

    uid = str(uuid.uuid4()).replace("-", "")[:32]
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    pwd = data.get("password", "123456")
    strength_err = check_password_strength(pwd)
    if strength_err:
        raise ValueError(strength_err)
    user = SysUser(
        id=uid,
        username=data["username"],
        password=hash_password(pwd),
        realname=data.get("realname", ""),
        status=1,
        pwd_update_time=now,
        parent_id=parent_id,
        tenant_id=tenant_id,
        role_type=role_type,
    )
    db.add(user)
    await db.commit()
    return {"id": uid}


async def edit_user(db: AsyncSession, user_id: str, data: dict) -> None:
    result = await db.execute(select(SysUser).where(SysUser.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise ValueError("用户不存在")
    if "realname" in data and data["realname"] is not None:
        user.realname = data["realname"]
    if "password" in data and data["password"]:
        strength_err = check_password_strength(data["password"])
        if strength_err:
            raise ValueError(strength_err)
        user.password = hash_password(data["password"])
        user.pwd_update_time = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    await db.commit()


async def delete_user(db: AsyncSession, user_id: str) -> None:
    result = await db.execute(select(SysUser).where(SysUser.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise ValueError("用户不存在")
    await db.delete(user)
    await db.commit()


async def reset_user_password(db: AsyncSession, user_id: str, new_password: str) -> None:
    """管理员重置任意用户密码（无需旧密码）"""
    result = await db.execute(select(SysUser).where(SysUser.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise ValueError("用户不存在")
    user.password = hash_password(new_password)
    user.pwd_update_time = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    await db.commit()


async def find_user_id_by_username(db: AsyncSession, username: str) -> str | None:
    result = await db.execute(select(SysUser.id).where(SysUser.username == username))
    row = result.first()
    return row[0] if row else None
