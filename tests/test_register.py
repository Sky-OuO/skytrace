"""注册作者：网页和 API 共用会话 Cookie，不能自封审核员。"""

import io
import re

from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import User

AUTHOR = {"email": "author@skytrace.local", "password": "author-demo-pass"}
REVIEWER = {"email": "reviewer@skytrace.local", "password": "reviewer-demo-pass"}
CAPTION = "新注册作者上传的这一张侧窗说明"


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (12, 16), (90, 140, 180)).save(buffer, format="PNG")
    return buffer.getvalue()


def _block(html: str, pattern: str, needle: str) -> str:
    for match in re.finditer(pattern, html):
        if needle in match.group(0):
            return match.group(0)
    return ""


async def _stored_user(engine, email: str) -> User:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        user = (await session.execute(select(User).where(User.email == email))).scalar_one()
        await session.refresh(user)
        return user


async def test_login_page_links_to_register(client):
    page = await client.get("/login", params={"next": "/publish"})
    assert page.status_code == 200
    assert "没有注册" not in page.text
    assert "不开放注册" not in page.text
    assert "只接受预置" not in page.text
    assert 'href="/register?next=/publish"' in page.text
    closed = await client.get("/")
    assert "不开放注册" not in closed.text
    unsafe = await client.get("/login", params={"next": "https://evil.example/phish"})
    assert "evil.example" not in unsafe.text


async def test_logged_out_publish_goes_to_login_with_next(client):
    publish = await client.get("/publish", follow_redirects=False)
    assert publish.status_code == 303
    assert publish.headers["location"] == "/login?next=/publish"
    home = await client.get("/")
    topic = await client.get("/s/window-light-portrait")
    search = await client.get("/search", params={"q": "西餐厅"})
    assert home.status_code == topic.status_code == search.status_code == 200
    assert "窗边人像" in search.text


async def test_api_register_then_logout_then_login(client, engine):
    email = "New.Author@Example.com"
    password = "register-pass-1"
    created = await client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": password,
            "display_name": "新作者",
            "role": "reviewer",
            "is_superuser": True,
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["display_name"] == "新作者"
    assert body["role"] == "author"
    assert "password" not in body
    assert set(body) == {"id", "display_name", "role"}
    token = created.cookies["skytrace_session"]
    assert token and "." not in token
    me = await client.get("/api/v1/auth/me")
    assert me.status_code == 200
    assert me.json()["role"] == "author"
    assert (await client.get("/review")).status_code == 403

    stored = await _stored_user(engine, "new.author@example.com")
    assert stored.role == "author"
    assert stored.is_superuser is False
    assert stored.hashed_password != password
    assert stored.hashed_password.startswith("$argon2")

    logged_out = await client.post("/api/v1/auth/logout")
    assert logged_out.status_code == 200
    assert (await client.get("/api/v1/auth/me")).status_code == 401

    logged_in = await client.post(
        "/api/v1/auth/login",
        json={"email": "NEW.AUTHOR@example.com", "password": password},
    )
    assert logged_in.status_code == 200, logged_in.text
    assert logged_in.json()["display_name"] == "新作者"
    assert logged_in.cookies["skytrace_session"]
    assert (await client.get("/api/v1/auth/me")).json()["role"] == "author"


