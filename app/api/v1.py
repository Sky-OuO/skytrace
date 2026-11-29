from typing import Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, File, Form, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi_users.authentication.strategy.db import DatabaseStrategy
from sqlalchemy import func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth.backend import apply_login_cookie, clear_login_cookie
from app.auth.deps import (
    credentials_for,
    get_database_strategy,
    get_optional_user,
    get_user_manager,
    require_reviewer,
    require_user,
)
from app.auth.manager import UserManager
from app.auth.registration import RegistrationError, register_author
from app.catalog import CHANNELS, CHANNEL_CODES, FACET_NAMES, FACETS
from app.config import get_settings
from app.db import get_session
from app.domain import NOTE_TYPES, UNSORTED_SLUG
from app.errors import ApiError
from app.models import Media, Note, Subject, Tag, User
from app.schemas import DecideIn, LoginIn, NoteWriteIn, RegisterIn
from app.services.storage import preview_url_for, read_upload, store_image
from app.services.feed import load_feed
from app.services.publishing import find_topics
from app.services.publishing import create_note as create_note_row
from app.services.publishing import decide_ticket as decide_ticket_row
from app.services.publishing import my_notes as list_my_notes
from app.services.publishing import (
    ensure_note_editable,
    pending_tickets,
    serialize_note,
    submit_note as submit_note_row,
    update_note as update_note_row,
)
from app.services.search import parse_query, search_all
from app.services.topics import notes_for_subject, public_subject

router = APIRouter()


class PageQuery:
    def __init__(
        self,
        page: int = Query(1, ge=1),
        page_size: int = Query(20, alias="pageSize", ge=1, le=50),
    ) -> None:
        self.page = page
        self.page_size = page_size


def envelope(items: list[Any], total: int, page: PageQuery) -> dict[str, Any]:
    return {
        "items": jsonable_encoder(items),
        "total": total,
        "page": page.page,
        "pageSize": page.page_size,
    }


def subject_payload(subject: Subject) -> dict[str, Any]:
    return {
        "id": subject.id,
        "slug": subject.slug,
        "name": subject.name,
        "type": subject.type,
        "primary_channel": subject.primary_channel,
        "condition_axes": list(subject.condition_axes or []),
        "geo_text": subject.geo_text,
        "safety_notes": subject.safety_notes,
        "tagline": subject.tagline,
        "aliases": list(subject.aliases or []),
        "guide": subject.guide,
        "notices": list(subject.notices or []),
        "pending_verify": list(subject.pending_verify or []),
        "guide_summary": subject.guide_summary,
        "cover_media_id": subject.cover_media_id,
        "created_at": subject.created_at,
    }


def user_payload(user: User) -> dict[str, Any]:
    return {"id": user.id, "display_name": user.display_name, "role": user.role}


@router.post("/auth/register", tags=["auth"])
async def register(
    body: RegisterIn,
    session: AsyncSession = Depends(get_session),
    strategy: DatabaseStrategy = Depends(get_database_strategy),
) -> JSONResponse:
    try:
        user = await register_author(session, body.email, body.password, body.display_name)
    except RegistrationError as exc:
        raise ApiError(exc.status_code, exc.code, exc.message) from exc
    token = await strategy.write_token(user)
    response = JSONResponse(jsonable_encoder(user_payload(user)))
    apply_login_cookie(response, token)
    return response


@router.post("/auth/login", tags=["auth"])
async def login(
    body: LoginIn,
    user_manager: UserManager = Depends(get_user_manager),
    strategy: DatabaseStrategy = Depends(get_database_strategy),
) -> JSONResponse:
    user = await user_manager.authenticate(credentials_for(body.email, body.password))
    if user is None or not user.is_active:
        raise ApiError(401, "UNAUTHENTICATED", "邮箱或密码不正确")
    token = await strategy.write_token(user)
    response = JSONResponse(jsonable_encoder(user_payload(user)))
    apply_login_cookie(response, token)
    return response


@router.post("/auth/logout", tags=["auth"], operation_id="api_logout")
async def logout_api(
    request: Request,
    user: User | None = Depends(get_optional_user),
    strategy: DatabaseStrategy = Depends(get_database_strategy),
) -> JSONResponse:
    token = request.cookies.get(get_settings().session_cookie_name)
    if user is not None and token:
        await strategy.destroy_token(token, user)
    response = JSONResponse({"ok": True})
    clear_login_cookie(response)
    return response


