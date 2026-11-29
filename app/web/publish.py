"""记一笔的页面。表单只展开当前笔记类型。草稿和驳回可以回到这张表单再改。"""

from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from fastapi import Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.catalog import TAGS
from app.domain import NOTE_TYPE_NAMES, NOTE_TYPES, UNSORTED_SLUG, note_requires_portrait_auth
from app.errors import ApiError
from app.models import Media, Note, NoteTag, Subject, SubjectExample, Tag, User
from app.services.publishing import (
    auto_title,
    create_note,
    default_tag_slugs,
    ensure_note_editable,
    find_topics,
    replace_tags,
    subject_by_slug,
    submit_note,
    update_note,
)
from app.services.storage import display_alt, preview_url_for, read_upload, resolve_storage_path, store_image
from app.web.templating import TEMPLATES

FIELD_INPUTS = {
    "spot": (
        ("arrival", "怎么到达", False),
        ("time_window", "时间窗口", False),
        ("focal_length", "焦段", False),
        ("exposure", "曝光", False),
        ("common_failures", "常见失败", False),
    ),
    "pre": (
        ("tickets_permits", "预约与许可", False),
        ("transport_arrival", "交通", False),
        ("season_window", "季节窗口", False),
        ("gear_advice", "器材", False),
        ("safety_tips", "安全", False),
        ("common_failures", "常见失败", False),
    ),
    "post": (
        ("white_balance_exposure", "白平衡与曝光", True),
        ("crop_advice", "裁切", False),
        ("material_color", "材质与色彩", False),
        ("common_failures", "常见失败", False),
    ),
    "lighting": (
        ("key_light", "主光", True),
        ("fill_light", "辅光", False),
        ("rim_light", "轮廓光", False),
        ("ambient_light", "环境光", False),
        ("common_failures", "常见失败", False),
    ),
    "posing": (
        ("body_orientation", "身体朝向", True),
        ("contact_points", "接触点", True),
        ("light_relationship", "和光线的关系", True),
        ("common_failures", "常见失败", False),
    ),
}


def _checked_slug(form_value: str | None, query_subject: str | None) -> str:
    return (form_value or query_subject or "").strip()


async def _examples(session: AsyncSession, subject_id) -> list[SubjectExample]:
    rows = await session.execute(
        select(SubjectExample).where(SubjectExample.subject_id == subject_id).order_by(SubjectExample.sort_order)
    )
    return list(rows.scalars())


async def _note_tag_slugs(session: AsyncSession, note_id: UUID) -> list[str]:
    rows = await session.execute(
        select(Tag.slug).join(NoteTag, NoteTag.tag_id == Tag.id).where(NoteTag.note_id == note_id)
    )
    return [str(slug) for slug in rows.scalars()]


async def _existing_photo(session: AsyncSession, note: Note) -> dict | None:
    media = (
        await session.execute(
            select(Media)
            .where(Media.note_id == note.id, Media.role == "photo")
            .order_by(Media.created_at, Media.id)
        )
    ).scalars().first()
    if media is None:
        return None
    return {
        "preview_url": preview_url_for(media.storage_key),
        "alt": display_alt(media.storage_key, media.alt, note.title),
        "width": media.width,
        "height": media.height,
    }


async def _save_photo(session: AsyncSession, note: Note, user: User, subject_id: UUID, stored) -> Path | None:
    """挂上新图。已有成片时改第一张的存储键，返回被换掉的旧文件，失败时先留着。"""
    existing = (
        await session.execute(
            select(Media)
            .where(Media.note_id == note.id, Media.role == "photo")
            .order_by(Media.created_at, Media.id)
        )
    ).scalars().first()
    alt = (note.title or "上传的图片").strip()
    if existing is None:
        session.add(
            Media(
                storage_key=stored.storage_key,
                mime=stored.mime,
                byte_size=stored.byte_size,
                width=stored.width,
                height=stored.height,
                role="photo",
                alt=alt,
                note_id=note.id,
                subject_id=subject_id,
                created_by=user.id,
            )
        )
        await session.flush()
        return None
    previous = resolve_storage_path(existing.storage_key)
    existing.storage_key = stored.storage_key
    existing.mime = stored.mime
    existing.byte_size = stored.byte_size
    existing.width = stored.width
    existing.height = stored.height
    existing.alt = alt
    existing.subject_id = subject_id
    await session.flush()
    if previous == stored.path:
        return None
    return previous


