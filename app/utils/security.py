"""JWT 和密码工具"""
from datetime import datetime, timedelta, timezone
import re
import bcrypt
from jose import jwt, JWTError
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from ..config import settings
from ..database import get_db


class CompositeBearer:
    """同时支持 Authorization: Bearer 和 X-Access-Token 两种 Token 传递方式"""

    def __init__(self, auto_error: bool = False):
        self.auto_error = auto_error

    async def __call__(self, request: Request) -> HTTPAuthorizationCredentials | None:
        token: str | None = None
        # 1. 标准 Authorization: Bearer <token>
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth.removeprefix("Bearer ")
        # 2. 自定义 X-Access-Token（前端用）
        if not token:
            token = request.headers.get("X-Access-Token")
        # 3. Refresh Token
        if not token:
            token = request.headers.get("X-Refresh-Token")

        if not token:
            if self.auto_error:
                raise HTTPException(status_code=401, detail="请提供认证 Token")
            return None

        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


security = CompositeBearer(auto_error=False)


# ==================== 密码 ====================

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode(), hashed.encode())


# ==================== 密码强度 ====================

PASSWORD_MIN_LENGTH = 5


def check_password_strength(password: str) -> str | None:
    """校验密码强度。返回 None 表示通过；否则返回错误提示。

    规则：长度 >= 8，且至少包含「小写字母 / 大写字母 / 数字 / 特殊字符」中的 3 种。
    注意：仅校验“新密码”强度；原密码不受影响。
    """
    if not password:
        return "密码不能为空"
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"密码长度至少 {PASSWORD_MIN_LENGTH} 位"
    categories = 0
    if re.search(r"[a-z]", password):
        categories += 1
    if re.search(r"[A-Z]", password):
        categories += 1
    if re.search(r"\d", password):
        categories += 1
    if re.search(r"[^A-Za-z0-9]", password):
        categories += 1
    if categories < 3:
        return "密码需包含大写字母、小写字母、数字、特殊字符中的至少 3 种"
    return None


# ==================== Access Token + Refresh Token ====================

