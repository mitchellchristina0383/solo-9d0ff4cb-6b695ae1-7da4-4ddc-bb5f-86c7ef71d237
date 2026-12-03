"""批次任务状态与编排。

一个“批次”对应网页上的一个 ZIP 提交槽位；批次内按册划分为若干子 ZIP。
编排流程（每个批次一个独立编排线程，不占用两个工位）：

1. 校验并展开批次外层 ZIP（工位任务）；
2. 发现册级子 ZIP，逐个投递“展开子包”工位任务，读到一个子包就立刻
   把其中每页 PNG 的缩图任务派到同一工位池（流水线）；
3. 收集全部缩图结果：任一页解码失败 -> 记录册名/页名/原因，
   该批标记 failed 且不生成样张；
4. 全部成功 -> 把样张合成也作为工位任务投递，完成后提供下载。

两个批次的编排线程各自投递任务，全部汇入只有 2 个工位的 :class:`StationPool`，
因此两批并行派出的任务共享工位、都能跑完；失败批次不影响另一批。
"""

from __future__ import annotations

import threading
import time
import uuid
import zipfile
from concurrent.futures import as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

from . import imaging
from .pool import StationPool

TERMINAL_STATUSES = {"done", "failed"}

STAGE_LABELS = {
    "queued": "排队中",
    "checking": "校验 ZIP",
    "expanding_batch": "展开批次外层包",
    "expanding_volumes": "展开各册子包",
    "rendering": "并行生成缩图",
    "composing": "排版样张 PNG",
    "done": "样张已完成",
    "failed": "处理失败",
}


class Job:
    """单个批次的可变状态（API 线程与编排线程共享，用锁保护）。"""

    def __init__(self, job_id: str, slot: str | None, original_name: str,
                 data_dir: str | Path) -> None:
        self.id = job_id
        self.slot = slot  # "a" / "b" / None（API 直接创建时）
        self.original_name = original_name
        self.dir = Path(data_dir) / job_id
        self.input_zip = self.dir / "input.zip"
        self.outer_dir = self.dir / "outer"
        self.volumes_dir = self.dir / "volumes"
        self.thumbs_dir = self.dir / "thumbs"
        self.sheet_path = self.dir / "proof_sheet.png"

        self.lock = threading.RLock()
        self.status = "processing"  # processing | done | failed
        self.stage = "queued"
        self.error: str | None = None
        self.created_at = time.time()

        self.volumes: list[dict[str, Any]] = []
        self.volumes_total = 0
        self.volumes_expanded = 0
        self.pages_total = 0
        self.pages_processed = 0
        self.pages_ok = 0
        self.pages_failed = 0
        self.failed_pages: list[dict[str, str]] = []
        self.events: list[dict[str, str]] = []
        self.sheet_url: str | None = None

    def add_event(self, message: str, level: str = "info") -> None:
        event = {
            "t": datetime.now().strftime("%H:%M:%S"),
            "msg": message,
            "level": level,
        }
        with self.lock:
            self.events.append(event)
            if len(self.events) > 60:
                del self.events[:-60]

    def set_stage(self, stage: str) -> None:
        with self.lock:
            self.stage = stage

    def add_volume(self, name: str, key: str) -> dict[str, Any]:
        volume = {
            "key": key,
            "name": name,
            "status": "expanding",  # expanding | ready
            "pages_total": 0,
            "pages_done": 0,
            "pages": [],  # 内部使用：[{"name","path"}]
        }
        with self.lock:
            self.volumes.append(volume)
            self.volumes_total = len(self.volumes)
        return volume

    def to_dict(self) -> dict[str, Any]:
        with self.lock:
            return {
                "id": self.id,
                "slot": self.slot,
                "name": self.original_name,
                "status": self.status,
                "stage": self.stage,
                "stage_label": STAGE_LABELS.get(self.stage, self.stage),
                "error": self.error,
                "created_at": self.created_at,
                "volumes_total": self.volumes_total,
                "volumes_expanded": self.volumes_expanded,
                "pages_total": self.pages_total,
                "pages_processed": self.pages_processed,
                "pages_ok": self.pages_ok,
                "pages_failed": self.pages_failed,
                "failed_pages": [dict(p) for p in self.failed_pages],
                "volumes": [
                    {
                        "name": v["name"],
                        "status": v["status"],
                        "pages_total": v["pages_total"],
                        "pages_done": v["pages_done"],
                    }
                    for v in self.volumes
                ],
                "events": list(self.events[-12:]),
                "sheet_url": self.sheet_url,
            }


