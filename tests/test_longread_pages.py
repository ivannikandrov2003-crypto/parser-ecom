import asyncio
import json
import os
from datetime import datetime, timezone
from unittest import TestCase, skipUnless
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.ai.longread_generator import generate, verify_anchors
from app.ai.longread_schema import Article, obscene
from app.ai.longread_worker import process
from app.backend.main import app
from app.database import connect, connect_async

TITLE = "Магазин изменил тарифы доставки."
HEADINGS = ["Что меняется при заказе", "Как устроена доставка", "Что увидит покупатель"]
BODY = "\n\n".join(
    f"## {heading}\n\n" + ("Условия доставки зависят от адреса и выбранного магазина. " * 22) + "[S1]"
    for heading in HEADINGS
)
SOURCE = dict(id="S1", url="https://example.org/news", date="2026-01-01", name="Источник", excerpt=BODY, title=TITLE)


def response(post=TITLE):
    return json.dumps(dict(ecom_title=post, body=BODY, subheadings=HEADINGS), ensure_ascii=False)


class LongreadTests(TestCase):
    def test_generation_and_factcheck(self):
        client = Mock()
        client.complete.side_effect = [response(), "YES"]
        article = generate(client, TITLE, [SOURCE])
        self.assertEqual(article.subheadings, HEADINGS)
        self.assertEqual(client.complete.call_count, 2)
        self.assertEqual(article.references([SOURCE]), {1})
        with self.assertRaises(ValueError):
            article.references([])

    def test_structured_sections(self):
        client = Mock()
        paragraphs = [("Условия доставки зависят от адреса и выбранного магазина. " * 6).strip()] * 3
        data = {
            "ecom_title": "Другое название",
            "sections": [
                dict(heading=h, paragraphs=paragraphs, source_ids=["S1"]) for h in HEADINGS + ["Как уточнить адрес"]
            ],
        }
        client.complete.side_effect = [json.dumps(data, ensure_ascii=False), "YES"]
        article = generate(client, TITLE, [SOURCE], feedback="Исправить формат")
        self.assertEqual(article.ecom_title, TITLE)
        self.assertEqual(len(article.subheadings), 4)
        self.assertEqual(article.body.count("[S1]"), 4)

    def test_wrong_topic_rejected_even_if_provider_approves(self):
        article = Article.model_validate_json(response("Компания сообщила о росте оборота на 26%."))
        with self.assertRaises(ValueError):
            verify_anchors(article, [SOURCE])

    def test_invalid_content(self):
        for body in [
            BODY.replace("## ", ""),
            BODY + " <img>",
            BODY + " б.л.я.д.ь",
            BODY + " https://example.com",
            BODY[:200],
        ]:
            with self.assertRaises(ValidationError):
                Article(ecom_title=TITLE, body=body, subheadings=HEADINGS)
        with self.assertRaises(ValueError):
            Article(ecom_title=TITLE, body=BODY + "[S9]", subheadings=HEADINGS).references([SOURCE])
        for bad in ["х\u200bуй", "х у й", "бл***", "пиздец", "eбaть"]:
            self.assertTrue(obscene(bad), bad)
        self.assertFalse(obscene("Покупка за три рубля. Сотрудники страхуют груз."))

    def test_public_page(self):
        db = AsyncMock()
        now = datetime.now(timezone.utc)
        db.execute.return_value.fetchone.return_value = dict(
            ecom_title=TITLE, body=BODY, sources=[SOURCE], published_at=now, updated_at=now, likes=1, dislikes=0
        )
        with patch("app.backend.longread_routes.connect_async", new_callable=AsyncMock) as connection:
            connection.return_value.__aenter__.return_value = db
            client = TestClient(app)
            page = client.get("/news/1/longread")
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.text.count("<h2>"), 4)
            self.assertIn('href="#source-1"', page.text)
            self.assertEqual(db.execute.call_args.args[1], (1, "published"))
            db.execute.return_value.fetchone.return_value = None
            self.assertEqual(client.get("/news/1/longread").status_code, 404)


