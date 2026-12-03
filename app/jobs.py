"""批次任务状态与编排。

一个“批次”对应网页上的一个 ZIP 提交槽位；批次内按册划分为若干子 ZIP。
编排流程（每个批次一个独立编排线程，不占用两个工位）：

1. 校验并展开批次外层 ZIP（工位任务）；
2. 发现册级子 ZIP，逐个投递“展开子包”工位任务，读到一个子包就立刻
   把其中每页 PNG 的缩图任务派到同一工位池（流水线）；
3. 收集全部缩图结果：任一页解码失败 -> 记录册名/页名/原因，
   该批进入“待补传”状态（不生成样张，但可以按册/页补传 PNG）；
4. 全部成功 -> 把样张合成也作为工位任务投递，完成后提供下载。

坏页补传（每批额外一个常驻的补传编排线程，同样不占工位）：

- 排版员对“待补传”批次按 ``册名 + 页名`` 补传 PNG，补传的渲染任务与
  解压/合成共用同一个两工位池；不同页可并行，同一页只认“最后受理”的文件；
- 同一页反复补传时，较早受理、较晚才跑完的渲染结果一律作废（epoch 纪元号），
  已成功的其它页缩图直接沿用，不重新解码；
- 所有坏页最后受理的文件都成功出缩图后，自动投递样张合成；合成期间若又
  受理补传，正在合成的样张立即作废（combo 纪元号），等新缩图齐备后重新合成；
- 合成成功后批次变为 ``done``，沿用原批次号与原下载链接。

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
from typing import Any, Callable

from . import imaging
from .pool import StationPool

TERMINAL_STATUSES = {"done", "failed"}

# 仅结构性错误（非法 ZIP、子包损坏、整批没有 PNG 等）才是不可补传的 failed；
# 单页解码失败后批次进入 repair 状态，等待排版员按册/页补传。
STAGE_LABELS = {
    "queued": "排队中",
    "checking": "校验 ZIP",
    "expanding_batch": "展开批次外层包",
    "expanding_volumes": "展开各册子包",
    "rendering": "并行生成缩图",
    "composing": "排版样张 PNG",
    "repair_waiting": "等待补传坏页",
    "repair_rendering": "补传页生成缩图",
    "repair_composing": "补传齐备，重新排版样张",
    "done": "样张已完成",
    "failed": "处理失败",
}

# 补传页在前端轮询里的状态机。
# waiting：初次解码失败、尚无补传文件；queued：已受理补传、等待工位；
# rendering：工位渲染中；done/failed：本次受理的渲染结果。
REPAIR_STATUSES = ("waiting", "queued", "rendering", "done", "failed")


class RepairError(Exception):
    """补传受理失败：附带面向页面的 HTTP 状态码与中文原因。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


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
        self.repairs_dir = self.dir / "repairs"
        self.sheet_path = self.dir / "proof_sheet.png"

        self.lock = threading.RLock()
        # repair_cv 在 job.lock 之上提供等待/唤醒；补传受理与补传编排线程共用。
        self.repair_cv = threading.Condition(self.lock)
        self.status = "processing"  # processing | repair | done | failed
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

        # ---- 坏页补传状态 ----
        # key = f"{volume_key}:{page_index}"，与缩图文件名 v{i}_{j:04d}.jpg 一一对应。
        self.repairs: dict[str, dict[str, Any]] = {}
        self.repair_epoch = 0          # 每次受理补传自增；合成开始时的快照即本组合成纪元
        self.combo_generation = 0      # 已开始的样张合成代号（0 表示尚未合成过）
        self.combo_active = False      # 当前是否有合成任务在工位上执行
        self.combo_voided = False      # 当前合成是否已被合成期间的新补传作废
        self.repair_thread: threading.Thread | None = None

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
                "repairable": self.status == "repair",
                "repairs": [
                    {
                        "key": rec["key"],
                        "volume": rec["volume"],
                        "page": rec["page"],
                        "status": rec["status"],
                        "error": rec.get("error"),
                        "attempts": rec["attempts"],
                        "updated_at": rec["updated_at"],
                    }
                    for rec in sorted(self.repairs.values(), key=lambda r: r["key"])
                ],
                "composing": self.combo_active,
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
    """持有全部批次任务与共享工位池。

    ``render_fn`` 仅用于自测注入受控的缩图任务（制造交错/晚到场景），
    生产环境默认走 :func:`render_page_task`。
    """

    def __init__(self, data_dir: str | Path = "data", stations: int = 2,
                 render_fn: Callable[..., dict[str, Any]] | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.pool = StationPool(stations=stations, name_prefix="工位")
        self.render_fn = render_fn or render_page_task
        self._jobs: dict[str, Job] = {}
        self._jobs_lock = threading.RLock()

    # -- 生命周期 -----------------------------------------------------------

    def create_job(self, original_name: str, slot: str | None = None) -> Job:
        job_id = uuid.uuid4().hex[:12]
        job = Job(job_id, slot, original_name, self.data_dir)
        job.dir.mkdir(parents=True, exist_ok=True)
        for directory in (job.outer_dir, job.volumes_dir, job.thumbs_dir,
                          job.repairs_dir):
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

    def wait_status(self, job_id: str, statuses: set[str],
                    timeout: float = 120.0, poll: float = 0.02) -> Job:
        """等待批次进入指定状态集合（repair 不是终态，单靠 wait_job 等不到）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.get(job_id)
            if job is not None and job.status in statuses:
                return job
            time.sleep(poll)
        raise TimeoutError(
            f"批次 {job_id} 在 {timeout}s 内未进入 {sorted(statuses)}"
        )

    def wait_repair_quiet(self, job: Job, timeout: float = 30.0) -> None:
        """等待补传渲染/合成队列排空：没有 queued/在途渲染且没有在途合成。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with job.lock:
                busy_render = any(
                    r["status"] in ("queued", "rendering")
                    for r in job.repairs.values()
                )
                if not busy_render and not job.combo_active:
                    return
            time.sleep(0.02)
        raise TimeoutError("补传任务在超时时间内未排空")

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
        for future, volume, page, page_index in thumb_futures:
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
                        "volume_key": volume["key"],
                        "page_index": page_index,
                    })
                    job.add_event(
                        f"解码失败：{result['volume']}/{result['page']} — {result['error']}",
                        level="error",
                    )

        if job.pages_total == 0:
            raise ValueError("所有册中都没有 PNG 扫描页，无法生成样张")

        # 3) 任一页面失败：不合成、不终结，进入“待补传”，由补传编排线程接手。
        if job.pages_failed > 0 or job.failed_pages:
            self._enter_repair(
                job,
                f"{job.pages_failed} 个页面解码失败，可按册/页补传 PNG 后用原批次号出样张",
            )
            return

        # 4) 全部齐备 -> 排版合成（同样占用两个工位之一）。
        self._compose_current_sheet(job)
        with job.lock:
            if job.status == "processing":
                job.status = "done"
                job.stage = "done"
                job.sheet_url = f"/api/jobs/{job.id}/sheet"
        if job.status == "done":
            job.add_event("样张 PNG 已生成，可在页面下载")

    def _compose_current_sheet(self, job: Job) -> bool:
        """按当前所有缩图（好页沿用、坏页用补传结果覆盖）投递一次合成。

        返回合成是否仍然有效：``False`` 表示合成期间受理了新补传、样张已作废。
        等待工位任务期间不持有 ``job.lock``，补传受理可以在合成进行中即时登记
        并把本组合成标记作废。
        """
        with job.lock:
            plan = self._build_sheet_plan(job)
            job.combo_generation += 1
            generation = job.combo_generation
            job.combo_active = True
            job.combo_voided = False
            job.stage = (
                "repair_composing" if job.status == "repair" else "composing"
            )
        job.add_event("全部缩图齐备，按册名、页名排版样张")
        future = self.pool.submit(
            imaging.compose_sheet,
            batch_name=Path(job.original_name).stem,
            volumes=plan,
            out_path=job.sheet_path,
        )
        future.result()  # 不持锁等待：合成期间 accept_repair 可即时作废本组合成
        with job.lock:
            job.combo_active = False
            if job.combo_voided:
                # 合成期间又受理了补传：样张作废（文件删除，下载链接保持但返回 409）。
                job.combo_voided = False
                job.sheet_url = None
                try:
                    job.sheet_path.unlink(missing_ok=True)
                except OSError:
                    pass
                job.stage = "repair_rendering"
                job.add_event(
                    f"第 {generation} 组合成期间受理了新的补传，本次样张已作废，"
                    "等新缩图齐备后重新出图",
                    level="error",
                )
                return False
            job.sheet_url = f"/api/jobs/{job.id}/sheet"
            return True

    def _build_sheet_plan(self, job: Job) -> list[dict[str, Any]]:
        """构造排版计划：每个缩图路径固定为 thumbs/v{册}_{页:04d}.jpg。

        补传成功的缩图与原好页缩图写在同一路径，因此好页天然沿用、无需重渲染。
        """
        return [
            {
                "name": volume["name"],
                "pages": [
                    {
                        "name": page["name"],
                        "thumb": str(
                            job.thumbs_dir / f"{volume['key']}_{i:04d}.jpg"
                        ),
                    }
                    for i, page in enumerate(volume["pages"])
                ],
            }
            for volume in job.volumes
        ]

    def _enter_repair(self, job: Job, message: str) -> None:
        """初次解码出现坏页：建立逐页补传记录并启动补传编排线程。"""
        with job.lock:
            for failed in job.failed_pages:
                key = f"{failed['volume_key']}:{failed['page_index']}"
                if key in job.repairs:
                    continue
                job.repairs[key] = {
                    "key": key,
                    "volume": failed["volume"],
                    "page": failed["page"],
                    "volume_key": failed["volume_key"],
                    "page_index": failed["page_index"],
                    "status": "waiting",
                    "error": failed["error"],
                    "attempts": 0,
                    "epoch": 0,
                    "pending_path": None,
                    "thumb_path": str(
                        job.thumbs_dir
                        / f"{failed['volume_key']}_{failed['page_index']:04d}.jpg"
                    ),
                    "updated_at": datetime.now().strftime("%H:%M:%S"),
                }
            job.status = "repair"
            job.stage = "repair_waiting"
            job.error = message[:500]
            if job.repair_thread is None:
                thread = threading.Thread(
                    target=self._run_repair_loop, args=(job,),
                    name=f"repair-{job.id}", daemon=True,
                )
                job.repair_thread = thread
                thread.start()
        job.add_event(f"进入待补传：{message}", level="error")

    # -- 坏页补传 -----------------------------------------------------------

    def accept_repair(self, job_id: str, volume_name: str, page_name: str,
                      upload: Any) -> dict[str, Any]:
        """受理一个坏页补传 PNG（HTTP 层调用）。

        同一页重复补传时只登记最后受理的文件，并作废旧纪元的在途渲染；
        若样张正在合成，立即作废本组合成。返回更新后的补传记录。
        """
        job = self.get(job_id)
        if job is None:
            raise RepairError("批次不存在", 404)
        filename = Path(getattr(upload, "filename", "") or "").name
        if not filename:
            raise RepairError("未收到补传文件", 400)
        if not filename.lower().endswith(".png"):
            raise RepairError("补传只接受 .png 文件", 400)

        with job.lock:
            if job.status not in ("repair",):
                if job.status == "done":
                    raise RepairError("该批次样张已发布，不能再补传", 409)
                if job.status == "processing":
                    raise RepairError("批次仍在初次处理中，请处理结束后再补传", 409)
                raise RepairError("该批次为结构性失败，不支持按页补传", 409)
            target = None
            for rec in job.repairs.values():
                if rec["volume"] == volume_name and rec["page"] == page_name:
                    target = rec
                    break
            if target is None:
                raise RepairError(
                    f"该批次没有失败页「{volume_name}/{page_name}」，无需补传", 404
                )

            job.repair_epoch += 1
            epoch = job.repair_epoch
            target["epoch"] = epoch
            target["attempts"] += 1
            target["status"] = "queued"
            target["error"] = None
            target["updated_at"] = datetime.now().strftime("%H:%M:%S")
            pending = (
                job.repairs_dir
                / f"{target['volume_key']}_{target['page_index']:04d}"
                / f"epoch_{epoch}.png"
            )
            pending.parent.mkdir(parents=True, exist_ok=True)
            target["pending_path"] = str(pending)
            if job.combo_active and not job.combo_voided:
                job.combo_voided = True
                job.sheet_url = None
                job.add_event(
                    f"合成期间受理补传 {volume_name}/{page_name}，正在合成的样张将作废",
                    level="error",
                )

            # 文件必须在持锁状态下落盘并登记后再唤醒补传线程，
            # 否则工位任务可能在文件写完前被派发（FileNotFound 竞态）。
            upload.save(pending)
            job.stage = "repair_rendering"
            job.repair_cv.notify_all()
            snapshot = dict(target)
        job.add_event(
            f"已受理补传（第 {target['attempts']} 次）：{volume_name}/{page_name}"
        )
        return snapshot

    def _run_repair_loop(self, job: Job) -> None:
        """补传编排线程：受理即派发、全齐即合成，直到出样张或批次终结。

        关键约束：等待工位任务（渲染/合成）期间绝不持有 ``job.lock``，
        否则排版员在合成期间的补传受理会被整段任务阻塞，无法及时作废在途样张。
        """
        try:
            while True:
                with job.lock:
                    self.repair_cv_wait_for(
                        job,
                        lambda: job.status != "repair"
                        or any(r["status"] == "queued" for r in job.repairs.values()),
                    )
                    if job.status != "repair":
                        return
                    queued = [
                        rec for rec in job.repairs.values()
                        if rec["status"] == "queued"
                    ]
                    if not queued:
                        continue
                    # 快照在途任务信息；同一页只派发最后受理（epoch 最大）的文件。
                    dispatched: list[tuple[Any, dict[str, Any], int]] = []
                    for rec in queued:
                        epoch = rec["epoch"]
                        src = rec["pending_path"]
                        thumb = rec["thumb_path"]
                        rec["status"] = "rendering"
                        future = self.pool.submit(
                            self.render_fn,
                            src,
                            thumb,
                            rec["volume"],
                            rec["page"],
                        )
                        dispatched.append((future, rec, epoch))
                    job.stage = "repair_rendering"

                # 锁外等待渲染结果，避免阻塞其它页的受理与轮询。
                for future, rec, epoch in dispatched:
                    result = future.result()
                    self._apply_repair_result(job, rec, epoch, result)

                with job.lock:
                    if job.status != "repair":
                        return
                    if any(r["status"] == "queued" for r in job.repairs.values()):
                        continue  # 等待期间又受理了新补传，下一轮派发
                    if any(r["status"] != "done" for r in job.repairs.values()):
                        job.stage = "repair_waiting"
                        continue  # 还有失败页未补传成功
                # 合成必须在锁外进行：合成期间 accept_repair 才能即时作废本组合成。
                effective = self._compose_current_sheet(job)
                if not effective:
                    continue  # 合成被新补传作废，等新缩图后重新合成
                with job.lock:
                    if job.status != "repair":
                        return
                    job.status = "done"
                    job.stage = "done"
                    job.error = None
                    job.add_event("坏页补传齐备，样张已用原批次号重新发布")
                return
        except Exception as exc:  # noqa: BLE001 - 编排异常落到页面状态
            with job.lock:
                if job.status == "repair":
                    job.status = "failed"
                    job.stage = "failed"
                    job.error = f"补传编排异常：{type(exc).__name__}: {exc}"[:500]
            job.add_event(
                f"补传编排异常：{type(exc).__name__}: {exc}", level="error"
            )

    @staticmethod
    def repair_cv_wait_for(job: Job, predicate: Callable[[], bool],
                           timeout: float = 0.5) -> None:
        """带超时的 Condition 等待，避免通知丢失时永久挂起。"""
        deadline = time.time() + timeout
        while not predicate():
            remaining = deadline - time.time()
            if remaining <= 0:
                return
            job.repair_cv.wait(timeout=remaining)

    def _apply_repair_result(self, job: Job, rec: dict[str, Any],
                             epoch: int, result: dict[str, Any]) -> None:
        """落一次补传渲染结果；过期纪元（更早受理、更晚完成）一律作废。"""
        with job.lock:
            if job.status not in ("repair",):
                return
            if rec["epoch"] != epoch:
                job.add_event(
                    f"补传结果作废（已有更新的受理）：{rec['volume']}/{rec['page']}",
                    level="error",
                )
                return
            if result["ok"]:
                rec["status"] = "done"
                rec["error"] = None
                rec["updated_at"] = datetime.now().strftime("%H:%M:%S")
                job.add_event(
                    f"补传缩图完成：{rec['volume']}/{rec['page']}", level="ok"
                )
            else:
                rec["status"] = "failed"
                rec["error"] = result["error"] or "解码失败"
                rec["updated_at"] = datetime.now().strftime("%H:%M:%S")
                job.add_event(
                    f"补传解码失败：{rec['volume']}/{rec['page']} — {rec['error']}",
                    level="error",
                )

    def _dispatch_volume_pages(
        self, job: Job, volume: dict[str, Any]
    ) -> list[tuple[Any, dict[str, Any], dict[str, str], int]]:
        """为一册的每一页投递缩图任务，返回 (future, volume, page, page_index)。"""
        dispatched: list[tuple[Any, dict[str, Any], dict[str, str], int]] = []
        for index, page in enumerate(volume["pages"]):
            thumb_path = job.thumbs_dir / f"{volume['key']}_{index:04d}.jpg"
            future = self.pool.submit(
                self.render_fn,
                page["path"],
                str(thumb_path),
                volume["name"],
                page["name"],
            )
            dispatched.append((future, volume, page, index))
        return dispatched
