"""注册作者。网页和 API 共用校验与入库，角色固定为 author。"""

import re

from fastapi_users.password import PasswordHelper
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 256
DISPLAY_NAME_MAX_LENGTH = 100
EMAIL_MAX_LENGTH = 320

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_password_helper = PasswordHelper()


class RegistrationError(Exception):
    def __init__(self, message: str, *, status_code: int = 400, code: str = "VALIDATION_ERROR") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def normalize_email(value: str) -> str:
    return value.strip().lower()


def _check(email: str, password: str, display_name: str) -> tuple[str, str, str]:
    email = normalize_email(email)
    display_name = display_name.strip()
    if not email:
        raise RegistrationError("请填写邮箱")
    if len(email) > EMAIL_MAX_LENGTH or not _EMAIL.fullmatch(email):
        raise RegistrationError("邮箱格式不正确")
    if not password:
        raise RegistrationError("请填写密码")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise RegistrationError("密码至少 8 位")
    if len(password) > PASSWORD_MAX_LENGTH:
        raise RegistrationError("密码过长")
    if not display_name:
        raise RegistrationError("请填写显示名")
    if len(display_name) > DISPLAY_NAME_MAX_LENGTH:
        raise RegistrationError("显示名请控制在 100 字以内")
    return email, password, display_name


async def register_author(session: AsyncSession, email: str, password: str, display_name: str) -> User:
    """创建作者并写入密码哈希。调用方负责签发和登录相同的会话。"""
    email, password, display_name = _check(email, password, display_name)
    existing = await session.execute(select(User).where(func.lower(User.email) == email))
    if existing.scalar_one_or_none() is not None:
        raise RegistrationError("这个邮箱已经注册", status_code=409, code="CONFLICT")
    user = User(
        email=email,
        hashed_password=_password_helper.hash(password),
        display_name=display_name,
        role="author",
        is_active=True,
        is_verified=False,
        is_superuser=False,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise RegistrationError("这个邮箱已经注册", status_code=409, code="CONFLICT") from exc
    return user
