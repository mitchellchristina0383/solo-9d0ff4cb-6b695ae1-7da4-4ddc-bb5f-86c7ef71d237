"""Flask 渲染页与 JSON API。

路由：
- ``GET  /``                     上传与进度页面；
- ``POST /api/batches``          一次 multipart 提交两批 ZIP（字段 batch_a / batch_b，均可缺省）；
- ``GET  /api/jobs``             全部批次状态（轮询）；
- ``GET  /api/jobs/<id>``        单个批次状态；
- ``POST /api/jobs/<id>/repairs``  按册名/页名补传一个坏页 PNG（字段 volume / page / png）；
- ``GET  /api/jobs/<id>/sheet``  下载/预览该批样张 PNG（``?dl=1`` 强制附件下载）；
- ``GET  /api/health``           健康检查与工位占用。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request, send_file

from .jobs import JobManager, RepairError


def create_app(data_dir: str | Path | None = None,
               stations: int | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = int(
        os.environ.get("MAX_UPLOAD_BYTES", str(2 * 1024 * 1024 * 1024))
    )

    data_dir = data_dir or os.environ.get("DATA_DIR", str(Path.cwd() / "data"))
    stations = stations or int(os.environ.get("STATIONS", "2"))
    manager = JobManager(data_dir=data_dir, stations=stations)
    app.extensions["job_manager"] = manager

    @app.get("/")
    def index() -> str:
        return render_template("index.html")

    @app.get("/api/health")
    def health() -> Any:
        return jsonify(
            ok=True,
            stations=manager.pool.stations,
            active=manager.pool.active_count(),
            queued=manager.pool.queue_size(),
            peak_active=manager.pool.peak_active,
        )

    @app.get("/api/jobs")
    def list_jobs() -> Any:
        return jsonify(jobs=[job.to_dict() for job in manager.list_jobs()])

    @app.get("/api/jobs/<job_id>")
    def get_job(job_id: str) -> Any:
        job = manager.get(job_id)
        if job is None:
            return jsonify(error="批次不存在"), 404
        return jsonify(job.to_dict())

    @app.post("/api/batches")
    def submit_batches() -> Any:
        slots: dict[str, dict[str, str] | None] = {}
        for slot, field in (("a", "batch_a"), ("b", "batch_b")):
            upload = request.files.get(field)
            if upload is None or not upload.filename:
                slots[slot] = None
                continue
            # 磁盘上统一存 input.zip；原始名只用于展示与下载命名，去掉任何路径成分。
            original_name = Path(upload.filename).name or f"batch-{slot}.zip"
            if not original_name.lower().endswith(".zip"):
                return jsonify(
                    error=f"批次{slot.upper()} 的文件「{original_name}」不是 .zip"
                ), 400
            job = manager.create_job(original_name, slot=slot)
            upload.save(job.input_zip)
            manager.launch(job)
            slots[slot] = {"id": job.id, "name": original_name, "slot": slot}

        if all(value is None for value in slots.values()):
            return jsonify(error="请至少选择一个批次 ZIP 后再提交"), 400
        return jsonify(jobs=slots), 201

    @app.post("/api/jobs/<job_id>/repairs")
    def upload_repair(job_id: str) -> Any:
        """按册名 + 页名补传一个坏页 PNG；同一页重复补传只认最后受理的文件。"""
        volume_name = (request.form.get("volume") or "").strip()
        page_name = (request.form.get("page") or "").strip()
        if not volume_name or not page_name:
            return jsonify(error="请同时指定册名（volume）与页名（page）"), 400
        upload = request.files.get("png")
        if upload is None or not upload.filename:
            return jsonify(error="请选择要补传的 .png 文件（字段名 png）"), 400
        try:
            record = manager.accept_repair(job_id, volume_name, page_name, upload)
        except RepairError as exc:
            return jsonify(error=exc.message), exc.status_code
        job = manager.get(job_id)
        payload = {"repair": record}
        if job is not None:
            payload["job"] = job.to_dict()
        return jsonify(payload), 202

    @app.get("/api/jobs/<job_id>/sheet")
    def download_sheet(job_id: str) -> Any:
        job = manager.get(job_id)
        if job is None:
            return jsonify(error="批次不存在"), 404
        if job.status != "done" or not job.sheet_path.is_file():
            hint = "样张尚未生成"
            if job.status == "repair":
                hint = "坏页尚未全部补传成功，样张暂不可用（原下载链接保持不变）"
            elif job.combo_active:
                hint = "样张正在重新合成，请稍候"
            return jsonify(error=hint), 409
        as_attachment = request.args.get("dl") == "1"
        download_name = f"{Path(job.original_name).stem}_缩略样张.png"
        return send_file(
            job.sheet_path,
            mimetype="image/png",
            as_attachment=as_attachment,
            download_name=download_name,
            max_age=0,
        )

    @app.errorhandler(413)
    def too_large(_error: Any) -> Any:
        return jsonify(error="上传文件超过大小限制（默认单请求 2GB）"), 413

    @app.errorhandler(404)
    def not_found(_error: Any) -> Any:
        return jsonify(error="资源不存在"), 404

    return app


app = create_app()


if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        threaded=True,
    )
