import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.backend.admin import admin_app
from app.backend.routes import router


class AdminAccessTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(router)
        app.mount("/admin", admin_app, name="admin")
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.enterContext(patch.multiple("app.backend.admin", ADMIN_USERNAME="admin", ADMIN_PASSWORD="test-secret"))
        self.queue = self.enterContext(patch("app.backend.admin.queue_collection", new_callable=AsyncMock))
        self.auth = ("admin", "test-secret")
        self.origin = {"Origin": "http://testserver"}

    def test_public_refresh_removed(self):
        self.assertIn(self.client.post("/api/refresh").status_code, (404, 405))

    def test_only_admin_can_access_panel(self):
        with patch("app.backend.admin.connect_async") as connect:
            for auth in (None, ("editor", "test-secret"), ("admin", "wrong")):
                for path in ("/admin/", "/admin/feed/", "/admin/popularity/"):
                    self.assertEqual(self.client.get(path, auth=auth).status_code, 401)
                self.assertEqual(self.client.post("/admin/collect", auth=auth, headers=self.origin).status_code, 401)
                self.assertEqual(self.client.patch("/admin/news/1", auth=auth, json={}).status_code, 401)
            connect.assert_not_called()
        self.queue.assert_not_awaited()

    def test_editor_management_removed(self):
        for method in ("GET", "POST"):
            self.assertEqual(self.client.request(method, "/admin/editors", auth=self.auth).status_code, 404)

    def test_collection_requires_admin_and_same_origin(self):
        response = self.client.post("/admin/collect", auth=self.auth, headers={"Origin": "https://example.org"})
        self.assertEqual(response.status_code, 403)
        self.queue.assert_not_awaited()
        response = self.client.post("/admin/collect", auth=self.auth, headers=self.origin, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/admin/")
        self.queue.assert_awaited_once()

    def test_invalid_metric_and_event_are_rejected_before_db_access(self):
        with patch("app.backend.admin.connect_async") as admin_db, patch("app.backend.routes.connect_async") as db:
            response = self.client.get("/admin/popularity/?metric=unknown", auth=self.auth)
            self.assertEqual(response.status_code, 422)
            url = "/api/news/1/events"
            self.assertEqual(self.client.post(url + "?event=like", headers=self.origin).status_code, 422)
            self.assertEqual(self.client.post(url + "?event=source", headers={"Origin": "https://example.org"}).status_code, 403)
            self.assertEqual(self.client.post("/api/news/0/events?event=copy", headers=self.origin).status_code, 404)
            self.assertEqual(self.client.post(url + "?event=view", headers=self.origin).status_code, 422)
            self.assertEqual(self.client.get("/admin/popularity/?metric=views", auth=self.auth).status_code, 422)
            db.assert_not_called()
            admin_db.assert_not_called()
