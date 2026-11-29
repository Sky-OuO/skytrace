import os
import re
from pathlib import Path
from uuid import UUID

from app.models import Subject
from app.services.storage import display_alt, is_sample_image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

MEDIA_KEYS = {"preview_url", "alt", "width", "height", "sample"}

AUTHOR = {"email": "author@skytrace.local", "password": "author-demo-pass"}
REVIEWER = {"email": "reviewer@skytrace.local", "password": "reviewer-demo-pass"}


def _block(html: str, pattern: str, needle: str) -> str:
    for match in re.finditer(pattern, html):
        if needle in match.group(0):
            return match.group(0)
    return ""


def _png() -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (12, 16), (90, 140, 180)).save(buffer, format="PNG")
    return buffer.getvalue()


async def test_publish_form_is_short_and_preselects_topic(client):
    await client.post("/login", data={**AUTHOR, "next": "/publish?subject=window-light-portrait"})
    page = await client.get("/publish?subject=window-light-portrait")
    assert page.status_code == 200
    assert "一句拍摄说明" in page.text
    assert "窗边人像" in page.text
    assert 'value="window-light-portrait"' in page.text
    assert "待归类" in page.text
    assert "私房" not in page.text
    picker = await client.get("/partials/topic-picker", params={"q": "西餐厅"})
    assert "窗边人像" in picker.text


async def test_author_submits_and_reviewer_approves_into_feed(client, engine):
    await client.post("/api/v1/auth/login", json=AUTHOR)
    page = await client.post(
        "/publish",
        data={
            "subject_slug": "window-light-portrait",
            "type": "finished",
            "body": "阴天侧窗，人侧坐，近处暖灯关掉。",
            "portrait_auth": "on",
            "action": "submit",
        },
        files={"image": ("shot.png", _png(), "image/png")},
        follow_redirects=False,
    )
    assert page.status_code == 303, page.text
    assert page.headers["location"].startswith("/me")
    me = await client.get("/me?notice=pending")
    assert "待审" in me.text
    assert "阴天侧窗，人侧坐" in me.text
    mine = _block(me.text, r"<li>[\s\S]*?</li>", "阴天侧窗，人侧坐")
    assert "/media/uploads/" in mine
    assert "示例图" not in mine
    feed = (await client.get("/api/v1/feed", params={"channel": "portrait"})).json()
    assert all("阴天侧窗，人侧坐" not in item["title"] + item["tip"] for item in feed["items"])

    await client.post("/api/v1/auth/logout")
    await client.post("/api/v1/auth/login", json=REVIEWER)
    queue = await client.get("/review")
    review_card = _block(queue.text, r'<article class="review-card"[\s\S]*?</article>', "阴天侧窗，人侧坐")
    assert "/media/uploads/" in review_card
    assert "示例图" not in review_card
    tickets = (await client.get("/api/v1/review/tickets")).json()
    mine = next(item for item in tickets["items"] if "阴天侧窗，人侧坐" in item["note"]["title"])
    decision = await client.post(
        f"/api/v1/review/tickets/{mine['id']}/decide",
        json={"decision": "approved"},
    )
    assert decision.status_code == 200, decision.text
    await client.post("/api/v1/auth/logout")
    visible = (await client.get("/api/v1/subjects/window-light-portrait/notes", params={"type": "finished"})).json()
    assert any("阴天侧窗，人侧坐" in item["title"] for item in visible["items"])
    home = await client.get("/")
    assert "阴天侧窗，人侧坐" in home.text
    card = _block(home.text, r'<a class="card"[\s\S]*?</a>', "阴天侧窗，人侧坐")
    assert "/media/uploads/" in card
    assert "示例图" not in card
    assert 'class="sample-flag">示例图' in home.text
    topic = await client.get("/s/window-light-portrait")
    article = _block(topic.text, r"<article[\s\S]*?</article>", "阴天侧窗，人侧坐")
    assert "/media/uploads/" in article
    assert "示例图" not in article
    assert 'class="sample-flag pad">示例图' in topic.text


