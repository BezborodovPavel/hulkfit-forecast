"""Куда уходит карточка плана: без настроек Hultask — в Kaiten. Запуск: python -m unittest discover tests."""

import asyncio
import os
import sys
import unittest
from unittest import mock

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kaiten  # noqa: E402

HULTASK = {"HULTASK_BASE_URL": "https://tasks.test.invalid", "HULTASK_TOKEN": "h"}


class System(unittest.TestCase):
    def setUp(self):
        for name in ("HULTASK_BASE_URL", "HULTASK_TOKEN", "HULTASK_LINK_URL"):
            os.environ.pop(name, None)

    def run_probe(self, env, expect="Hultask", owner_active=True, search_status=200):
        seen = []

        def handler(req):
            seen.append((req.method, req.url.host, req.url.path))
            if req.url.path.endswith("/users/current"):
                return httpx.Response(200, json={"id": 1, "full_name": "x"})
            if "/users/" in req.url.path:
                return httpx.Response(200, json={"id": 510026, "activated": owner_active})
            return httpx.Response(200, json=[{"id": 5, "title": "t"}] if req.method == "GET" else {"id": 5})

        real = httpx.AsyncClient
        with mock.patch.dict(os.environ, env), mock.patch.object(
                kaiten.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)):
            return asyncio.run(kaiten.probe(expect)), seen

    def test_without_settings_kaiten(self):
        self.assertEqual(kaiten._system()["name"], "Kaiten")
        code, seen = self.run_probe({})
        self.assertEqual((code, seen), (1, []))

    def test_hultask(self):
        code, seen = self.run_probe(HULTASK)
        self.assertEqual(code, 0)
        self.assertEqual({s[1] for s in seen}, {"tasks.test.invalid"})
        self.assertEqual([s[0] for s in seen], ["GET", "GET", "GET", "PATCH"])

    def test_deactivated_owner_is_refused(self):
        code, seen = self.run_probe(HULTASK, owner_active=False)
        self.assertEqual((code, [s[0] for s in seen]), (1, ["GET", "GET", "GET"]))

    def test_failed_search_creates_nothing(self):
        seen = []

        def handler(req):
            seen.append(req.method)
            if "/users/" in req.url.path:
                return httpx.Response(200, json={"id": 510026, "activated": True})
            return httpx.Response(502)

        real = httpx.AsyncClient
        forecast = {"target_month": "2027-01", "target_month_display": "Январь 2027"}
        with mock.patch.dict(os.environ, HULTASK), mock.patch.object(kaiten, "build_description", lambda *a: "т"), \
                mock.patch.object(kaiten.httpx, "AsyncClient",
                                  lambda **kw: real(transport=httpx.MockTransport(handler), **kw)):
            result = asyncio.run(kaiten.publish(forecast))
        self.assertFalse(result["ok"])
        self.assertIn("не удалось проверить, есть ли карточка", result["error"])
        self.assertEqual(seen, ["GET", "GET"])

    def run_publish(self, env, owner_active):
        seen = []

        def handler(req):
            seen.append(req.method)
            if "/users/" in req.url.path:
                return httpx.Response(200, json={"id": 510026, "activated": owner_active})
            return httpx.Response(200, json=[] if req.method == "GET" else {"id": 7})

        real = httpx.AsyncClient
        forecast = {"target_month": "2027-01", "target_month_display": "Январь 2027"}
        with mock.patch.dict(os.environ, env), mock.patch.object(kaiten, "build_description", lambda *a: "т"), \
                mock.patch.object(kaiten.httpx, "AsyncClient",
                                  lambda **kw: real(transport=httpx.MockTransport(handler), **kw)):
            return asyncio.run(kaiten.publish(forecast)), seen

    def test_publish_refuses_deactivated_owner(self):
        result, seen = self.run_publish(HULTASK, owner_active=False)
        self.assertFalse(result["ok"])
        self.assertIn("KAITEN_FORECAST_OWNER_ID", result["error"])
        self.assertEqual(seen, ["GET"])

    def test_publish_with_active_owner(self):
        result, seen = self.run_publish(HULTASK, owner_active=True)
        self.assertTrue(result["ok"])
        self.assertEqual(seen, ["GET", "GET", "POST"])

    def test_publish_in_kaiten_does_not_ask_about_owner(self):
        with mock.patch.object(kaiten, "API_TOKEN", "k"):
            result, seen = self.run_publish({}, owner_active=False)
        self.assertTrue(result["ok"])
        self.assertEqual(seen, ["GET", "POST"])

    def test_half_configured_sends_nothing(self):
        code, seen = self.run_probe({"HULTASK_BASE_URL": HULTASK["HULTASK_BASE_URL"]})
        self.assertEqual((code, seen), (1, []))


if __name__ == "__main__":
    unittest.main()