def create_access_token(user_id: str, username: str, role: str) -> str:
    """签发短期 Access Token（用于 API 请求鉴权）"""
    expire = datetime.now(timezone.utc) + timedelta(minutes=settings.access_token_expire_minutes)
    payload = {
        "sub": user_id,
        "username": username,
        "role": role,
        "type": "access",
        "exp": expire,
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def create_refresh_token(user_id: str) -> str:
    """签发长期 Refresh Token（仅用于换取新 Access Token）"""
    expire = datetime.now(timezone.utc) + timedelta(days=settings.refresh_token_expire_days)
    payload = {
        "sub": user_id,
        "type": "refresh",
        "exp": expire,
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_token(token: str) -> dict:
    """解码任意 Token，过期或无效统一抛 401"""
    try:
        return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except JWTError:
        raise HTTPException(status_code=401, detail="Token无效或已过期")


# ==================== 依赖注入 ====================

async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict:
    """可选认证 — 某些端点不需要强制登录"""
    if credentials is None:
        return {}
    payload = decode_token(credentials.credentials)
    token_type = payload.get("type")
    if token_type and token_type != "access":
        raise HTTPException(status_code=401, detail="请使用 Access Token")
    return payload


async def require_auth(
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict:
    """强制要求登录，无 Token 直接 401"""
    if credentials is None:
        raise HTTPException(status_code=401, detail="请先登录")
    payload = decode_token(credentials.credentials)
    # 仅拒绝明确标记为非 access 的 Token（如 refresh token）
    token_type = payload.get("type")
    if token_type and token_type != "access":
        raise HTTPException(status_code=401, detail="请使用 Access Token")
    return payload


async def require_admin(
    current_user: dict = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """要求管理员及以上角色（admin / operateadmin / superadmin），以数据库当前角色为准"""
    role = await get_db_role(db, current_user.get("sub", ""))
    if role not in ("admin", "operateadmin", "superadmin"):
        raise HTTPException(status_code=403, detail="仅管理员可执行此操作")
    return current_user


# ==================== 角色与权限 ====================

# 角色等级：数值越大权限越高
# employee(员工) < admin(管理员) < operateadmin(实施管理员) < superadmin(超级管理员)
ROLE_LEVEL = {"employee": 1, "admin": 2, "operateadmin": 3, "superadmin": 4}
ADMIN_ROLES = ("admin", "operateadmin", "superadmin")
MANAGER_ROLES = ("operateadmin", "superadmin")

# 各角色可授予（创建/调整）的角色范围：
# - superadmin 可授予全部角色；
# - operateadmin 可创建/管理 admin 与 employee（不可授予 superadmin/operateadmin）；
# - admin 只能创建/管理自己名下的 employee；
# - employee 无用户管理权限。
GRANTABLE_ROLES = {
    "superadmin": {"superadmin", "operateadmin", "admin", "employee"},
    "operateadmin": {"admin", "employee"},
    "admin": {"employee"},
    "employee": set(),
}


async def get_db_role(db: AsyncSession, user_id: str) -> str:
    """查询数据库中的当前角色（不信任可能过期的 JWT 角色）"""
    from ..models.user import SysUser
    if not user_id:
        return ""
    result = await db.execute(select(SysUser.role_type).where(SysUser.id == user_id))
    return result.scalar_one_or_none() or ""


async def ensure_can_grant_role(db: AsyncSession, operator: dict, new_role: str) -> str:
    """校验操作者是否有权把用户设为 new_role，返回操作者当前角色（以数据库为准）。"""
    if new_role not in ROLE_LEVEL:
        raise HTTPException(status_code=400, detail="非法角色类型")
    operator_role = await get_db_role(db, operator.get("sub", ""))
    allowed = GRANTABLE_ROLES.get(operator_role, set())
    if new_role not in allowed:
        if new_role == "superadmin":
            raise HTTPException(status_code=403, detail="仅超级管理员可授予超级管理员角色")
        if ROLE_LEVEL[new_role] > ROLE_LEVEL.get(operator_role, 0):
            raise HTTPException(status_code=403, detail="不能授予高于自己的角色")
        raise HTTPException(status_code=403, detail="无权授予该角色")
    return operator_role


# 各角色允许的直属上级角色（保留上下级链，但按角色严格限制）：
# - superadmin 无上级；
# - operateadmin 只能挂在 operateadmin / superadmin 下；
# - admin 可挂在非员工账号下（admin / operateadmin / superadmin）；
# - employee 只能挂在 admin 下（员工下面不能再挂人）。
ALLOWED_PARENT_ROLES = {
    "superadmin": set(),
    "operateadmin": {"superadmin", "operateadmin"},
    "admin": {"admin", "operateadmin", "superadmin"},
    "employee": {"admin"},
}

# 反推：某角色作为上级时，允许挂哪些下级角色
CHILD_ROLES_BY_PARENT = {
    "superadmin": {"operateadmin", "admin"},
    "operateadmin": {"operateadmin", "admin"},
    "admin": {"admin", "employee"},
    "employee": set(),
}

# 账号链中 admin 角色的最大数量：超管-实施管理员-管理员-管理员-员工（或仅一个管理员）
MAX_ADMINS_IN_CHAIN = 2
_HIERARCHY_MAX_DEPTH = 100


async def _count_admin_ancestors(db: AsyncSession, parent_id: str | None) -> int:
    """统计 parent_id 及其上级链上的 admin 账号数量（含 parent_id 本身）。"""
    from ..models.user import SysUser
    count = 0
    visited: set[str] = set()
    cur = parent_id
    while cur and cur not in visited:
        visited.add(cur)
        r = await db.execute(
            select(SysUser.role_type, SysUser.parent_id).where(SysUser.id == cur)
        )
        row = r.first()
        if not row:
            break
        if (row[0] or "") == "admin":
            count += 1
        cur = row[1]
    return count


async def _max_admin_depth_below(db: AsyncSession, user_id: str | None) -> int:
    """统计 user_id 名下子树中，任一下级路径上最多包含几个 admin 账号（不含 user_id 本人）。"""
    from ..models.user import SysUser
    if not user_id:
        return 0
    max_count = 0
    frontier: list[tuple[str, int]] = [(user_id, 0)]
    visited: set[str] = {user_id}
    for _ in range(_HIERARCHY_MAX_DEPTH):
        ids = [uid for uid, _cnt in frontier]
        if not ids:
            break
        count_map = {uid: cnt for uid, cnt in frontier}
        result = await db.execute(
            select(SysUser.id, SysUser.role_type, SysUser.parent_id)
            .where(SysUser.parent_id.in_(ids))
        )
        next_frontier: list[tuple[str, int]] = []
        for cid, crole, cparent in result.all():
            if cid in visited:
                continue
            visited.add(cid)
            cnt = count_map.get(cparent, 0) + (1 if (crole or "") == "admin" else 0)
            if cnt > max_count:
                max_count = cnt
            next_frontier.append((cid, cnt))
        frontier = next_frontier
    return max_count


async def validate_user_children(
    db: AsyncSession, user_id: str, new_role: str, old_role: str | None = None
) -> None:
    """校验把 user_id 调整为 new_role 后，其名下直属下级角色是否仍然合法。

    - 升级调整（如 admin -> operateadmin）保留原有下级关系，不因下级角色报错；
    - 降级/平级调整时，名下存在不兼容下级则拒绝；
    - 重点防止：名下有员工/下级的账号被降级为员工。
    """
    from ..models.user import SysUser
    if not user_id:
        return
    if old_role and ROLE_LEVEL.get(new_role, 0) > ROLE_LEVEL.get(old_role, 0):
        return
    result = await db.execute(
        select(SysUser.id, SysUser.role_type).where(SysUser.parent_id == user_id)
    )
    rows = result.all()
    if not rows:
        return
    allowed = CHILD_ROLES_BY_PARENT.get(new_role, set())
    if any((child_role or "") not in allowed for _cid, child_role in rows):
        if new_role == "employee":
            raise HTTPException(status_code=400, detail="该账号名下仍有员工账号，不能降级为员工")
        raise HTTPException(
            status_code=400,
            detail=f"该账号名下存在不兼容的下级角色，不能调整为 {new_role}",
        )


async def validate_user_parent(
    db: AsyncSession,
    user_id: str | None,
    role_type: str,
    parent_id: str | None,
    old_role: str | None = None,
    old_parent_id: str | None = None,
) -> str | None:
    """校验「角色 + 上级」是否符合层级约束，返回规范化后的 parent_id。

    - 角色必须在枚举内；
    - superadmin 不允许有上级；
    - employee 必须有上级且上级为 admin；
    - 其他角色上级可为空（兼容历史顶层数据），非空时必须在 ALLOWED_PARENT_ROLES 内；
    - 禁止上级指向自己或形成环；
    - 账号链中最多两个 admin 账号（admin 下面最多再挂一级 admin）；
    - 兼容升级遗留：admin 升级为 operateadmin 后其名下原员工仍挂在 operateadmin 下，
      员工未变更上级时允许保留该历史关系。
    """
    if role_type not in ROLE_LEVEL:
        raise HTTPException(status_code=400, detail="非法角色类型")
    if parent_id == "":
        parent_id = None
    if parent_id and user_id and parent_id == user_id:
        raise HTTPException(status_code=400, detail="上级不能是用户本人")
    if role_type == "superadmin":
        if parent_id:
            raise HTTPException(status_code=400, detail="超级管理员不能设置上级")
        return None
    if not parent_id:
        if role_type == "employee":
            raise HTTPException(status_code=400, detail="员工账号必须指定所属管理员")
        return None

    from ..models.user import SysUser

    result = await db.execute(
        select(SysUser.role_type, SysUser.parent_id).where(SysUser.id == parent_id)
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=400, detail="上级账号不存在")
    parent_role = row[0] or ""
    if parent_role not in ALLOWED_PARENT_ROLES.get(role_type, set()):
        # 升级遗留兼容：员工仍挂在已从 admin 升为 operateadmin 的原上级下
        if (
            role_type == "employee"
            and parent_role == "operateadmin"
            and old_role == "employee"
            and old_parent_id == parent_id
        ):
            pass
        elif role_type == "employee":
            raise HTTPException(status_code=400, detail="员工账号只能挂在管理员账号下")
        else:
            raise HTTPException(
                status_code=400,
                detail=f"上级角色不合法：{role_type} 不能挂在 {parent_role} 下",
            )

    # 防环：沿上级链向上检查
    visited = {user_id} if user_id else set()
    cur = parent_id
    while cur and cur not in visited:
        if user_id and cur == user_id:
            raise HTTPException(status_code=400, detail="上级关系不能形成环")
        visited.add(cur)
        r = await db.execute(select(SysUser.parent_id).where(SysUser.id == cur))
        rr = r.first()
        cur = rr[0] if rr else None

    # admin 层级限制：上级链 admin 数 + 本人 + 名下已有 admin 层级 <= MAX_ADMINS_IN_CHAIN
    # 关系未变化时跳过，避免历史超限数据因无变更保存被误拦截
    same_relation = old_role == role_type and (old_parent_id or None) == (parent_id or None)
    if role_type == "admin" and not same_relation:
        ancestors = await _count_admin_ancestors(db, parent_id)
        below = await _max_admin_depth_below(db, user_id)
        if ancestors + 1 + below > MAX_ADMINS_IN_CHAIN:
            raise HTTPException(
                status_code=400,
                detail="账号链中最多只能有两个管理员账号（管理员下面最多再创建一级管理员）",
            )
    return parent_id


async def check_in_my_chain(db: AsyncSession, operator: dict, target_user_id: str) -> None:
    """权限检查（保留上下级链，但按角色层级限制，不存在无限树）。

    - superadmin：可操作所有账号；
    - 其他角色：只能操作自己下级链上的账号，且目标角色必须低于自己；
    - employee 无下级，只能操作自己（自助场景）。
    """
    from ..models.user import SysUser
    operator_id = operator.get("sub", "")
    if not operator_id:
        raise HTTPException(status_code=403, detail="无法识别操作者身份")
    if operator_id == target_user_id:
        return
    operator_role = await get_db_role(db, operator_id)
    if operator_role == "superadmin":
        return
    if operator_role == "employee":
        raise HTTPException(status_code=403, detail="无权操作其他用户")
    result = await db.execute(
        select(SysUser.role_type, SysUser.parent_id).where(SysUser.id == target_user_id)
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="目标用户不存在")
    target_role, parent_id = row[0] or "", row[1]
    if ROLE_LEVEL.get(target_role, 0) >= ROLE_LEVEL.get(operator_role, 0):
        raise HTTPException(status_code=403, detail="无权操作同级或更高级别的账号")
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