async def test_unsorted_cannot_be_approved_until_reassigned(client, engine):
    await client.post("/api/v1/auth/login", json=AUTHOR)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        subject = (await session.execute(select(Subject).where(Subject.slug == "unsorted"))).scalar_one()
        subject_id = subject.id
    created = await client.post(
        "/api/v1/notes",
        json={
            "subject_id": str(subject_id),
            "type": "finished",
            "body": "还不知道挂哪一页。",
            "portrait_auth_accepted": True,
        },
    )
    assert created.status_code == 200, created.text
    note_id = created.json()["id"]
    await client.post(
        "/api/v1/media",
        data={"note_id": note_id, "role": "photo"},
        files={"file": ("x.png", _png(), "image/png")},
    )
    submitted = await client.post(f"/api/v1/notes/{note_id}/submit")
    assert submitted.status_code == 200
    await client.post("/api/v1/auth/logout")
    await client.post("/api/v1/auth/login", json=REVIEWER)
    tickets = (await client.get("/api/v1/review/tickets")).json()
    ticket = next(item for item in tickets["items"] if item["note"]["id"] == note_id)
    blocked = await client.post(f"/api/v1/review/tickets/{ticket['id']}/decide", json={"decision": "approved"})
    assert blocked.status_code == 422
    async with factory() as session:
        target = (await session.execute(select(Subject).where(Subject.slug == "sea-of-clouds-sunrise"))).scalar_one()
        target_id = target.id
    moved = await client.post(
        f"/api/v1/review/tickets/{ticket['id']}/decide",
        json={"decision": "approved", "subject_id": str(target_id)},
    )
    assert moved.status_code == 200, moved.text
    listed = (await client.get("/api/v1/subjects/sea-of-clouds-sunrise/notes", params={"type": "finished"})).json()
    assert any(item["id"] == note_id for item in listed["items"])
    assert UUID(note_id)


async def _reject_text(client, needle: str) -> None:
    """收掉测试留下的待审，避免占满首页前六张、把示例图挤出去。"""
    await client.post("/api/v1/auth/logout")
    await client.post("/api/v1/auth/login", json=REVIEWER)
    tickets = (await client.get("/api/v1/review/tickets", params={"pageSize": 50})).json()
    for item in tickets["items"]:
        note = item["note"]
        if needle in note["title"] or needle in (note["body"] or ""):
            decision = await client.post(
                f"/api/v1/review/tickets/{item['id']}/decide",
                json={"decision": "rejected", "reason": "测试收尾"},
            )
            assert decision.status_code == 200, decision.text
    await client.post("/api/v1/auth/logout")


def _upload_names() -> set[str]:
    root = Path(os.environ["MEDIA_ROOT"]) / "uploads"
    if not root.is_dir():
        return set()
    return {path.name for path in root.iterdir() if path.is_file()}


def test_display_alt_keeps_sample_wording():
    assert display_alt("uploads/abc.png", "窗边，示例图", "标题") == "窗边，示例图"
    assert display_alt("seed/window/0.png", "窗边，示例图", "标题") == "窗边，示例图"
    assert display_alt("uploads/abc.png", "  ", "标题") == "标题"
    assert is_sample_image("seed/window/0.png") is True
    assert is_sample_image("uploads/abc.png") is False


def test_publish_script_follows_redirects_without_a_status_branch():
    source = Path(__file__).resolve().parents[1].joinpath("app/web/static/site.js").read_text(encoding="utf-8")
    publish = source.split("function bindPublish", 1)[1].split("function bindReview", 1)[0]
    assert "status < 400" not in publish
    assert "redirect:" not in publish
    review = source.split("function bindReview", 1)[1]
    assert 'redirect: "manual"' in review