async def test_html_register_signs_in_and_can_log_in_again(client):
    email = "html.author@example.com"
    password = "html-pass-12"
    created = await client.post(
        "/register",
        data={
            "email": "Html.Author@Example.com",
            "password": password,
            "display_name": "网页作者",
            "role": "reviewer",
            "next": "/publish",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    assert created.headers["location"] == "/publish"
    assert created.cookies["skytrace_session"]
    publish = await client.get("/publish")
    assert publish.status_code == 200
    assert "一句拍摄说明" in publish.text
    me = await client.get("/api/v1/auth/me")
    assert me.json()["display_name"] == "网页作者"
    assert me.json()["role"] == "author"

    await client.post("/logout")
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    again = await client.post(
        "/login",
        data={"email": email, "password": password, "next": "/me"},
        follow_redirects=True,
    )
    assert again.status_code == 200
    assert "网页作者" in again.text
    assert (await client.get("/api/v1/auth/me")).json()["role"] == "author"

    unsafe = await client.post(
        "/register",
        data={
            "email": "redirect-check@example.com",
            "password": "redirect-pass-1",
            "display_name": "跳转",
            "next": "https://evil.example/phish",
        },
        follow_redirects=False,
    )
    assert unsafe.status_code == 303
    assert unsafe.headers["location"] == "/"


async def test_duplicate_email_and_short_password_are_chinese_errors(client):
    payload = {"email": "dup@example.com", "password": "duplicate-1", "display_name": "甲"}
    first = await client.post("/api/v1/auth/register", json=payload)
    assert first.status_code == 200, first.text
    await client.post("/api/v1/auth/logout")

    second = await client.post(
        "/api/v1/auth/register",
        json={**payload, "email": "Dup@Example.com", "display_name": "乙"},
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "CONFLICT"
    assert second.json()["error"]["message"] == "这个邮箱已经注册"
    assert (await client.get("/api/v1/auth/me")).status_code == 401

    preset = await client.post(
        "/api/v1/auth/register",
        json={"email": "Author@Skytrace.local", "password": "another-pass-1", "display_name": "冒充"},
    )
    assert preset.status_code == 409
    assert "已经注册" in preset.json()["error"]["message"]

    short = await client.post(
        "/api/v1/auth/register",
        json={"email": "short@example.com", "password": "1234567", "display_name": "短"},
    )
    assert short.status_code == 400
    assert short.json()["error"]["message"] == "密码至少 8 位"
    assert (await client.get("/api/v1/auth/me")).status_code == 401

    form = await client.post(
        "/register",
        data={"email": "dup@example.com", "password": "duplicate-1", "display_name": "丙", "next": "/me"},
    )
    assert form.status_code == 409
    assert "这个邮箱已经注册" in form.text
    assert "注册" in form.text

    short_form = await client.post(
        "/register",
        data={"email": "short2@example.com", "password": "abc", "display_name": "短"},
    )
    assert short_form.status_code == 400
    assert "密码至少 8 位" in short_form.text
    assert "short2@example.com" in short_form.text


async def test_demo_accounts_still_log_in(client):
    for account, role, name in (
        (AUTHOR, "author", "演示作者"),
        (REVIEWER, "reviewer", "演示审核员"),
    ):
        await client.post("/api/v1/auth/logout")
        logged_in = await client.post("/api/v1/auth/login", json=account)
        assert logged_in.status_code == 200, logged_in.text
        assert logged_in.json()["role"] == role
        assert logged_in.json()["display_name"] == name
        assert logged_in.cookies["skytrace_session"]
    await client.post("/api/v1/auth/logout")


async def test_new_author_note_stays_pending_until_reviewer_approves(client):
    email = "publisher@example.com"
    password = "publish-pass-1"
    created = await client.post(
        "/register",
        data={"email": email, "password": password, "display_name": "投稿人", "next": "/publish"},
        follow_redirects=False,
    )
    assert created.status_code == 303
    assert created.headers["location"] == "/publish"

    submitted = await client.post(
        "/publish",
        data={
            "subject_slug": "window-light-portrait",
            "type": "finished",
            "body": CAPTION,
            "portrait_auth": "on",
            "action": "submit",
        },
        files={"image": ("shot.png", _png(), "image/png")},
        follow_redirects=False,
    )
    assert submitted.status_code == 303, submitted.text
    assert submitted.headers["location"].startswith("/me")
    mine = await client.get("/me?notice=pending")
    assert "待审" in mine.text
    assert CAPTION in mine.text
    mine_item = _block(mine.text, r"<li>[\s\S]*?</li>", CAPTION)
    assert "/media/uploads/" in mine_item
    assert "示例图" not in mine_item

    home = await client.get("/")
    topic = await client.get("/s/window-light-portrait")
    found = await client.get("/search", params={"q": CAPTION})
    missed = (await client.get("/api/v1/search", params={"q": CAPTION})).json()
    assert CAPTION not in home.text
    assert CAPTION not in topic.text
    assert missed["topics"] == [] and missed["works"] == [] and missed["items"] == []
    results = found.text.split('id="search-live"', 1)[1]
    assert "没有找到" in results
    assert CAPTION not in results

    await client.post("/logout")
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    reviewer = await client.post(
        "/login",
        data={**REVIEWER, "next": "/review"},
        follow_redirects=True,
    )
    assert reviewer.status_code == 200
    assert "审核台" in reviewer.text
    assert CAPTION in reviewer.text
    review_card = _block(reviewer.text, r'<article class="review-card"[\s\S]*?</article>', CAPTION)
    assert "/media/uploads/" in review_card
    assert "示例图" not in review_card
    tickets = (await client.get("/api/v1/review/tickets")).json()
    ticket = next(item for item in tickets["items"] if CAPTION in item["note"]["title"])
    decision = await client.post(
        f"/api/v1/review/tickets/{ticket['id']}/decide",
        json={"decision": "approved"},
    )
    assert decision.status_code == 200, decision.text

    await client.post("/logout")
    author = await client.post("/login", data={"email": email, "password": password, "next": "/"})
    assert author.status_code == 303
    assert (await client.get("/api/v1/auth/me")).json()["display_name"] == "投稿人"

    home = await client.get("/")
    card = _block(home.text, r'<a class="card"[\s\S]*?</a>', CAPTION)
    assert card
    assert "/media/uploads/" in card
    assert "示例图" not in card
    assert 'class="sample-flag">示例图' in home.text
    image_src = re.search(r'src="([^"]+)"', card).group(1)
    image = await client.get(image_src)
    assert image.status_code == 200
    assert image.headers["content-type"].startswith("image/")

    topic = await client.get("/s/window-light-portrait")
    article = _block(topic.text, r"<article[\s\S]*?</article>", CAPTION)
    assert article
    assert image_src in article
    assert "示例图" not in article
    assert 'class="sample-flag pad">示例图' in topic.text
    visible = (await client.get("/api/v1/subjects/window-light-portrait/notes", params={"type": "finished"})).json()
    assert any(CAPTION in item["title"] for item in visible["items"])
