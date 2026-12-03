"""Flask 路由自测：页面、一次两批 multipart 提交、并发 POST、轮询、样张下载、错误码。"""

from __future__ import annotations

import io
import tempfile
import threading
import time
import unittest
from pathlib import Path

from app.server import create_app
from tests.fixtures import build_fixtures


class HttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.manifest = build_fixtures(root / "fixtures")
        self.app = create_app(data_dir=root / "data", stations=2)

    def tearDown(self) -> None:
        self.app.extensions["job_manager"].shutdown()
        self._tmp.cleanup()

    def _wait_job(self, job_id: str, timeout: float = 120) -> dict:
        client = self.app.test_client()
        deadline = time.time() + timeout
        while time.time() < deadline:
            resp = client.get(f"/api/jobs/{job_id}")
            self.assertEqual(resp.status_code, 200)
            job = resp.get_json()
            if job["status"] in ("done", "failed"):
                return job
            time.sleep(0.2)
        raise AssertionError(f"job {job_id} 超时未结束")

    def test_index_and_health(self) -> None:
        client = self.app.test_client()
        resp = client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("扫描册页".encode("utf-8"), resp.data)
        self.assertIn(b"/static/app.js", resp.data)

        js = client.get("/static/app.js")
        self.assertEqual(js.status_code, 200)
        self.assertIn(b"/api/batches", js.data)
        js.close()

        css = client.get("/static/styles.css")
        self.assertEqual(css.status_code, 200)
        css.close()

        health = client.get("/api/health").get_json()
        self.assertTrue(health["ok"])
        self.assertEqual(health["stations"], 2)

    def test_submit_two_batches_in_one_request_poll_and_download(self) -> None:
        client = self.app.test_client()
        with open(self.manifest["batch_a"], "rb") as fa, \
                open(self.manifest["batch_b"], "rb") as fb:
            resp = client.post(
                "/api/batches",
                data={
                    "batch_a": (fa, "batch_a.zip"),
                    "batch_b": (fb, "batch_b.zip"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 201, resp.data)
        slots = resp.get_json()["jobs"]
        self.assertIsNotNone(slots["a"])
        self.assertIsNotNone(slots["b"])
        self.assertEqual(slots["a"]["name"], "batch_a.zip")

        for slot in ("a", "b"):
            job = self._wait_job(slots[slot]["id"])
            self.assertEqual(job["status"], "done",
                             msg=f"{slot}: {job.get('error')} / {job['events']}")
            self.assertEqual(job["pages_failed"], 0)

            sheet = client.get(f"/api/jobs/{job['id']}/sheet?dl=1")
            self.assertEqual(sheet.status_code, 200)
            self.assertEqual(sheet.mimetype, "image/png")
            self.assertTrue(sheet.data.startswith(b"\x89PNG\r\n\x1a\n"))
            disposition = sheet.headers.get("Content-Disposition", "")
            self.assertIn("attachment", disposition)
            self.assertIn(".png", disposition)
            sheet.close()

            preview = client.get(f"/api/jobs/{job['id']}/sheet")
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.mimetype, "image/png")
            preview.close()

        listing = client.get("/api/jobs").get_json()["jobs"]
        self.assertGreaterEqual(len(listing), 2)

        missing = client.get("/api/jobs/nope/sheet")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(client.get("/api/jobs/nope").status_code, 404)

    def test_two_concurrent_posts_failure_isolation_over_http(self) -> None:
        outcomes: dict[str, dict] = {}
        errors: list[Exception] = []

        def post(slot_field: str, slot_key: str, fixture_key: str, tag: str) -> None:
            try:
                client = self.app.test_client()
                with open(self.manifest[fixture_key], "rb") as fh:
                    resp = client.post(
                        "/api/batches",
                        data={slot_field: (fh, Path(self.manifest[fixture_key]).name)},
                        content_type="multipart/form-data",
                    )
                outcomes[tag] = resp.get_json()["jobs"][slot_key]
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t_bad = threading.Thread(
            target=post, args=("batch_a", "a", "batch_bad", "bad"))
        t_good = threading.Thread(
            target=post, args=("batch_b", "b", "batch_a", "good"))
        t_bad.start()
        t_good.start()
        t_bad.join(timeout=30)
        t_good.join(timeout=30)
        self.assertFalse(errors, errors)

        bad_job = self._wait_job(outcomes["bad"]["id"])
        good_job = self._wait_job(outcomes["good"]["id"])

        self.assertEqual(bad_job["status"], "failed")
        self.assertEqual(bad_job["failed_pages"][0]["volume"], "坏册")
        self.assertEqual(bad_job["failed_pages"][0]["page"], "broken.png")

        self.assertEqual(good_job["status"], "done", good_job.get("error"))

        client = self.app.test_client()
        bad_sheet = client.get(f"/api/jobs/{bad_job['id']}/sheet")
        self.assertEqual(bad_sheet.status_code, 409)
        bad_sheet.close()
        good_sheet = client.get(f"/api/jobs/{good_job['id']}/sheet")
        self.assertEqual(good_sheet.status_code, 200)
        good_sheet.close()

    def test_submission_validation(self) -> None:
        client = self.app.test_client()
        resp = client.post("/api/batches", data={}, content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("至少选择", resp.get_json()["error"])

        resp = client.post(
            "/api/batches",
            data={"batch_a": (io.BytesIO(b"hello"), "notes.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)

    def test_invalid_zip_upload_is_reported_through_polling(self) -> None:
        client = self.app.test_client()
        with open(self.manifest["notazip"], "rb") as fh:
            resp = client.post(
                "/api/batches",
                data={"batch_a": (fh, "notazip.zip")},
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 201)
        job = self._wait_job(resp.get_json()["jobs"]["a"]["id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("ZIP", job["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