def render_page_task(src_path: str, thumb_path: str,
                     volume_name: str, page_name: str) -> dict[str, Any]:
    """工位任务：解码一页 PNG 并出缩图。任何解码错误都包装成结果返回。"""
    try:
        imaging.render_thumbnail(src_path, thumb_path)
        return {
            "ok": True,
            "volume": volume_name,
            "page": page_name,
            "thumb": thumb_path,
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001 - 单页失败不能拖垮批次/工位
        return {
            "ok": False,
            "volume": volume_name,
            "page": page_name,
            "thumb": None,
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }


class JobManager:
    """持有全部批次任务与共享工位池。"""

    def __init__(self, data_dir: str | Path = "data", stations: int = 2) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.pool = StationPool(stations=stations, name_prefix="工位")
        self._jobs: dict[str, Job] = {}
        self._jobs_lock = threading.RLock()

    # -- 生命周期 -----------------------------------------------------------

    def create_job(self, original_name: str, slot: str | None = None) -> Job:
        job_id = uuid.uuid4().hex[:12]
        job = Job(job_id, slot, original_name, self.data_dir)
        job.dir.mkdir(parents=True, exist_ok=True)
        for directory in (job.outer_dir, job.volumes_dir, job.thumbs_dir):
            directory.mkdir(parents=True, exist_ok=True)
        with self._jobs_lock:
            self._jobs[job_id] = job
        job.add_event(f"已接收批次「{original_name}」，等待调度")
        return job

    def launch(self, job: Job) -> threading.Thread:
        thread = threading.Thread(
            target=self._run_batch, args=(job,),
            name=f"orchestrator-{job.id}", daemon=True,
        )
        thread.start()
        return thread

    def get(self, job_id: str) -> Job | None:
        with self._jobs_lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> list[Job]:
        with self._jobs_lock:
            return sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)

    def wait_job(self, job_id: str, timeout: float = 120.0,
                 poll: float = 0.05) -> Job:
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.get(job_id)
            if job is not None and job.status in TERMINAL_STATUSES:
                return job
            time.sleep(poll)
        raise TimeoutError(f"批次 {job_id} 在 {timeout}s 内未结束")

    def shutdown(self) -> None:
        self.pool.shutdown()

    # -- 编排 ---------------------------------------------------------------

    def _fail(self, job: Job, message: str) -> None:
        with job.lock:
            job.status = "failed"
            job.stage = "failed"
            job.error = message[:500]
        job.add_event(f"批次失败：{message}", level="error")

    def _run_batch(self, job: Job) -> None:
        try:
            self._orchestrate(job)
        except Exception as exc:  # noqa: BLE001 - 编排异常也要落到页面状态
            self._fail(job, f"{type(exc).__name__}: {exc}")

    def _orchestrate(self, job: Job) -> None:
        job.set_stage("checking")
        if not zipfile.is_zipfile(job.input_zip):
            raise ValueError("上传的文件不是有效的 ZIP 压缩包")

        # 1) 展开批次外层 ZIP（工位任务）。
        job.set_stage("expanding_batch")
        job.add_event("ZIP 校验通过，外层包送往工位展开")
        self.pool.submit(imaging.safe_extract_zip, job.input_zip, job.outer_dir).result()

        subzips = imaging.discover_subzips(job.outer_dir)

        # 兼容：外层包里没有子 ZIP 时，把外层直接当作一册（内含 PNG）。
        if not subzips:
            direct_pages = imaging.list_png_pages(job.outer_dir)
            if not direct_pages:
                raise ValueError("外层 ZIP 中既没有册级子 ZIP，也没有直接包含 PNG 页面")
            volume_name = Path(job.original_name).stem or "未命名册"
            volume = job.add_volume(volume_name, "v0")
            volume["pages"] = direct_pages
            volume["pages_total"] = len(direct_pages)
            with job.lock:
                job.pages_total += len(direct_pages)
                job.volumes_expanded = 1
                volume["status"] = "ready"
            job.add_event(f"未发现子 ZIP，按单册「{volume_name}」处理，共 {len(direct_pages)} 页")
            thumb_futures = self._dispatch_volume_pages(job, volume)
        else:
            job.add_event(f"外层包展开完成，发现 {len(subzips)} 个册级子 ZIP")
            job.set_stage("expanding_volumes")
            volume_futures: dict[Any, dict[str, Any]] = {}
            for index, (volume_name, subzip_path) in enumerate(subzips):
                key = f"v{index}"
                volume = job.add_volume(volume_name, key)
                dest = job.volumes_dir / key
                future = self.pool.submit(
                    imaging.expand_volume_zip, subzip_path, dest)
                volume_futures[future] = volume

            thumb_futures = []
            # 哪个子包先读完就先派哪一册的缩图，形成流水线。
            for future in as_completed(volume_futures):
                volume = volume_futures[future]
                try:
                    pages = future.result()
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(
                        f"册「{volume['name']}」的子 ZIP 展开失败："
                        f"{type(exc).__name__}: {exc}"
                    ) from exc
                volume["pages"] = pages
                volume["pages_total"] = len(pages)
                volume["status"] = "ready"
                with job.lock:
                    job.pages_total += len(pages)
                    job.volumes_expanded += 1
                job.add_event(
                    f"册「{volume['name']}」读取到 {len(pages)} 个 PNG 页，派发缩图任务"
                )
                thumb_futures.extend(self._dispatch_volume_pages(job, volume))

        # 2) 收集缩图结果。
        job.set_stage("rendering")
        for future, volume, page in thumb_futures:
            result = future.result()  # 任务内部已捕获解码异常，不会抛出
            with job.lock:
                job.pages_processed += 1
                volume["pages_done"] += 1
                if result["ok"]:
                    job.pages_ok += 1
                else:
                    job.pages_failed += 1
                    job.failed_pages.append({
                        "volume": result["volume"],
                        "page": result["page"],
                        "error": result["error"] or "解码失败",
                    })
                    job.add_event(
                        f"解码失败：{result['volume']}/{result['page']} — {result['error']}",
                        level="error",
                    )

        # 3) 任一页面失败：该批不出样张。
        if job.pages_failed > 0 or job.failed_pages:
            self._fail(
                job,
                f"{job.pages_failed} 个页面解码失败（详见失败页清单），本批不生成样张",
            )
            return
        if job.pages_total == 0:
            raise ValueError("所有册中都没有 PNG 扫描页，无法生成样张")

        # 4) 全部齐备 -> 排版合成（同样占用两个工位之一）。
        job.set_stage("composing")
        job.add_event("全部缩图齐备，按册名、页名排版样张")
        plan = [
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
        self.pool.submit(
            imaging.compose_sheet,
            batch_name=Path(job.original_name).stem,
            volumes=plan,
            out_path=job.sheet_path,
        ).result()

        job.sheet_url = f"/api/jobs/{job.id}/sheet"
        with job.lock:
            job.status = "done"
            job.stage = "done"
        job.add_event("样张 PNG 已生成，可在页面下载")

    def _dispatch_volume_pages(
        self, job: Job, volume: dict[str, Any]
    ) -> list[tuple[Any, dict[str, Any], dict[str, str]]]:
        """为一册的每一页投递缩图任务，返回 (future, volume, page) 列表。"""
        dispatched: list[tuple[Any, dict[str, Any], dict[str, str]]] = []
        for index, page in enumerate(volume["pages"]):
            thumb_path = job.thumbs_dir / f"{volume['key']}_{index:04d}.jpg"
            future = self.pool.submit(
                render_page_task,
                page["path"],
                str(thumb_path),
                volume["name"],
                page["name"],
            )
            dispatched.append((future, volume, page))
        return dispatched
