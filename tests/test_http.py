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
            if job["status"] in ("done", "failed", "repair"):
                return job
            time.sleep(0.2)
        raise AssertionError(f"job {job_id} 超时未结束")

    def _wait_status(self, job_id: str, statuses: set[str],
                     timeout: float = 120) -> dict:
        client = self.app.test_client()
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = client.get(f"/api/jobs/{job_id}").get_json()
            if job["status"] in statuses:
                return job
            time.sleep(0.2)
        raise AssertionError(f"job {job_id} 未进入 {statuses}")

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

        self.assertEqual(bad_job["status"], "repair")
        self.assertEqual(bad_job["failed_pages"][0]["volume"], "坏册")
        self.assertEqual(bad_job["failed_pages"][0]["page"], "broken.png")
        self.assertEqual(bad_job["repairs"][0]["status"], "waiting")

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

    def test_repair_flow_over_http_keeps_job_id_and_sheet_link(self) -> None:
        """端到端：坏批 -> 待补传 -> 补传 PNG -> 原批次号/原下载链接出样张。"""
        from tests.fixtures import make_scan_png

        client = self.app.test_client()
        with open(self.manifest["batch_bad"], "rb") as fh:
            resp = client.post(
                "/api/batches",
                data={"batch_a": (fh, "batch_bad.zip")},
                content_type="multipart/form-data",
            )
        job_id = resp.get_json()["jobs"]["a"]["id"]
        bad_job = self._wait_job(job_id)
        self.assertEqual(bad_job["status"], "repair")
        self.assertTrue(bad_job["repairable"])
        self.assertEqual(len(bad_job["repairs"]), 1)
        self.assertEqual(bad_job["repairs"][0]["volume"], "坏册")
        self.assertEqual(bad_job["repairs"][0]["page"], "broken.png")

        # 待补传期间下载链接保持，但返回 409
        blocked = client.get(f"/api/jobs/{job_id}/sheet")
        self.assertEqual(blocked.status_code, 409)
        blocked.close()

        good_png = Path(self._tmp.name) / "fixed.png"
        make_scan_png(good_png, "修好的页", (12, 110, 80))
        with open(good_png, "rb") as fh:
            resp = client.post(
                f"/api/jobs/{job_id}/repairs",
                data={
                    "volume": "坏册",
                    "page": "broken.png",
                    "png": (fh, "broken.png"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 202, resp.data)
        body = resp.get_json()
        self.assertEqual(body["repair"]["attempts"], 1)
        self.assertEqual(body["job"]["status"], "repair")

        done_job = self._wait_status(job_id, {"done", "failed"})
        self.assertEqual(done_job["status"], "done", done_job.get("error"))
        self.assertEqual(done_job["repairs"][0]["status"], "done")
        # 原下载链接沿用
        self.assertEqual(done_job["sheet_url"], f"/api/jobs/{job_id}/sheet")

        sheet = client.get(f"/api/jobs/{job_id}/sheet?dl=1")
        self.assertEqual(sheet.status_code, 200)
        self.assertTrue(sheet.data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn("attachment", sheet.headers.get("Content-Disposition", ""))
        sheet.close()

    def test_repair_validation_and_repeat_reupload_over_http(self) -> None:
        from tests.fixtures import make_scan_png

        client = self.app.test_client()
        with open(self.manifest["batch_bad"], "rb") as fh:
            resp = client.post(
                "/api/batches",
                data={"batch_a": (fh, "batch_bad.zip")},
                content_type="multipart/form-data",
            )
        job_id = resp.get_json()["jobs"]["a"]["id"]
        self._wait_job(job_id)

        # 缺字段
        resp = client.post(f"/api/jobs/{job_id}/repairs", data={},
                           content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 400)

        # 非 PNG
        resp = client.post(
            f"/api/jobs/{job_id}/repairs",
            data={"volume": "坏册", "page": "broken.png",
                  "png": (io.BytesIO(b"x"), "note.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)

        # 不存在的册/页
        good_png = Path(self._tmp.name) / "fixed.png"
        make_scan_png(good_png, "修好的页", (12, 110, 80))
        with open(good_png, "rb") as fh:
            resp = client.post(
                f"/api/jobs/{job_id}/repairs",
                data={"volume": "坏册", "page": "ghost.png",
                      "png": (fh, "ghost.png")},
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 404)

        # 先传一个截断 PNG -> 补传失败、批次仍待补传
        broken = Path(self._tmp.name) / "still_broken.png"
        broken.write_bytes(good_png.read_bytes()[:800])
        with open(broken, "rb") as fh:
            resp = client.post(
                f"/api/jobs/{job_id}/repairs",
                data={"volume": "坏册", "page": "broken.png",
                      "png": (fh, "broken.png")},
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 202)
        deadline = time.time() + 30
        while time.time() < deadline:
            state = client.get(f"/api/jobs/{job_id}").get_json()
            rec = state["repairs"][0]
            if rec["status"] == "failed":
                break
            time.sleep(0.2)
        self.assertEqual(rec["status"], "failed")
        self.assertTrue(rec["error"])
        self.assertEqual(state["status"], "repair")

        # 再传好 PNG -> 出样张；同页两次受理，只认最后一次
        with open(good_png, "rb") as fh:
            resp = client.post(
                f"/api/jobs/{job_id}/repairs",
                data={"volume": "坏册", "page": "broken.png",
                      "png": (fh, "broken.png")},
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.get_json()["repair"]["attempts"], 2)
        done_job = self._wait_status(job_id, {"done", "failed"})
        self.assertEqual(done_job["status"], "done")
        self.assertEqual(done_job["repairs"][0]["status"], "done")

        # 出样张后再补传 -> 409
        with open(good_png, "rb") as fh:
            resp = client.post(
                f"/api/jobs/{job_id}/repairs",
                data={"volume": "坏册", "page": "broken.png",
                      "png": (fh, "broken.png")},
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 409)


if __name__ == "__main__":
    unittest.main(verbosity=2)