async def render_publish(
    request: Request,
    user: User,
    session: AsyncSession,
    *,
    subject_slug: str = "",
    note_type: str = "finished",
    error: str | None = None,
    body: str = "",
    status_code: int = 200,
    note_id: UUID | None = None,
    fields: dict | None = None,
    portrait_auth: bool = False,
    example_id: str = "",
    selected_tags: set[str] | None = None,
):
    subject = await subject_by_slug(session, subject_slug) if subject_slug else None
    if subject is not None and subject.slug == UNSORTED_SLUG:
        subject_for_tags = subject
    else:
        subject_for_tags = subject if subject is not None and subject.slug != "" else None
    if subject is not None and subject.slug != UNSORTED_SLUG:
        topics = [subject]
    else:
        topics = []
    examples = await _examples(session, subject.id) if subject is not None and subject.slug != UNSORTED_SLUG else []
    needs_auth = True
    if subject is not None and subject.slug != UNSORTED_SLUG:
        needs_auth = note_requires_portrait_auth(note_type, subject.primary_channel)
    tag_slugs = default_tag_slugs(subject_for_tags) if subject_for_tags is not None else ()
    existing_photo = None
    note_status = ""
    if note_id is not None:
        editing = await session.get(Note, note_id)
        if editing is not None:
            note_status = editing.status
            existing_photo = await _existing_photo(session, editing)
    return TEMPLATES.TemplateResponse(
        request,
        "publish.html",
        {
            "current_user": user,
            "active": "publish",
            "channels": [],
            "topics": topics,
            "subject_slug": subject_slug,
            "subject": subject,
            "examples": examples,
            "note_type": note_type if note_type in NOTE_TYPES else "finished",
            "note_types": [(code, NOTE_TYPE_NAMES[code]) for code in NOTE_TYPES],
            "field_inputs": FIELD_INPUTS.get(note_type, ()),
            "needs_auth": needs_auth,
            "tags": [(slug, name) for _facet, slug, name in TAGS],
            "selected_tags": set(tag_slugs) if selected_tags is None else selected_tags,
            "error": error,
            "body": body,
            "fields": fields or {},
            "portrait_auth": portrait_auth,
            "example_id": example_id,
            "note_id": "" if note_id is None else str(note_id),
            "editing": note_id is not None,
            "note_status": note_status,
            "existing_photo": existing_photo,
            "unsorted_slug": UNSORTED_SLUG,
            "selected": subject_slug,
            "oob": False,
        },
        status_code=status_code,
    )


async def topic_picker(request: Request, session: AsyncSession, q: str, selected: str):
    topics = await find_topics(session, q, selected=selected or None)
    subject = await subject_by_slug(session, selected) if selected else None
    examples = []
    if subject is not None and subject.slug != UNSORTED_SLUG:
        examples = await _examples(session, subject.id)
    return TEMPLATES.TemplateResponse(
        request,
        "partials/topic_picker.html",
        {
            "topics": topics,
            "selected": selected,
            "examples": examples,
            "unsorted_slug": UNSORTED_SLUG,
            "oob": True,
        },
    )


async def publish_fields(request: Request, session: AsyncSession, note_type: str, subject_slug: str):
    if note_type not in NOTE_TYPES:
        note_type = "finished"
    subject = await subject_by_slug(session, subject_slug) if subject_slug else None
    needs_auth = True
    if subject is not None and subject.slug != UNSORTED_SLUG:
        needs_auth = note_requires_portrait_auth(note_type, subject.primary_channel)
    return TEMPLATES.TemplateResponse(
        request,
        "partials/publish_fields.html",
        {
            "note_type": note_type,
            "field_inputs": FIELD_INPUTS.get(note_type, ()),
            "needs_auth": needs_auth,
            "body": "",
            "fields": {},
            "portrait_auth": False,
        },
    )