@skipUnless(os.getenv("LONGREAD_TEST_DATABASE_URL"), "Requires an isolated PostgreSQL test database")
class LifecycleTests(TestCase):
    def test_auto_queue_resumes_without_duplicate_delivery(self):
        from uuid import uuid4
        from app.ai.longread_worker import claim

        async def run():
            async with await connect_async() as db, db.transaction(force_rollback=True):
                self.assertTrue(db.info.dbname.startswith("test_"))
                ids = []
                for date, checked in [
                    ("2026-12-29 20:59:59+00", True),
                    ("2026-12-29 21:00:00+00", True),
                    ("2026-12-31 00:00:00+00", False),
                ]:
                    row = await db.execute(
                        """INSERT INTO raw_news(header,text,source,source_name,published_at,checked,is_ecom)
                        VALUES (%s,%s,%s,'Источник',%s,%s,true) RETURNING id""",
                        (TITLE, BODY, "https://example.org/" + str(uuid4()), date, checked),
                    )
                    news = await db.execute(
                        """INSERT INTO news(raw_news_id,text,is_posted,telegram_message_id)
                        VALUES (%s,%s,true,12345) RETURNING id""",
                        ((await row.fetchone())["id"], TITLE),
                    )
                    ids.append((await news.fetchone())["id"])
                with patch("app.ai.longread_worker.LONGREAD_DAILY_LIMIT", 0):
                    self.assertIsNone(await claim(db))
                rows = await db.execute("SELECT news_id FROM longreads WHERE news_id=ANY(%s)", (ids,))
                self.assertEqual(await rows.fetchall(), [{"news_id": ids[1]}])
                with patch("app.ai.longread_worker.LONGREAD_DAILY_LIMIT", 100):
                    self.assertEqual((await claim(db))["news_id"], ids[1])
                    self.assertIsNone(await claim(db))
                rows = await db.execute(
                    "SELECT count(*) AS n FROM news WHERE id=ANY(%s) AND is_posted AND telegram_message_id=12345",
                    (ids,),
                )
                self.assertEqual((await rows.fetchone())["n"], 3)

        with (
            patch.dict(os.environ, DATABASE_URL=os.environ["LONGREAD_TEST_DATABASE_URL"]),
            patch("app.ai.longread_worker.LONGREAD_AUTO_GENERATE", True),
            patch("app.ai.longread_worker.LONGREAD_AUTO_FROM", "2026-12-30"),
        ):
            asyncio.run(run())

    def test_auto_publish_and_backfill(self):
        from uuid import uuid4
        from app.ai.longread_worker import publish_ready

        async def run():
            async with await connect_async() as db, db.transaction(force_rollback=True):
                self.assertTrue(db.info.dbname.startswith("test_"))

                async def generate(approved=True, enabled=True, source=SOURCE):
                    raw = await db.execute(
                        """INSERT INTO raw_news(header,text,source,source_name,published_at,checked,is_ecom)
                        VALUES (%s,%s,%s,'Источник',now(),true,true) RETURNING id""",
                        (TITLE, BODY, "https://example.org/" + str(uuid4())),
                    )
                    news = await db.execute(
                        "INSERT INTO news(raw_news_id,text) VALUES (%s,%s) RETURNING id",
                        ((await raw.fetchone())["id"], TITLE),
                    )
                    nid = (await news.fetchone())["id"]
                    result = (Article.model_validate_json(response()), [source], {"checks": [{"approved": approved}]})
                    with (
                        patch("app.ai.longread_worker.compose", return_value=result),
                        patch("app.ai.longread_worker.LONGREAD_AUTO_PUBLISH", enabled),
                    ):
                        self.assertTrue(await process(db, Mock()))
                    return nid

                async def status(nid):
                    row = await db.execute(
                        "SELECT status,published_at IS NOT NULL AS dated FROM longread_versions WHERE news_id=%s",
                        (nid,),
                    )
                    item = await row.fetchone()
                    self.assertEqual(item["dated"], item["status"] == "published")
                    return item["status"]

                fresh = await generate()
                self.assertEqual(await status(fresh), "published")
                old = await generate(enabled=False)
                self.assertEqual(await status(old), "draft")
                stale = await generate(enabled=False)
                await db.execute("UPDATE news SET edit_version=edit_version+1 WHERE id=%s", (stale,))
                rejected = await generate(approved=False)
                invalid = await generate(source=dict(SOURCE, url="javascript:alert(1)"))
                await db.execute(
                    "UPDATE longread_versions SET status='draft',published_at=NULL WHERE news_id=%s", (fresh,)
                )
                await db.execute("UPDATE longreads SET revision=revision+1 WHERE news_id=%s", (fresh,))
                await publish_ready(db)
                await publish_ready(db)
                self.assertEqual(await status(old), "published")
                self.assertEqual(await status(rejected), "archived")
                for nid in (fresh, stale, invalid):
                    self.assertEqual(await status(nid), "draft")

        with (
            patch.dict(os.environ, DATABASE_URL=os.environ["LONGREAD_TEST_DATABASE_URL"]),
            patch("app.ai.longread_worker.LONGREAD_AUTO_GENERATE", True),
            patch("app.ai.longread_worker.LONGREAD_AUTO_PUBLISH", True),
            patch("app.ai.longread_worker.LONGREAD_AUTO_FROM", "1970-01-01"),
            patch("app.ai.longread_worker.LONGREAD_DAILY_LIMIT", 100),
        ):
            asyncio.run(run())

    def test_editor_and_delivery(self):
        from app.backend.admin import admin_app
        from fastapi import FastAPI
        from app.backend.longread_routes import router as articles
        from app.backend.routes import router
        from app.backend.main import StaticFiles
        from uuid import uuid4

        site = FastAPI()
        site.mount("/static", StaticFiles(directory="app/frontend/static"), name="static")
        site.include_router(router)
        site.include_router(articles)
        site.mount("/admin", admin_app, name="admin")
        client = TestClient(site)
        with (
            patch.dict(os.environ, DATABASE_URL=os.environ["LONGREAD_TEST_DATABASE_URL"]),
            patch("app.backend.admin.ADMIN_PASSWORD", "testing"),
            patch("app.backend.admin.ADMIN_USERNAME", "tester"),
            patch("app.backend.longread_admin.LONGREAD_ENABLED", True),
            patch("app.ai.longread_worker.LONGREAD_AUTO_GENERATE", False),
            connect() as db,
        ):
            self.assertTrue(db.info.dbname.startswith("test_"))
            raw_id = db.execute(
                """INSERT INTO raw_news(header,text,source,source_name,published_at,checked,is_ecom,email_sent_at)
                VALUES (%s,%s,%s,'Источник',now(),true,true,now()) RETURNING id""",
                (TITLE, BODY, "https://example.org/" + str(uuid4())),
            ).fetchone()["id"]
            nid = db.execute(
                """INSERT INTO news(raw_news_id,text,is_posted,telegram_message_id)
                VALUES (%s,%s,true,12345) RETURNING id""",
                (raw_id, TITLE),
            ).fetchone()["id"]

            def delivery():
                return db.execute(
                    """SELECT is_posted,telegram_message_id,telegram_next_attempt_at,telegram_vpn_pending,email_sent_at
                    FROM news n JOIN raw_news r ON r.id=n.raw_news_id WHERE n.id=%s""",
                    (nid,),
                ).fetchone()

            original = delivery()
            public = f"/news/{nid}/longread"
            path = "/admin" + public
            self.assertEqual(client.get(path + "/preview").status_code, 401)
            client.auth = ("tester", "testing")

            def change(action, revision, body=BODY):
                return client.post(
                    path,
                    headers={"origin": "http://testserver"},
                    json=dict(
                        action=action, revision=revision, news_version=0, ecom_title=TITLE, body=body, reviewed=True
                    ),
                )

            self.assertEqual(client.get("/admin/longreads/compare").status_code, 404)
            editor = client.get(path)
            self.assertEqual(editor.status_code, 200)
            self.assertIn('class="reader admin"', editor.text)
            self.assertIn("data-theme", editor.text)
            self.assertNotIn("/longreads/compare", editor.text)
            lists = ("/admin/", f"/admin/feed/?news_id={nid}")
            for page in lists:
                self.assertNotIn(f'href="{path}/preview"', client.get(page).text)
            self.assertEqual(change("generate", 0).status_code, 202)
            self.assertEqual(change("generate", 0).status_code, 409)

            async def run():
                async with await connect_async() as worker:
                    llm = Mock()
                    result = (Article.model_validate_json(response()), [SOURCE], {"checks": [{"approved": True}]})
                    with patch("app.ai.longread_worker.compose", return_value=result):
                        await process(worker, llm)

            asyncio.run(run())
            self.assertEqual(client.get(public).status_code, 404)
            for page in lists:
                html = client.get(page).text
                self.assertIn(f'href="{path}/preview"', html)
                self.assertIn("Читать разбор →", html)
                self.assertIn("мин чтения · Черновик", html)
            self.assertNotIn(public, client.get("/sitemap.xml").text)
            self.assertIn("noindex", client.get(path + "/preview").headers["X-Robots-Tag"])
            self.assertEqual(change("publish", 2, BODY + " хуй").status_code, 422)
            self.assertEqual(change("publish", 2).status_code, 204)
            self.assertEqual(client.get(public).status_code, 200)
            for page in lists:
                self.assertIn(f'href="{public}"', client.get(page).text)
            self.assertIn(public, client.get("/").text)
            self.assertIn(public, client.get("/sitemap.xml").text)
            self.assertEqual(change("save", 3, BODY + " Дополнение.").status_code, 204)
            self.assertNotIn("Дополнение.", client.get(public).text)
            self.assertEqual(change("unpublish", 4).status_code, 204)
            self.assertEqual(client.get(public).status_code, 404)
            self.assertEqual(delivery(), original)
            # Legacy manual drafts used the Russian label even before model_used="editor".
            draft = db.execute(
                """UPDATE longread_versions SET model_used='Редактор',prompt_version='manual'
                WHERE news_id=%s AND status='draft' RETURNING id,body""",
                (nid,),
            ).fetchone()
            self.assertEqual(change("generate", 5).status_code, 202)
            asyncio.run(run())
            self.assertEqual(
                db.execute(
                    "SELECT id,body FROM longread_versions WHERE news_id=%s AND status='draft'", (nid,)
                ).fetchone(),
                draft,
            )
            self.assertEqual(delivery(), original)
            from app.backend.cleanup_worker import clean
            from config import NEWS_RETENTION_DAYS

            self.assertEqual(NEWS_RETENTION_DAYS, 30)

            # Exercise the real cleanup SQL and roll it back, including any unrelated fixtures.
            async def retention():
                async with await connect_async() as cleanup, cleanup.transaction(force_rollback=True):
                    await cleanup.execute("UPDATE news SET created_at=now()-interval '29 days' WHERE id=%s", (nid,))
                    await clean(cleanup)
                    self.assertIsNotNone(
                        await (
                            await cleanup.execute("SELECT id FROM longread_versions WHERE news_id=%s", (nid,))
                        ).fetchone()
                    )
                    await cleanup.execute("UPDATE news SET created_at=now()-interval '31 days' WHERE id=%s", (nid,))
                    await clean(cleanup)
                    self.assertIsNone(
                        await (
                            await cleanup.execute("SELECT id FROM longread_versions WHERE news_id=%s", (nid,))
                        ).fetchone()
                    )

            asyncio.run(retention())
            db.execute("DELETE FROM news WHERE id=%s", (nid,))
            self.assertIsNone(db.execute("SELECT id FROM longread_versions WHERE news_id=%s", (nid,)).fetchone())
            db.execute("DELETE FROM raw_news WHERE id=%s", (raw_id,))


class LocalReviewTests(TestCase):
    def test_only_direct_loopback(self):
        from app.backend.routes import local_review

        request = Mock()
        request.client.host = "127.0.0.1"
        request.url.hostname = "localhost"
        request.headers = {}
        with patch("app.backend.routes.LONGREAD_LOCAL_REVIEW", False):
            self.assertFalse(local_review(request))
        with patch("app.backend.routes.LONGREAD_LOCAL_REVIEW", True):
            self.assertTrue(local_review(request))
            request.headers = {"x-forwarded-for": "192.0.2.1"}
            self.assertFalse(local_review(request))
            request.headers = {}
            request.client.host = "192.0.2.1"
            self.assertFalse(local_review(request))
            request.client.host = "127.0.0.1"
            request.url.hostname = "news.example"
            self.assertFalse(local_review(request))
