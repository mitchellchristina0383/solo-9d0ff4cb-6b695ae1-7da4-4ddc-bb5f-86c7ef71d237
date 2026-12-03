"""核心流水线自测：自然排序、两批并发、失败隔离、样张页序像素核对、工位并行。"""

from __future__ import annotations

import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from PIL import Image

from app import imaging
from app.jobs import JobManager
from app.pool import StationPool
from tests.fixtures import build_fixtures


def build_plan(job) -> list[dict]:
    """按 jobs._orchestrate 相同的命名规则重建样张排版计划。"""
    return [
        {
            "name": volume["name"],
            "pages": [
                {
                    "name": page["name"],
                    "thumb": str(job.thumbs_dir / f"{volume['key']}_{i:04d}.jpg"),
                }
                for i, page in enumerate(volume["pages"])
            ],
        }
        for volume in job.volumes
    ]


def assert_sheet_order_matches_colors(testcase: unittest.TestCase, job,
                                     colors: dict) -> None:
    """按排版几何在每个格子中心采样，核对实际页序与预期颜色一致。"""
    plan = build_plan(job)
    layout = imaging.compute_layout(plan)
    sheet_path = Path(job.sheet_path)
    testcase.assertTrue(sheet_path.is_file(), "样张文件应存在")

    # PNG 完整性
    with Image.open(sheet_path) as probe:
        probe.verify()
    with Image.open(sheet_path) as sheet:
        sheet = sheet.convert("RGB")
        testcase.assertEqual(sheet.size, (layout["width"], layout["height"]))
        for section in layout["sections"]:
            expected_volume = colors[section["name"]]
            for cell in section["cells"]:
                cx, cy = cell["center"]
                actual = sheet.getpixel((cx, cy))
                expected = tuple(expected_volume[cell["page_name"]])
                dist = sum((a - b) ** 2 for a, b in zip(actual, expected)) ** 0.5
                testcase.assertLess(
                    dist, 90,
                    msg=(f"页序/颜色不符：{section['name']}/{cell['page_name']} "
                         f"中心像素 {actual}，期望 {expected}，距离 {dist:.1f}"),
                )


class NaturalSortTests(unittest.TestCase):
    def test_arabic_numbers_natural(self) -> None:
        names = ["page_10.png", "page_2.png", "page_1.png", "page_100.png"]
        self.assertEqual(
            imaging.natural_sorted(names),
            ["page_1.png", "page_2.png", "page_10.png", "page_100.png"],
        )

    def test_chinese_numeral_volume_names(self) -> None:
        names = ["第十册", "第二册", "第一册", "第十一册", "第三册"]
        self.assertEqual(
            imaging.natural_sorted(names),
            ["第一册", "第二册", "第三册", "第十册", "第十一册"],
        )

    def test_page_names_with_paths(self) -> None:
        names = ["dirB/010.png", "dirA/2.png", "dirA/1.png"]
        self.assertEqual(
            imaging.natural_sorted(names),
            ["dirA/1.png", "dirA/2.png", "dirB/010.png"],
        )


class StationPoolTests(unittest.TestCase):
    def test_two_stations_execute_tasks_in_parallel(self) -> None:
        pool = StationPool(stations=2)
        try:
            barrier = threading.Barrier(2, timeout=8)

            def rendezvous() -> int:
                return barrier.wait()

            f1 = pool.submit(rendezvous)
            f2 = pool.submit(rendezvous)
            f1.result(timeout=15)
            f2.result(timeout=15)
            self.assertEqual(pool.peak_active, 2, "两个工位应同时处于忙碌状态")

            # 再投 6 个短任务，全部完成且并发绝不超过 2
            counter = {"n": 0}
            lock = threading.Lock()

            def short() -> None:
                with lock:
                    counter["n"] += 1

            futures = [pool.submit(short) for _ in range(6)]
            for f in futures:
                f.result(timeout=10)
            self.assertEqual(counter["n"], 6)
            self.assertLessEqual(pool.peak_active, 2)
        finally:
            pool.shutdown()


class PipelineIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.manifest = build_fixtures(self.root / "fixtures")
        self.manager = JobManager(self.root / "data", stations=2)

    def tearDown(self) -> None:
        self.manager.shutdown()
        self._tmp.cleanup()

    def _start_batch(self, fixture_key: str, slot: str):
        zip_path = Path(self.manifest[fixture_key])
        job = self.manager.create_job(zip_path.name, slot=slot)
        shutil.copy2(zip_path, job.input_zip)
        self.manager.launch(job)
        return job

    def test_two_batches_dispatched_together_both_finish_in_order(self) -> None:
        job_a = self._start_batch("batch_a", "a")
        job_b = self._start_batch("batch_b", "b")

        job_a = self.manager.wait_job(job_a.id, timeout=120)
        job_b = self.manager.wait_job(job_b.id, timeout=120)

        self.assertEqual(job_a.status, "done",
                         msg=f"A 失败：{job_a.error}；事件：{job_a.events}")
        self.assertEqual(job_b.status, "done",
                         msg=f"B 失败：{job_b.error}；事件：{job_b.events}")

        self.assertEqual(job_a.volumes_total, 2)
        self.assertEqual(job_a.pages_total, 5)
        self.assertEqual(job_a.pages_ok, 5)
        self.assertEqual(job_a.pages_failed, 0)
        self.assertEqual(job_b.volumes_total, 2)
        self.assertEqual(job_b.pages_total, 3)

        assert_sheet_order_matches_colors(self, job_a, self.manifest["colors"])
        assert_sheet_order_matches_colors(self, job_b, self.manifest["colors"])

        # 共享工位池并发峰值不得超过 2
        self.assertLessEqual(self.manager.pool.peak_active, 2)
        self.assertGreaterEqual(self.manager.pool.peak_active, 1)

    def test_one_bad_page_enters_repair_but_other_batch_succeeds(self) -> None:
        bad = self._start_batch("batch_bad", "a")
        good = self._start_batch("batch_a", "b")

        bad = self.manager.wait_status(bad.id, {"repair", "failed"}, timeout=120)
        good = self.manager.wait_job(good.id, timeout=120)

        # 坏批次：标出册名+页名+原因，进入待补传、不出样张
        self.assertEqual(bad.status, "repair")
        self.assertIsNotNone(bad.error)
        self.assertEqual(len(bad.failed_pages), 1)
        failed = bad.failed_pages[0]
        self.assertEqual(failed["volume"], "坏册")
        self.assertEqual(failed["page"], "broken.png")
        self.assertTrue(failed["error"])
        self.assertFalse(bad.sheet_path.exists(), "待补传批次不得生成样张文件")
        self.assertIsNone(bad.sheet_url)
        # 补传记录已按 册键:页序 建立
        self.assertEqual(set(bad.repairs), {f"{failed['volume_key']}:{failed['page_index']}"})
        rec = next(iter(bad.repairs.values()))
        self.assertEqual(rec["status"], "waiting")
        self.assertEqual(rec["attempts"], 0)

        # 好批次照常完成
        self.assertEqual(good.status, "done", msg=good.error)
        self.assertTrue(good.sheet_path.is_file())
        assert_sheet_order_matches_colors(self, good, self.manifest["colors"])

        # 坏批次里的好页也确实完成了解码计数
        self.assertEqual(bad.pages_ok, 3)  # 好册 2 页 + 坏册 good.png
        self.assertEqual(bad.pages_failed, 1)

        # 待补传期间样张文件仍不存在（下载 409 在 HTTP 测试中覆盖）
        self.assertFalse(bad.sheet_path.exists())

    def test_invalid_zip_is_marked_failed(self) -> None:
        job = self._start_batch("notazip", "a")
        job = self.manager.wait_job(job.id, timeout=30)
        self.assertEqual(job.status, "failed")
        self.assertIn("ZIP", job.error or "")
        self.assertFalse(job.sheet_path.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