async def render_edit(request: Request, user: User, session: AsyncSession, note_id: UUID):
    note = await session.get(Note, note_id)
    if note is None:
        raise ApiError(404, "NOT_FOUND", "笔记不存在")
    if note.author_id != user.id:
        raise ApiError(403, "FORBIDDEN", "只能修改自己的笔记")
    ensure_note_editable(note)
    subject = await session.get(Subject, note.subject_id)
    return await render_publish(
        request,
        user,
        session,
        subject_slug=subject.slug if subject is not None else "",
        note_type=note.type,
        body=note.body or "",
        note_id=note.id,
        fields=dict(note.fields or {}),
        portrait_auth=bool(note.portrait_auth_accepted),
        example_id="" if note.example_id is None else str(note.example_id),
        selected_tags=set(await _note_tag_slugs(session, note.id)),
    )


async def accept_publish(
    request: Request,
    user: User,
    session: AsyncSession,
    note_id: UUID | None = None,
):
    form = await request.form()
    subject_slug = str(form.get("subject_slug") or "")
    note_type = str(form.get("type") or "finished")
    body = str(form.get("body") or "")
    action = str(form.get("action") or "submit")
    portrait_auth = form.get("portrait_auth") in {"on", "true", "1"}
    title = str(form.get("title") or "")
    example_raw = str(form.get("example_id") or "")
    fields = {}
    for key, _label, _required in FIELD_INPUTS.get(note_type, ()):
        value = str(form.get(f"field_{key}") or "").strip()
        if value:
            fields[key] = value
    raw_tags = [str(item) for item in (form.getlist("tags") if hasattr(form, "getlist") else [])]
    stored_path: Path | None = None
    previous_path: Path | None = None
    keep_file = False
    try:
        subject = await subject_by_slug(session, subject_slug)
        if subject is None:
            raise ApiError(422, "UNPROCESSABLE", "请选择题材，或选待归类")
        example_id = UUID(example_raw) if example_raw else None
        if note_id is None:
            note = await create_note(
                session,
                user,
                subject_id=subject.id,
                note_type=note_type,
                title=title,
                body=body,
                fields=fields,
                portrait_auth_accepted=portrait_auth,
                example_id=example_id,
            )
        else:
            note = await update_note(
                session,
                user,
                note_id,
                subject_id=subject.id,
                note_type=note_type,
                title=title,
                body=body,
                fields=fields,
                portrait_auth_accepted=portrait_auth,
            )
            note.example_id = example_id
            if not title.strip():
                note.title = auto_title(subject, note.type, note.body)
            if action == "draft" and note.status == "rejected":
                note.status = "draft"
                note.updated_at = datetime.now(timezone.utc)
        upload = form.get("image")
        if upload is not None and getattr(upload, "filename", ""):
            stored = store_image(await read_upload(upload))
            stored_path = stored.path
            previous_path = await _save_photo(session, note, user, subject.id, stored)
        tag_values = raw_tags or list(default_tag_slugs(subject))
        await replace_tags(session, note, tag_values)
        if action == "draft":
            response = RedirectResponse("/me?notice=draft", status_code=303)
        else:
            await submit_note(session, user, note.id)
            response = RedirectResponse("/me?notice=pending", status_code=303)
        keep_file = True
        if previous_path is not None and previous_path != stored_path:
            previous_path.unlink(missing_ok=True)
        return response
    except ApiError as exc:
        await session.rollback()
        # 回滚会过期同一会话里的登录用户。模板读 role 之前先刷新，避免同步渲染时再查库。
        await session.refresh(user)
        if exc.status_code in {403, 404, 409}:
            raise
        return await render_publish(
            request,
            user,
            session,
            subject_slug=subject_slug,
            note_type=note_type,
            error=exc.message,
            body=body,
            status_code=exc.status_code,
            note_id=note_id,
            fields=fields,
            portrait_auth=portrait_auth,
            example_id=example_raw,
            selected_tags=set(raw_tags) if raw_tags else None,
        )
    finally:
        if not keep_file and stored_path is not None:
            stored_path.unlink(missing_ok=True)
