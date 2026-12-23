"""用户表"""
import datetime
from sqlalchemy import String, Integer, DateTime, func
from sqlalchemy.orm import Mapped, mapped_column
from ..database import Base


class SysUser(Base):
    __tablename__ = "sys_user"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="用户ID")
    username: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, comment="账号名")
    password: Mapped[str] = mapped_column(String(255), nullable=False, comment="密码(bcrypt)")
    realname: Mapped[str | None] = mapped_column(String(100), comment="姓名")
    status: Mapped[int] = mapped_column(Integer, default=1, comment="状态 1=正常 0=禁用")
    role_type: Mapped[str] = mapped_column(String(20), default="employee", comment="角色: superadmin/operateadmin/admin/employee")
    parent_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="直属上级账号ID（按角色层级约束）")
    tenant_id: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="所属租户ID")
    pwd_update_time: Mapped[datetime.datetime | None] = mapped_column(
        DateTime, nullable=True, comment="密码最后修改时间"
    )
    create_time: Mapped[datetime.datetime] = mapped_column(
        DateTime, server_default=func.now(), comment="创建时间"
    )
