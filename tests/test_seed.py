import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from app.domain import GUIDE_KEYS, UNSORTED_SLUG, SubjectGuide
from app.models import Media, Note, NoteTag, ReviewTicket, Subject, SubjectExample, SubjectTag, User
from app.seed import seed

ROOT = Path(__file__).resolve().parents[1]


def test_seed_file_has_no_forbidden_word_and_window_examples_are_not_topics():
    raw = json.loads((ROOT / "seeds" / "subjects.json").read_text(encoding="utf-8"))
    blob = json.dumps(raw, ensure_ascii=False)
    assert "私房" not in blob
    assert "思想开源" not in blob
    slugs = {item["slug"] for item in raw}
    assert "cafe-window" not in slugs
    assert UNSORTED_SLUG not in slugs
    assert 30 <= len(raw) <= 50
    assert len(raw) == 37
    window = next(item for item in raw if item["slug"] == "window-light-portrait")
    example_names = {item["name"] for item in window["examples"]}
    assert {"咖啡馆窗边", "西餐厅靠窗座", "火车/高铁车窗"} <= example_names
    assert "高铁窗边" in window["aliases"]
    clouds = next(item for item in raw if item["slug"] == "sea-of-clouds-sunrise")
    assert "黄山" in {item["name"] for item in clouds["examples"]}
    for name in example_names:
        assert name not in {item["name"] for item in raw}
    for item in raw:
        guide = SubjectGuide.model_validate(item["guide"])
        for key in GUIDE_KEYS:
            lines = getattr(guide, key)
            assert 2 <= len(lines) <= 4


async def test_seed_is_idempotent_and_hides_unsorted(engine):
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def counts():
        async with factory() as session:
            subjects = await session.scalar(select(func.count()).select_from(Subject))
            examples = await session.scalar(select(func.count()).select_from(SubjectExample))
            window = (
                await session.execute(select(Subject).where(Subject.slug == "window-light-portrait"))
            ).scalar_one()
            return subjects, examples, list(window.aliases)

    before = await counts()
    await seed(prune=True)
    after = await counts()
    assert before[0] == after[0]
    assert before[1] == after[1]
    assert "咖啡馆窗边" in after[2]
    async with factory() as session:
        unsorted = (
            await session.execute(select(Subject).where(Subject.slug == UNSORTED_SLUG))
        ).scalar_one()
        assert unsorted.guide is None
        listed = (
            await session.execute(select(SubjectExample).where(SubjectExample.name == "西餐厅靠窗座"))
        ).scalar_one()
        owner = await session.get(Subject, listed.subject_id)
        assert owner.slug == "window-light-portrait"
        assert "人像笔记须声明展示授权" in (owner.notices or [])


