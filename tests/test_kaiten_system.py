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

    def run_probe(self, env, expect="Hultask"):
        seen = []

        def handler(req):
            seen.append((req.method, req.url.host, req.url.path))
            if req.url.path.endswith("/users/current"):
                return httpx.Response(200, json={"id": 1, "full_name": "x"})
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
        self.assertEqual([s[0] for s in seen], ["GET", "GET", "PATCH"])

    def test_half_configured_sends_nothing(self):
        code, seen = self.run_probe({"HULTASK_BASE_URL": HULTASK["HULTASK_BASE_URL"]})
        self.assertEqual((code, seen), (1, []))


if __name__ == "__main__":
    unittest.main()
