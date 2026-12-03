"""坏页补传流水线自测。

覆盖需求要点：
- 坏批进入“待补传”，按册/页补传 PNG 后用原批次号出样张、原下载路径不变；
- 原先成功的缩图直接沿用（不重新解码），补传渲染与合成仍共用两个工位；
- 同一页反复补传只认最后受理的文件，早受理晚完成的结果作废；
- 不同页可同时处理（两工位并行，峰值 <= 2）；
- 合成期间再受理补传 -> 在途样张作废，新缩图齐备后重新出图；
- 补传的坏 PNG 报告失败原因，可继续补传直到成功。
"""

from __future__ import annotations

import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from PIL import Image

from app import imaging
from app.jobs import JobManager, render_page_task
from tests.fixtures import build_fixtures, make_scan_png


class _UploadStub:
    """模拟 Flask FileStorage：只需要 filename 与 save(dest)。"""

    def __init__(self, path: Path) -> None:
        self.filename = path.name
        self._path = path

    def save(self, dest: str | Path) -> None:
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self._path, dest)


class RepairPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.manifest = build_fixtures(self.root / "fixtures")
        self.manager = JobManager(self.root / "data", stations=2)
        self.good_png = self.root / "good_repair.png"
        make_scan_png(self.good_png, "补传好页", (16, 120, 90))
        self.bad_png = self.root / "broken_repair.png"
        self.bad_png.write_bytes(self.good_png.read_bytes()[:900])

    def tearDown(self) -> None:
        self.manager.shutdown()
        self._tmp.cleanup()

    def _start_batch(self, fixture_key: str = "batch_bad", slot: str = "a"):
        zip_path = Path(self.manifest[fixture_key])
        job = self.manager.create_job(zip_path.name, slot=slot)
        shutil.copy2(zip_path, job.input_zip)
        self.manager.launch(job)
        return job

    def _repair(self, job, volume: str, page: str, png: Path):
        return self.manager.accept_repair(
            job.id, volume, page, _UploadStub(png)
        )

    def _wait_done(self, job, timeout: float = 60.0):
        return self.manager.wait_status(job.id, {"done", "failed"}, timeout=timeout)

    # ------------------------------------------------------------------

    def test_repair_good_png_publishes_sheet_under_same_job_id(self) -> None:
        job = self._start_batch()
        job = self.manager.wait_status(job.id, {"repair"}, timeout=120)
        self.assertEqual(job.status, "repair")
        sheet_before = job.sheet_path
        self.assertFalse(sheet_before.exists())

        rec = self._repair(job, "坏册", "broken.png", self.good_png)
        self.assertEqual(rec["status"], "queued")
        self.assertEqual(rec["attempts"], 1)

        job = self._wait_done(job)
        self.assertEqual(job.status, "done", msg=f"{job.error} / {job.events}")
        # 原批次号、原下载链接、原样张路径
        self.assertEqual(job.sheet_url, f"/api/jobs/{job.id}/sheet")
        self.assertTrue(sheet_before.is_file())
        rec_done = next(iter(job.repairs.values()))
        self.assertEqual(rec_done["status"], "done")
        self.assertIsNone(rec_done["error"])

        # 样张包含全部 4 页（好页沿用 + 补传页），且 PNG 完整
        with Image.open(sheet_before) as probe:
            probe.verify()
        plan = self.manager_get_plan(job)
        layout = imaging.compute_layout(plan)
        with Image.open(sheet_before) as sheet:
            self.assertEqual(sheet.size, (layout["width"], layout["height"]))
            cells = [c for s in layout["sections"] for c in s["cells"]]
            self.assertEqual(len(cells), 4)

    def test_repair_bad_png_reports_reason_and_can_retry(self) -> None:
        job = self._start_batch()
        job = self.manager.wait_status(job.id, {"repair"}, timeout=120)

        self._repair(job, "坏册", "broken.png", self.bad_png)
        self.manager.wait_repair_quiet(job)
        with job.lock:
            rec = next(iter(job.repairs.values()))
            self.assertEqual(rec["status"], "failed")
            self.assertTrue(rec["error"])
            self.assertEqual(rec["attempts"], 1)
            self.assertEqual(job.status, "repair")  # 仍可继续补传

        self._repair(job, "坏册", "broken.png", self.good_png)
        job = self._wait_done(job)
        self.assertEqual(job.status, "done")
        self.assertEqual(next(iter(job.repairs.values()))["status"], "done")

    def test_two_bad_pages_render_in_parallel_on_two_stations(self) -> None:
        job = self._start_batch("batch_bad2")
        job = self.manager.wait_status(job.id, {"repair"}, timeout=120)
        self.assertEqual(len(job.repairs), 2)

        seen_active = {"max": 0}
        lock = threading.Lock()
        original = self.manager.render_fn

        def tracking_render(src, thumb, volume_name, page_name):
            with lock:
                seen_active["max"] = max(
                    seen_active["max"], self.manager.pool.active_count()
                )
            return original(src, thumb, volume_name, page_name)

        self.manager.render_fn = tracking_render
        self._repair(job, "坏册甲", "broken_a.png", self.good_png)
        self._repair(job, "坏册乙", "broken_b.png", self.good_png)
        job = self._wait_done(job)
        self.assertEqual(job.status, "done", msg=job.error)
        self.assertEqual(seen_active["max"], 2, "两个坏页应在两个工位上并行渲染")
        self.assertLessEqual(self.manager.pool.peak_active, 2)

    def test_same_page_last_accepted_wins_stale_epoch_discarded(self) -> None:
        """同页两次补传：第一次受理的渲染更晚完成，其结果必须作废。"""
        gate = threading.Event()
        entered = threading.Event()

        def gated_render(src, thumb, volume_name, page_name):
            # 仅卡住第一次补传（epoch_1）；放行后的任务直接走真实渲染。
            if "epoch_1.png" in str(src):
                entered.set()
                gate.wait(timeout=15)
            return render_page_task(src, thumb, volume_name, page_name)

        manager = JobManager(self.root / "data_gated", stations=2,
                             render_fn=gated_render)
        try:
            zip_path = Path(self.manifest["batch_bad"])
            job = manager.create_job(zip_path.name, slot="a")
            shutil.copy2(zip_path, job.input_zip)
            manager.launch(job)
            job = manager.wait_status(job.id, {"repair"}, timeout=120)

            first = self.root / "first.png"
            make_scan_png(first, "第一次补传", (200, 50, 50))
            second = self.root / "second.png"
            make_scan_png(second, "第二次补传", (30, 140, 70))

            rec1 = manager.accept_repair(job.id, "坏册", "broken.png",
                                         _UploadStub(first))
            self.assertTrue(entered.wait(timeout=10), "第一次渲染应已进入工位")
            rec2 = manager.accept_repair(job.id, "坏册", "broken.png",
                                         _UploadStub(second))
            self.assertEqual(rec2["attempts"], 2)
            self.assertGreater(rec2["epoch"], rec1["epoch"])

            # 第二次补传先跑完即可出样张（第一次还卡在工位里）
            job = manager.wait_status(job.id, {"done"}, timeout=60)
            self.assertEqual(job.status, "done")
            thumb_path = Path(next(iter(job.repairs.values()))["thumb_path"])
            mtime_after_done = thumb_path.stat().st_mtime

            # 放行第一次（陈旧纪元）渲染：完成后结果作废，已发布样张不得被覆盖
            gate.set()
            manager.wait_repair_quiet(job)
            self.assertEqual(job.status, "done")
            self.assertEqual(thumb_path.stat().st_mtime, mtime_after_done)
            events_text = " ".join(ev["msg"] for ev in job.events)
            self.assertIn("作废", events_text)
        finally:
            manager.shutdown()

    def test_reupload_during_composition_voids_inflight_sheet(self) -> None:
        compose_started = threading.Event()
        release_compose = threading.Event()
        original_compose = imaging.compose_sheet

        def gated_compose(**kwargs):
            compose_started.set()
            # 永久等待测试线程放行：确保“合成期间受理补传”发生在合成结束之前
            release_compose.wait()
            return original_compose(**kwargs)

        imaging.compose_sheet = gated_compose
        try:
            job = self._start_batch()
            job = self.manager.wait_status(job.id, {"repair"}, timeout=120)

            # 第一次补传 -> 渲染完成 -> 合成在工位上启动并被卡住
            self._repair(job, "坏册", "broken.png", self.good_png)
            self.assertTrue(compose_started.wait(timeout=30), "样张合成应已启动")
            # 等待状态机翻转到“合成中”，避免与工位调度之间的瞬时窗口
            deadline = time.time() + 10
            while time.time() < deadline:
                with job.lock:
                    if job.combo_active:
                        break
                time.sleep(0.02)
            with job.lock:
                self.assertTrue(job.combo_active)
                generation = job.combo_generation

            # 合成期间再受理同页补传：在途合成立即作废（合成等待不持锁）
            self._repair(job, "坏册", "broken.png", self.good_png)
            with job.lock:
                self.assertTrue(job.combo_voided)
                self.assertIsNone(job.sheet_url)

            release_compose.set()
            # 新一轮渲染 + 重新合成后出样张
            job = self._wait_done(job, timeout=60)
            self.assertEqual(job.status, "done", msg=job.error)
            self.assertTrue(job.sheet_path.is_file())
            self.assertGreater(job.combo_generation, generation)
            events_text = " ".join(ev["msg"] for ev in job.events)
            self.assertIn("作废", events_text)
            self.assertIn("重新", events_text)
        finally:
            imaging.compose_sheet = original_compose

    def test_switch_another_page_during_composition_reuses_other_thumbs(self) -> None:
        """合成期间改传“另一页”：在途样张作废，已成功页缩图沿用，仅重渲染新页。"""
        compose_started = threading.Event()
        release_compose = threading.Event()
        original_compose = imaging.compose_sheet
        compose_count = {"n": 0}

        def gated_compose(**kwargs):
            compose_count["n"] += 1
            if compose_count["n"] == 1:
                compose_started.set()
                release_compose.wait()
            return original_compose(**kwargs)

        imaging.compose_sheet = gated_compose
        try:
            job = self._start_batch("batch_bad2")
            job = self.manager.wait_status(job.id, {"repair"}, timeout=120)
            self.assertEqual(len(job.repairs), 2)

            # 两个坏页都补传 -> 第一次合成在工位上启动并卡住
            self._repair(job, "坏册甲", "broken_a.png", self.good_png)
            self._repair(job, "坏册乙", "broken_b.png", self.good_png)
            self.assertTrue(compose_started.wait(timeout=30))
            deadline = time.time() + 10
            while time.time() < deadline:
                with job.lock:
                    if job.combo_active:
                        break
                time.sleep(0.02)
            with job.lock:
                self.assertTrue(job.combo_active)

            # 记录甲页（本次不改）缩图时间，验证它在二次合成中沿用
            thumb_a = Path(next(
                r["thumb_path"] for r in job.repairs.values()
                if r["page"] == "broken_a.png"
            ))
            thumb_b = Path(next(
                r["thumb_path"] for r in job.repairs.values()
                if r["page"] == "broken_b.png"
            ))
            # 两个坏页的渲染在第一次合成启动前已完成，直接记录缩图时间
            mtime_a = thumb_a.stat().st_mtime_ns
            mtime_b = thumb_b.stat().st_mtime_ns

            # 合成期间改传“另一页”乙
            self._repair(job, "坏册乙", "broken_b.png", self.good_png)
            with job.lock:
                self.assertTrue(job.combo_voided)
            release_compose.set()

            job = self._wait_done(job, timeout=60)
            self.assertEqual(job.status, "done", msg=job.error)
            self.assertEqual(compose_count["n"], 2, "应作废一次并重新合成一次")
            # 甲页缩图未重渲染（沿用），乙页被新受理文件重渲染
            self.assertEqual(thumb_a.stat().st_mtime_ns, mtime_a)
            self.assertGreaterEqual(thumb_b.stat().st_mtime_ns, mtime_b)
            self.assertTrue(job.sheet_path.is_file())
        finally:
            imaging.compose_sheet = original_compose

    def test_good_page_thumbnails_are_reused_not_re_rendered(self) -> None:
        job = self._start_batch()
        job = self.manager.wait_status(job.id, {"repair"}, timeout=120)

        # 记录原有好页缩图的 mtime：补传流程不应重写它们
        good_thumbs = sorted(job.thumbs_dir.glob("*.jpg"))
        self.assertEqual(len(good_thumbs), 3)  # 好册 2 页 + 坏册 good.png
        mtimes = {p.name: p.stat().st_mtime_ns for p in good_thumbs}

        self._repair(job, "坏册", "broken.png", self.good_png)
        job = self._wait_done(job)
        self.assertEqual(job.status, "done")

        for name, mtime in mtimes.items():
            self.assertEqual(
                (job.thumbs_dir / name).stat().st_mtime_ns, mtime,
                msg=f"好页缩图 {name} 被重新渲染，未沿用原缩图",
            )
        # 补传页缩图落在与坏页相同的固定路径
        bad_thumb = job.thumbs_dir / "v1_0001.jpg"
        self.assertTrue(bad_thumb.is_file())

    def test_repair_validation_errors(self) -> None:
        from app.jobs import RepairError

        job = self._start_batch()
        job = self.manager.wait_status(job.id, {"repair"}, timeout=120)

        # 非 PNG
        txt = self.root / "note.txt"
        txt.write_text("nope", encoding="utf-8")
        with self.assertRaises(RepairError) as ctx:
            manager_accept(self.manager, job.id, "坏册", "broken.png", txt)
        self.assertEqual(ctx.exception.status_code, 400)

        # 不存在的册/页
        with self.assertRaises(RepairError) as ctx:
            manager_accept(self.manager, job.id, "坏册", "missing.png", self.good_png)
        self.assertEqual(ctx.exception.status_code, 404)

        # 已 done 后拒绝补传
        self._repair(job, "坏册", "broken.png", self.good_png)
        job = self._wait_done(job)
        self.assertEqual(job.status, "done")
        with self.assertRaises(RepairError) as ctx:
            manager_accept(self.manager, job.id, "坏册", "broken.png", self.good_png)
        self.assertEqual(ctx.exception.status_code, 409)

    # ------------------------------------------------------------------

    def manager_get_plan(self, job) -> list[dict[str, Any]]:
        return self.manager._build_sheet_plan(job)


def manager_accept(manager: JobManager, job_id: str, volume: str,
                   page: str, path: Path):
    return manager.accept_repair(job_id, volume, page, _UploadStub(path))


if __name__ == "__main__":
    unittest.main(verbosity=2)