async def test_failed_html_publish_unlinks_the_upload(client):
    await client.post("/api/v1/auth/login", json=AUTHOR)
    before = _upload_names()
    failed = await client.post(
        "/publish",
        data={
            "subject_slug": "window-light-portrait",
            "type": "finished",
            "body": "有图但没勾授权-清理",
            "action": "submit",
        },
        files={"image": ("shot.png", _png(), "image/png")},
        follow_redirects=False,
    )
    assert failed.status_code == 422
    assert "肖像授权" in failed.text
    assert _upload_names() == before
    me = await client.get("/me")
    assert "有图但没勾授权-清理" not in me.text

    saved = await client.post(
        "/publish",
        data={
            "subject_slug": "window-light-portrait",
            "type": "finished",
            "body": "授权过了这张要留下",
            "portrait_auth": "on",
            "action": "submit",
        },
        files={"image": ("shot.png", _png(), "image/png")},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"].startswith("/me")
    me = await client.get("/me")
    item = _block(me.text, r"<li>[\s\S]*?</li>", "授权过了这张要留下")
    assert "/media/uploads/" in item
    assert "待审期间不能改" in item
    assert "继续编辑" not in item
    match = re.search(r"/media/(uploads/[0-9a-f]+\.png)", item)
    assert match
    assert (Path(os.environ["MEDIA_ROOT"]) / match.group(1)).is_file()
    await _reject_text(client, "授权过了这张要留下")


async def test_draft_and_rejected_notes_can_be_edited_in_html(client):
    await client.post("/api/v1/auth/login", json=AUTHOR)
    sentence = "草稿窗光先留着再改"
    drafted = await client.post(
        "/publish",
        data={
            "subject_slug": "window-light-portrait",
            "type": "finished",
            "body": sentence,
            "portrait_auth": "on",
            "action": "draft",
        },
        files={"image": ("shot.png", _png(), "image/png")},
        follow_redirects=False,
    )
    assert drafted.status_code == 303
    assert "notice=draft" in drafted.headers["location"]
    me = await client.get("/me?notice=draft")
    item = _block(me.text, r"<li>[\s\S]*?</li>", sentence)
    assert "继续编辑" in item
    assert "草稿不会公开" in me.text
    match = re.search(r'href="(/publish/[^"]+)"', item)
    assert match
    edit_path = match.group(1)
    kept = re.search(r"/media/(uploads/[0-9a-f]+\.png)", item)
    assert kept
    kept_file = Path(os.environ["MEDIA_ROOT"]) / kept.group(1)
    assert kept_file.is_file()

    form = await client.get(edit_path)
    assert form.status_code == 200
    assert "这是草稿" in form.text
    assert sentence in form.text
    assert f'action="{edit_path}"' in form.text
    assert "data-has-image" in form.text
    assert kept.group(1) in form.text

    before = _upload_names()
    rejected_save = await client.post(
        edit_path,
        data={
            "subject_slug": "window-light-portrait",
            "type": "finished",
            "body": "",
            "portrait_auth": "on",
            "action": "submit",
        },
        files={"image": ("next.png", _png(), "image/png")},
        follow_redirects=False,
    )
    assert rejected_save.status_code == 422
    assert "拍摄说明" in rejected_save.text
    assert _upload_names() == before
    assert kept_file.is_file()
    still = await client.get(edit_path)
    assert sentence in still.text
    assert kept.group(1) in still.text

    revised = "草稿窗光改成侧坐再交"
    submitted = await client.post(
        edit_path,
        data={
            "subject_slug": "window-light-portrait",
            "type": "finished",
            "body": revised,
            "portrait_auth": "on",
            "action": "submit",
        },
        follow_redirects=False,
    )
    assert submitted.status_code == 303
    assert "notice=pending" in submitted.headers["location"]
    locked = await client.get(edit_path)
    assert locked.status_code == 409
    assert "待审笔记不能修改" in locked.text

    await client.post("/api/v1/auth/logout")
    await client.post("/api/v1/auth/login", json=REVIEWER)
    queue = (await client.get("/api/v1/review/tickets", params={"pageSize": 50})).json()
    ticket = next(item for item in queue["items"] if revised in item["note"]["title"] or revised in (item["note"]["body"] or ""))
    decision = await client.post(
        f"/api/v1/review/tickets/{ticket['id']}/decide",
        json={"decision": "rejected", "reason": "再具体一点"},
    )
    assert decision.status_code == 200

    await client.post("/api/v1/auth/logout")
    await client.post("/api/v1/auth/login", json=AUTHOR)
    me = await client.get("/me")
    item = _block(me.text, r"<li>[\s\S]*?</li>", revised)
    assert "修改后再提交" in item
    form = await client.get(edit_path)
    assert form.status_code == 200
    assert "按驳回意见改完" in form.text
    assert revised in form.text
    foreign = await client.post("/api/v1/auth/logout")
    assert foreign.status_code == 200
    await client.post("/api/v1/auth/login", json=REVIEWER)
    hidden = await client.get(edit_path)
    assert hidden.status_code == 403

    await client.post("/api/v1/auth/logout")
    await client.post("/api/v1/auth/login", json=AUTHOR)
    held = await client.post(
        edit_path,
        data={
            "subject_slug": "window-light-portrait",
            "type": "finished",
            "body": revised,
            "portrait_auth": "on",
            "action": "draft",
        },
        follow_redirects=False,
    )
    assert held.status_code == 303
    assert "notice=draft" in held.headers["location"]
    mine = (await client.get("/api/v1/me/notes", params={"pageSize": 50})).json()
    row = next(item for item in mine["items"] if item["id"] == edit_path.rsplit("/", 1)[-1])
    assert row["status"] == "draft"
    again = await client.post(
        edit_path,
        data={
            "subject_slug": "window-light-portrait",
            "type": "finished",
            "body": revised + "。补一句窗距。",
            "portrait_auth": "on",
            "action": "submit",
        },
        follow_redirects=False,
    )
    assert again.status_code == 303
    assert "notice=pending" in again.headers["location"]
    await _reject_text(client, "补一句窗距")


async def test_pending_notes_are_frozen_and_media_shape_matches(client):
    await client.post("/api/v1/auth/login", json=AUTHOR)
    subject = (await client.get("/api/v1/subjects/window-light-portrait")).json()
    created = await client.post(
        "/api/v1/notes",
        json={
            "subject_id": subject["id"],
            "type": "finished",
            "body": "形状和冻结用的这一句",
            "portrait_auth_accepted": True,
        },
    )
    assert created.status_code == 200, created.text
    note = created.json()
    note_id = note["id"]
    assert note["media"] == []
    drafted = await client.patch(f"/api/v1/notes/{note_id}", json={"body": "草稿阶段可以改"})
    assert drafted.status_code == 200, drafted.text
    assert drafted.json()["media"] == []
    assert drafted.json()["status"] == "draft"

    before = _upload_names()
    uploaded = await client.post(
        "/api/v1/media",
        data={"note_id": note_id, "role": "photo", "alt": "窗边，示例图"},
        files={"file": ("x.png", _png(), "image/png")},
    )
    assert uploaded.status_code == 200, uploaded.text
    assert _upload_names() - before
    mine = (await client.get("/api/v1/me/notes", params={"pageSize": 50})).json()
    item = next(row for row in mine["items"] if row["id"] == note_id)
    preview = item["media"][0]
    assert set(preview) == MEDIA_KEYS
    assert preview["sample"] is False
    assert preview["alt"] == "窗边，示例图"
    assert preview["preview_url"] == uploaded.json()["preview_url"]

    submitted = await client.post(f"/api/v1/notes/{note_id}/submit")
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"] == "pending_review"
    assert submitted.json()["media"][0] == preview

    before = _upload_names()
    blocked = await client.patch(f"/api/v1/notes/{note_id}", json={"body": "待审偷偷改"})
    assert blocked.status_code == 409
    assert blocked.json()["error"]["message"] == "待审笔记不能修改"
    extra = await client.post(
        "/api/v1/media",
        data={"note_id": note_id, "role": "photo"},
        files={"file": ("y.png", _png(), "image/png")},
    )
    assert extra.status_code == 409
    assert extra.json()["error"]["message"] == "待审笔记不能修改"
    assert _upload_names() == before

    await client.post("/api/v1/auth/logout")
    await client.post("/api/v1/auth/login", json=REVIEWER)
    queue = (await client.get("/api/v1/review/tickets", params={"pageSize": 50})).json()
    ticket = next(row for row in queue["items"] if row["note"]["id"] == note_id)
    assert ticket["note"]["media"][0] == preview
    rejected = await client.post(
        f"/api/v1/review/tickets/{ticket['id']}/decide",
        json={"decision": "rejected", "reason": "补一句"},
    )
    assert rejected.status_code == 200

    await client.post("/api/v1/auth/logout")
    await client.post("/api/v1/auth/login", json=AUTHOR)
    edited = await client.patch(f"/api/v1/notes/{note_id}", json={"body": "驳回后可以改"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["status"] == "rejected"
    assert edited.json()["media"][0] == preview
    resubmitted = await client.post(f"/api/v1/notes/{note_id}/submit")
    assert resubmitted.status_code == 200
    assert resubmitted.json()["status"] == "pending_review"
    assert resubmitted.json()["media"][0] == preview

    await client.post("/api/v1/auth/logout")
    await client.post("/api/v1/auth/login", json=REVIEWER)
    queue = (await client.get("/api/v1/review/tickets", params={"pageSize": 50})).json()
    ticket = next(row for row in queue["items"] if row["note"]["id"] == note_id)
    approved = await client.post(
        f"/api/v1/review/tickets/{ticket['id']}/decide",
        json={"decision": "approved"},
    )
    assert approved.status_code == 200, approved.text

    await client.post("/api/v1/auth/logout")
    await client.post("/api/v1/auth/login", json=AUTHOR)
    frozen = await client.patch(f"/api/v1/notes/{note_id}", json={"body": "过审后改"})
    assert frozen.status_code == 409
    assert frozen.json()["error"]["message"] == "已过审笔记不能直接修改"
    before = _upload_names()
    media = await client.post(
        "/api/v1/media",
        data={"note_id": note_id},
        files={"file": ("z.png", _png(), "image/png")},
    )
    assert media.status_code == 409
    assert _upload_names() == before