@router.get("/auth/me", tags=["auth"])
async def me(user: User = Depends(require_user)) -> dict[str, Any]:
    return jsonable_encoder(user_payload(user))


@router.get("/vocab", tags=["vocab"])
async def vocab(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    result = await session.execute(select(Tag).order_by(Tag.facet, Tag.slug))
    tags = list(result.scalars())
    return {
        "facets": [{"code": code, "name": name} for code, name in FACETS],
        "tags": [
            {"slug": tag.slug, "name": tag.name, "facet": tag.facet, "facet_name": FACET_NAMES.get(tag.facet, tag.facet)}
            for tag in tags
        ],
    }


@router.get("/channels", tags=["channels"])
async def channels(
    page: PageQuery = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    result = await session.execute(
        select(Subject.primary_channel, func.count())
        .where(Subject.slug != UNSORTED_SLUG)
        .group_by(Subject.primary_channel)
    )
    counts = {code: count for code, count in result.all()}
    items = [
        {"code": channel["code"], "name": channel["name"], "subject_count": int(counts.get(channel["code"], 0))}
        for channel in CHANNELS
    ]
    start = (page.page - 1) * page.page_size
    return envelope(items[start : start + page.page_size], len(items), page)


@router.get("/subjects", tags=["subjects"])
async def list_subjects(
    channel: str | None = None,
    page: PageQuery = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if channel is not None and channel not in CHANNEL_CODES:
        raise ApiError(400, "VALIDATION_ERROR", "未知频道")
    count_stmt = select(func.count()).select_from(Subject).where(Subject.slug != UNSORTED_SLUG)
    list_stmt = select(Subject).where(Subject.slug != UNSORTED_SLUG).order_by(Subject.slug)
    if channel is not None:
        count_stmt = count_stmt.where(Subject.primary_channel == channel)
        list_stmt = list_stmt.where(Subject.primary_channel == channel)
    total = (await session.execute(count_stmt)).scalar_one()
    rows = await session.execute(
        list_stmt.offset((page.page - 1) * page.page_size).limit(page.page_size)
    )
    return envelope([subject_payload(row) for row in rows.scalars()], total, page)


@router.get("/subjects/{slug}", tags=["subjects"])
async def get_subject(slug: str, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    result = await session.execute(select(Subject).where(Subject.slug == slug))
    subject = result.scalar_one_or_none()
    if subject is None or subject.slug == UNSORTED_SLUG:
        raise ApiError(404, "NOT_FOUND", "对象不存在")
    return jsonable_encoder(subject_payload(subject))


@router.get("/subjects/{slug}/notes", tags=["subjects"])
async def list_subject_notes(
    slug: str,
    type: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if type is not None and type not in NOTE_TYPES:
        raise ApiError(400, "VALIDATION_ERROR", "未知笔记类型")
    subject = await public_subject(session, slug)
    if subject is None:
        raise ApiError(404, "NOT_FOUND", "对象不存在")
    items = await notes_for_subject(session, subject.id, note_type=type)
    return jsonable_encoder({"items": items, "total": len(items)})


@router.post("/media", tags=["media"])
async def upload_media(
    file: UploadFile = File(...),
    role: str = Form("photo"),
    alt: str | None = Form(None),
    note_id: UUID | None = Form(None),
    user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if role not in {"cover", "annotation", "photo"}:
        raise ApiError(400, "VALIDATION_ERROR", "媒体角色不合法")
    if alt is not None and len(alt) > 500:
        raise ApiError(400, "VALIDATION_ERROR", "alt 过长")
    if note_id is not None:
        note = await session.get(Note, note_id)
        if note is None:
            raise ApiError(404, "NOT_FOUND", "笔记不存在")
        if note.author_id != user.id:
            raise ApiError(403, "FORBIDDEN", "只能给自己的笔记加图")
        ensure_note_editable(note)
    data = await read_upload(file)
    stored = store_image(data)
    media = Media(
        storage_key=stored.storage_key,
        mime=stored.mime,
        byte_size=stored.byte_size,
        width=stored.width,
        height=stored.height,
        role=role,
        alt=alt,
        note_id=note_id,
        created_by=user.id,
    )
    session.add(media)
    try:
        await session.flush()
    except Exception:
        stored.path.unlink(missing_ok=True)
        raise
    return {
        "id": str(media.id),
        "storage_key": media.storage_key,
        "preview_url": preview_url_for(media.storage_key),
        "mime": media.mime,
        "byte_size": media.byte_size,
        "width": media.width,
        "height": media.height,
        "role": media.role,
    }


@router.get("/notes/{note_id}", tags=["notes"])
async def get_note(note_id: UUID, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    note = await session.get(Note, note_id)
    if note is None or note.status != "approved":
        raise ApiError(404, "NOT_FOUND", "笔记不存在或尚未公开")
    author = await session.get(User, note.author_id)
    return jsonable_encoder(
        {
            "id": note.id,
            "subject_id": note.subject_id,
            "type": note.type,
            "title": note.title,
            "body": note.body,
            "fields": note.fields,
            "status": note.status,
            "published_at": note.published_at,
            "author": None
            if author is None
            else {"id": author.id, "display_name": author.display_name},
        }
    )


@router.post("/notes", tags=["notes"])
async def create_note(
    body: NoteWriteIn,
    user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    note = await create_note_row(
        session,
        user,
        subject_id=body.subject_id,
        note_type=body.type,
        title=body.title,
        body=body.body,
        fields=body.fields,
        portrait_auth_accepted=bool(body.portrait_auth_accepted),
    )
    return jsonable_encoder(await serialize_note(session, note, user))


@router.patch("/notes/{note_id}", tags=["notes"])
async def update_note(
    note_id: UUID,
    body: NoteWriteIn,
    user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    note = await update_note_row(
        session,
        user,
        note_id,
        subject_id=body.subject_id,
        note_type=body.type,
        title=body.title,
        body=body.body,
        fields=body.fields,
        portrait_auth_accepted=body.portrait_auth_accepted,
    )
    return jsonable_encoder(await serialize_note(session, note, user))


@router.post("/notes/{note_id}/submit", tags=["notes"])
async def submit_note(
    note_id: UUID,
    user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    note = await submit_note_row(session, user, note_id)
    return jsonable_encoder(await serialize_note(session, note, user))


@router.get("/me/notes", tags=["notes"])
async def my_notes(
    user: User = Depends(require_user),
    page: PageQuery = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    items = await list_my_notes(session, user)
    start = (page.page - 1) * page.page_size
    return envelope(items[start : start + page.page_size], len(items), page)


@router.get("/review/tickets", tags=["review"])
async def list_tickets(
    user: User = Depends(require_reviewer),
    page: PageQuery = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    del user
    items = await pending_tickets(session)
    start = (page.page - 1) * page.page_size
    return envelope(items[start : start + page.page_size], len(items), page)


@router.post("/review/tickets/{ticket_id}/decide", tags=["review"])
async def decide_ticket(
    ticket_id: UUID,
    body: DecideIn | None = Body(default=None),
    user: User = Depends(require_reviewer),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    decision = None if body is None else body.decision
    reason = None if body is None else body.reason
    subject_id = None if body is None else body.subject_id
    ticket = await decide_ticket_row(
        session,
        user,
        ticket_id,
        decision=decision,
        reason=reason,
        subject_id=subject_id,
    )
    return jsonable_encoder({"id": ticket.id, "status": ticket.status, "reason": ticket.reason})


@router.get("/feed", tags=["feed"])
async def feed(
    channel: str | None = None,
    cursor: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    page = await load_feed(session, channel=channel, cursor=cursor, limit=6)
    return jsonable_encoder({"items": page["items"], "nextCursor": page["next_cursor"]})


@router.get("/search", tags=["search"])
async def search(
    q: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return jsonable_encoder(await search_all(session, q or ""))


@router.post("/search/parse", tags=["search"])
async def parse_search(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    text = body.get("q") if isinstance(body, dict) else ""
    if not isinstance(text, str) or not text.strip():
        raise ApiError(422, "UNPROCESSABLE", "请提供要解析的搜索词")
    return parse_query(text)


@router.post("/publish/suggest", tags=["publish"])
async def suggest_publish(
    body: dict[str, Any] = Body(default={}),
    user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    del user
    text = " ".join(str(body.get(key) or "") for key in ("title", "text", "body", "q"))
    topics = await find_topics(session, text, limit=3)
    note_type = "finished"
    if any(word in text for word in ("灯光", "用光", "窗光", "主光")):
        note_type = "lighting"
    elif any(word in text for word in ("姿势", "侧坐", "身体")):
        note_type = "posing"
    elif any(word in text for word in ("后期", "白平衡")):
        note_type = "post"
    return {
        "topics": [{"slug": topic.slug, "name": topic.name} for topic in topics],
        "type": note_type,
        "note": "规则建议，只推荐题材和类型，不代写正文。",
    }