def test_prune_help_skips_subjects_that_still_have_user_notes():
    completed = subprocess.run(
        [sys.executable, "-m", "app.seed", "--help"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    text = completed.stdout
    assert "用户投稿" in text
    assert "跳过" in text
    assert "笔记和图片都保留" in text
    assert "示例笔记" in text


async def test_demo_bootstrap_does_not_prune(monkeypatch):
    seen: dict = {}

    async def fake_seed(*args, **kwargs):
        seen["kwargs"] = kwargs

    monkeypatch.setattr("app.seed.seed", fake_seed)
    from app.demo import _bootstrap

    await _bootstrap()
    assert seen["kwargs"].get("prune", False) is False


async def _purge_slug(factory, slug: str) -> None:
    async with factory() as session:
        subject = (await session.execute(select(Subject).where(Subject.slug == slug))).scalar_one_or_none()
        if subject is None:
            return
        note_ids = list((await session.execute(select(Note.id).where(Note.subject_id == subject.id))).scalars())
        media_filter = [Media.subject_id == subject.id]
        if note_ids:
            media_filter.append(Media.note_id.in_(note_ids))
        media_ids = list((await session.execute(select(Media.id).where(or_(*media_filter)))).scalars())
        if media_ids:
            await session.execute(update(Subject).where(Subject.cover_media_id.in_(media_ids)).values(cover_media_id=None))
        if note_ids:
            await session.execute(delete(ReviewTicket).where(ReviewTicket.note_id.in_(note_ids)))
            await session.execute(delete(NoteTag).where(NoteTag.note_id.in_(note_ids)))
        if media_ids:
            await session.execute(delete(Media).where(Media.id.in_(media_ids)))
        if note_ids:
            await session.execute(delete(Note).where(Note.id.in_(note_ids)))
        await session.execute(delete(SubjectExample).where(SubjectExample.subject_id == subject.id))
        await session.execute(delete(SubjectTag).where(SubjectTag.subject_id == subject.id))
        await session.delete(subject)
        await session.commit()


async def _purge_note_title(factory, title: str) -> None:
    async with factory() as session:
        note_ids = list((await session.execute(select(Note.id).where(Note.title == title))).scalars())
        if not note_ids:
            return
        media_ids = list((await session.execute(select(Media.id).where(Media.note_id.in_(note_ids)))).scalars())
        await session.execute(delete(ReviewTicket).where(ReviewTicket.note_id.in_(note_ids)))
        await session.execute(delete(NoteTag).where(NoteTag.note_id.in_(note_ids)))
        if media_ids:
            await session.execute(update(Subject).where(Subject.cover_media_id.in_(media_ids)).values(cover_media_id=None))
            await session.execute(delete(Media).where(Media.id.in_(media_ids)))
        await session.execute(delete(Note).where(Note.id.in_(note_ids)))
        await session.commit()


async def test_prune_keeps_notes_on_removed_slugs_and_drops_empty_ones(engine):
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    kept = "zz-removed-kept"
    empty = "zz-removed-empty"
    try:
        async with factory() as session:
            author = (await session.execute(select(User).where(User.email == "author@skytrace.local"))).scalar_one()
            kept_subject = Subject(
                slug=kept,
                name="已撤下但仍有笔记",
                type="scene",
                primary_channel="portrait",
                condition_axes=[],
                aliases=[],
                notices=[],
                pending_verify=[],
                created_by=author.id,
            )
            empty_subject = Subject(
                slug=empty,
                name="已撤下且没有笔记",
                type="scene",
                primary_channel="landscape",
                condition_axes=[],
                aliases=[],
                notices=[],
                pending_verify=[],
                created_by=author.id,
            )
            session.add(kept_subject)
            session.add(empty_subject)
            await session.flush()
            note = Note(
                author_id=author.id,
                subject_id=kept_subject.id,
                type="finished",
                title="撤下题材上的用户笔记",
                body="这张要留下来",
                fields={},
                status="approved",
                portrait_auth_accepted=True,
                published_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
            )
            session.add(note)
            await session.flush()
            media = Media(
                storage_key="uploads/retired-kept.png",
                mime="image/png",
                byte_size=4,
                width=12,
                height=16,
                role="photo",
                alt="撤下题材上的用户笔记",
                note_id=note.id,
                subject_id=kept_subject.id,
                created_by=author.id,
            )
            session.add(media)
            await session.commit()
            note_id = note.id
            media_id = media.id
            kept_id = kept_subject.id
        await seed(prune=True)
        async with factory() as session:
            assert await session.get(Subject, kept_id) is not None
            assert await session.get(Note, note_id) is not None
            assert await session.get(Media, media_id) is not None
            gone = (await session.execute(select(Subject).where(Subject.slug == empty))).scalar_one_or_none()
            assert gone is None
    finally:
        await _purge_slug(factory, kept)
        await _purge_slug(factory, empty)


async def test_prune_drops_seed_only_subjects_and_does_not_rewrite_user_slugs(engine):
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    seed_only = "zz-seed-only"
    kept = "zz-user-kept"
    try:
        async with factory() as session:
            author = (await session.execute(select(User).where(User.email == "author@skytrace.local"))).scalar_one()
            byline = (await session.execute(select(User).where(User.email == "linxia@skytrace.local"))).scalar_one()
            seed_subject = Subject(
                slug=seed_only,
                name="只剩示例笔记",
                type="scene",
                primary_channel="landscape",
                condition_axes=[],
                aliases=[],
                notices=[],
                pending_verify=[],
                created_by=byline.id,
            )
            kept_subject = Subject(
                slug=kept,
                name="撤下但仍有用户投稿",
                type="scene",
                primary_channel="portrait",
                condition_axes=[],
                aliases=[],
                notices=[],
                pending_verify=[],
                created_by=author.id,
            )
            session.add(seed_subject)
            session.add(kept_subject)
            await session.flush()
            seed_note = Note(
                author_id=byline.id,
                subject_id=seed_subject.id,
                type="finished",
                title="示例成片应随题材清掉",
                body="这是种子笔记",
                fields={},
                status="approved",
                portrait_auth_accepted=False,
                published_at=datetime(2020, 3, 1, tzinfo=timezone.utc),
            )
            user_note = Note(
                author_id=author.id,
                subject_id=kept_subject.id,
                type="finished",
                title="撤下题材上的用户笔记不能被示例图盖掉",
                body="这张要留下来",
                fields={},
                status="approved",
                portrait_auth_accepted=True,
                published_at=datetime(2020, 3, 2, tzinfo=timezone.utc),
            )
            session.add(seed_note)
            session.add(user_note)
            await session.flush()
            user_media = Media(
                storage_key="uploads/zz-user-kept.png",
                mime="image/png",
                byte_size=4,
                width=12,
                height=16,
                role="photo",
                alt="撤下题材上的用户笔记不能被示例图盖掉",
                note_id=user_note.id,
                subject_id=kept_subject.id,
                created_by=author.id,
            )
            session.add(user_media)
            await session.commit()
            seed_subject_id = seed_subject.id
            kept_id = kept_subject.id
            user_note_id = user_note.id
            user_media_id = user_media.id
        await seed(prune=True)
        async with factory() as session:
            assert await session.get(Subject, seed_subject_id) is None
            assert await session.get(Subject, kept_id) is not None
            surviving = await session.get(Note, user_note_id)
            assert surviving is not None
            assert surviving.body == "这张要留下来"
            media = await session.get(Media, user_media_id)
            assert media is not None
            assert media.storage_key == "uploads/zz-user-kept.png"
            leaked = list(
                (await session.execute(select(Media).where(Media.storage_key.like("seed/zz-user-kept/%")))).scalars()
            )
            assert leaked == []
            window = (
                await session.execute(select(Media).where(Media.storage_key.like("seed/window-light-portrait/%")))
            ).scalars().first()
            assert window is not None
        assert not (Path(os.environ["MEDIA_ROOT"]) / "seed" / kept / "0.png").exists()
    finally:
        await _purge_slug(factory, seed_only)
        await _purge_slug(factory, kept)


async def test_notes_on_current_subjects_survive_demo_restart(engine):
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    title = "用户投稿请保留-窗边"
    try:
        async with factory() as session:
            author = (await session.execute(select(User).where(User.email == "author@skytrace.local"))).scalar_one()
            subject = (await session.execute(select(Subject).where(Subject.slug == "window-light-portrait"))).scalar_one()
            note = Note(
                author_id=author.id,
                subject_id=subject.id,
                type="finished",
                title=title,
                body="重启演示也不能丢掉",
                fields={},
                status="approved",
                portrait_auth_accepted=True,
                published_at=datetime(2020, 1, 2, tzinfo=timezone.utc),
            )
            session.add(note)
            await session.flush()
            media = Media(
                storage_key="uploads/keep-across-restart.png",
                mime="image/png",
                byte_size=4,
                width=12,
                height=16,
                role="photo",
                alt=title,
                note_id=note.id,
                subject_id=subject.id,
                created_by=author.id,
            )
            session.add(media)
            await session.commit()
            note_id = note.id
            media_id = media.id
        await seed(prune=False)
        async with factory() as session:
            assert await session.get(Note, note_id) is not None
            assert await session.get(Media, media_id) is not None
        await seed(prune=True)
        async with factory() as session:
            assert await session.get(Note, note_id) is not None
            surviving = await session.get(Media, media_id)
            assert surviving is not None
            assert surviving.storage_key == "uploads/keep-across-restart.png"
    finally:
        await _purge_note_title(factory, title)
