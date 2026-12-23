"""用户管理服务 — 角色层级：superadmin -> operateadmin -> admin -> employee"""
import uuid
import datetime
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from ..config import settings
from ..models.user import SysUser
from ..utils.security import hash_password, check_password_strength, ROLE_LEVEL, validate_user_parent


def _collect_subtree_ids(id_parent_pairs, root_id: str) -> set[str]:
    """从 (id, parent_id) 序列中收集 root_id 及其所有后代 ID（带防环）。"""
    if not root_id:
        return set()
    children: dict[str, list[str]] = {}
    for uid, pid in id_parent_pairs:
        if pid:
            children.setdefault(pid, []).append(uid)
    ids: set[str] = set()
    stack = [root_id]
    while stack:
        cur = stack.pop()
        if not cur or cur in ids:
            continue
        ids.add(cur)
        stack.extend(children.get(cur, []))
    return ids


async def get_subtree_ids(db: AsyncSession, root_id: str) -> set[str]:
    """查询 root_id 本人及其所有下级账号的 ID 集合（带防环）。"""
    if not root_id:
        return set()
    result = await db.execute(select(SysUser.id, SysUser.parent_id))
    return _collect_subtree_ids(result.all(), root_id)


async def get_user_list(
    db: AsyncSession,
    page_no: int = 1,
    page_size: int = 200,
    operator_id: str | None = None,
    operator_role: str | None = None,
) -> dict:
    """按操作者角色过滤可见用户（非超管只能看到自己及下级链）。

    - superadmin：全部用户；
    - operateadmin / admin：本人 + 名下所有下级；
    - employee：仅自己。
    """
    result = await db.execute(select(SysUser).order_by(SysUser.create_time.desc()))
    all_users = list(result.scalars().all())

    if operator_role == "superadmin":
        visible = all_users
    elif operator_role in ("operateadmin", "admin"):
        if not operator_id:
            return {"records": [], "total": 0}
        # 复用已加载的用户列表计算子树，避免额外一次全表查询
        subtree = _collect_subtree_ids(
            [(u.id, u.parent_id) for u in all_users], operator_id
        )
        visible = [u for u in all_users if u.id in subtree]
    elif operator_role == "employee":
        visible = [u for u in all_users if u.id == operator_id]
    else:
        return {"records": [], "total": 0}

    total = len(visible)
    start = (page_no - 1) * page_size
    records = visible[start: start + page_size]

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
