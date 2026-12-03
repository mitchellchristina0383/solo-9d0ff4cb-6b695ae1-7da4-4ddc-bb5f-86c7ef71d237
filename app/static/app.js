/* 扫描册页缩略样张工具 —— 页面交互（无构建步骤，原生 JS） */
(function () {
  "use strict";

  const POLL_MS = 1000;

  const form = document.getElementById("batch-form");
  const submitBtn = document.getElementById("submit-btn");
  const formMsg = document.getElementById("form-msg");
  const grid = document.getElementById("jobs-grid");
  const emptyHint = document.getElementById("empty-hint");
  const refreshBtn = document.getElementById("refresh-btn");
  const stationActive = document.getElementById("station-active");

  const STATUS_TEXT = { processing: "处理中", done: "已完成", failed: "失败" };

  // ---------- 文件选择 / 拖拽 ----------
  function bindSlot(slot) {
    const input = document.getElementById("batch_" + slot);
    const label = document.getElementById("drop-" + slot);
    const fileLabel = document.getElementById("file-" + slot);

    function refreshLabel() {
      if (input.files && input.files.length > 0) {
        const f = input.files[0];
        fileLabel.textContent = f.name + "（" + (f.size / 1024 / 1024).toFixed(2) + " MB）";
        fileLabel.classList.add("picked");
      } else {
        fileLabel.textContent = "未选择文件";
        fileLabel.classList.remove("picked");
      }
    }

    input.addEventListener("change", refreshLabel);

    ["dragenter", "dragover"].forEach((evt) =>
      label.addEventListener(evt, (e) => {
        e.preventDefault();
        label.classList.add("dragover");
      })
    );
    ["dragleave", "drop"].forEach((evt) =>
      label.addEventListener(evt, (e) => {
        e.preventDefault();
        label.classList.remove("dragover");
      })
    );
    label.addEventListener("drop", (e) => {
      const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (!file) return;
      if (!/\.zip$/i.test(file.name)) {
        showFormMsg("批次 " + slot.toUpperCase() + " 只能选择 .zip 文件", false);
        return;
      }
      try {
        const dt = new DataTransfer();
        dt.items.add(file);
        input.files = dt.files;
        refreshLabel();
      } catch (err) {
        fileLabel.textContent = file.name;
        fileLabel.classList.add("picked");
      }
    });
  }
  bindSlot("a");
  bindSlot("b");

  function showFormMsg(text, ok) {
    formMsg.textContent = text || "";
    formMsg.classList.toggle("ok", !!ok);
  }

  // ---------- 提交 ----------
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(form);
    const hasA = fd.get("batch_a") && fd.get("batch_a").size > 0;
    const hasB = fd.get("batch_b") && fd.get("batch_b").size > 0;
    if (!hasA && !hasB) {
      showFormMsg("请至少选择一个批次 ZIP", false);
      return;
    }
    submitBtn.disabled = true;
    submitBtn.textContent = "提交中…";
    showFormMsg("正在上传并创建批次任务…", true);
    try {
      const resp = await fetch("/api/batches", { method: "POST", body: fd });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(data.error || ("提交失败（HTTP " + resp.status + "）"));
      }
      const created = Object.values(data.jobs || {}).filter(Boolean);
      showFormMsg("已提交 " + created.length + " 个批次，下方卡片开始显示进度", true);
      form.reset();
      document.getElementById("file-a").textContent = "未选择文件";
      document.getElementById("file-b").textContent = "未选择文件";
      document.getElementById("file-a").classList.remove("picked");
      document.getElementById("file-b").classList.remove("picked");
      refreshJobs();
    } catch (err) {
      showFormMsg(String(err.message || err), false);
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = "同时提交所选批次";
    }
  });

  refreshBtn.addEventListener("click", refreshJobs);

  // ---------- 轻量 DOM  helper ----------
  function h(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  // ---------- 批次卡片（按 job id 复用，避免样张图片重复加载） ----------
  const cards = new Map();

  function ensureCard(job) {
    let card = cards.get(job.id);
    if (card) return card;
    card = h("article", "job-card");
    card.dataset.jobId = job.id;

    const head = h("div", "job-head");
    const titleBox = h("div", "job-title");
    const name = h("div", "name", job.name);
    const meta = h("div", "meta", "任务 " + job.id);
    titleBox.append(name, meta);

    const headRight = h("div", "");
    headRight.style.display = "flex";
    headRight.style.gap = "8px";
    headRight.style.alignItems = "center";
    const slotPill = h("span", "slot-pill " + (job.slot || "none"),
      job.slot ? "批次 " + job.slot.toUpperCase() : "批次");
    const statusPill = h("span", "status-pill " + job.status, STATUS_TEXT[job.status] || job.status);
    headRight.append(slotPill, statusPill);
    head.append(titleBox, headRight);

    const stageLine = h("div", "stage-line");
    const spinner = h("span", "spinner");
    const stageText = h("span", "stage-text");
    stageLine.append(spinner, stageText);

    const track = h("div", "progress-track");
    const bar = h("div", "progress-bar");
    track.appendChild(bar);
    const stats = h("div", "progress-stats");
    const pagesStat = h("span", "pages-stat");
    const volStat = h("span", "vol-stat");
    stats.append(pagesStat, volStat);

    const volumeList = h("div", "volume-list");

    const errorPanel = h("div", "error-panel");
    errorPanel.hidden = true;
    const errorTitle = h("h3", "", "解码失败页面（本批不出样张）");
    const failedList = h("ul", "failed-list");
    errorPanel.append(errorTitle, failedList);

    const batchError = h("p", "batch-error");
    batchError.hidden = true;

    const sheetBlock = h("div", "sheet-block");
    sheetBlock.hidden = true;
    const sheetActions = h("div", "sheet-actions");
    const dlBtn = h("a", "btn btn-download", "⬇ 下载样张 PNG");
    dlBtn.rel = "noopener";
    const openBtn = h("a", "btn btn-open", "在新标签页查看");
    openBtn.target = "_blank";
    openBtn.rel = "noopener";
    sheetActions.append(dlBtn, openBtn);
    const previewWrap = h("div", "sheet-preview-wrap");
    const img = h("img", "sheet-preview");
    img.alt = "批次「" + job.name + "」的缩略图样张";
    previewWrap.appendChild(img);
    sheetBlock.append(sheetActions, previewWrap);

    const log = h("ul", "event-log");

    card.append(head, stageLine, track, stats, volumeList, errorPanel, batchError, sheetBlock, log);
    card._refs = {
      statusPill, spinner, stageText, bar, pagesStat, volStat,
      volumeList, errorPanel, failedList, batchError, sheetBlock,
      dlBtn, openBtn, img, log,
    };
    cards.set(job.id, card);
    return card;
  }

  function renderCard(job) {
    const card = ensureCard(job);
    const r = card._refs;
    card.classList.remove("processing", "done", "failed");
    card.classList.add(job.status);

    r.statusPill.className = "status-pill " + job.status;
    r.statusPill.textContent = STATUS_TEXT[job.status] || job.status;
    r.spinner.style.display = job.status === "processing" ? "inline-block" : "none";
    r.stageText.textContent = job.status === "processing"
      ? (job.stage_label || job.stage) + "…"
      : (job.status === "done" ? "样张已生成" : "批次已失败");

    // 进度条：以页处理数为主，尚未读到页数时给一个初始宽度。
    let pct = 0;
    if (job.pages_total > 0) {
      pct = Math.min(100, Math.round((job.pages_processed / job.pages_total) * 100));
    } else if (job.status === "done") {
      pct = 100;
    } else {
      pct = 6;
    }
    r.bar.style.width = pct + "%";
    r.bar.className = "progress-bar" + (job.status === "done" ? " done" : job.status === "failed" ? " failed" : "");

    r.pagesStat.textContent = job.pages_total
      ? "页面 " + job.pages_processed + " / " + job.pages_total +
        (job.pages_failed ? "（失败 " + job.pages_failed + "）" : "")
      : "页面 0 / 0（正在读取子包）";
    r.volStat.textContent = "册 " + job.volumes_expanded + " / " + job.volumes_total;

    // 册列表
    r.volumeList.innerHTML = "";
    if (job.volumes.length === 0) {
      r.volumeList.appendChild(h("div", "volume-row", "正在发现册级子 ZIP…"));
    } else {
      job.volumes.forEach((v) => {
        const row = h("div", "volume-row");
        const left = h("span", "v-name", "📚 " + v.name);
        const right = h("span", "");
        right.style.display = "flex";
        right.style.gap = "8px";
        right.style.alignItems = "center";
        const count = h("span", "v-count", v.pages_total + " 页 · 缩图 " + v.pages_done);
        const vStatus = h("span", "v-status " + v.status,
          v.status === "ready" ? "子包已展开" : "展开中");
        right.append(count, vStatus);
        row.append(left, right);
        r.volumeList.appendChild(row);
      });
    }

    // 失败页清单
    if (job.failed_pages.length > 0) {
      r.errorPanel.hidden = false;
      r.failedList.innerHTML = "";
      job.failed_pages.forEach((p) => {
        const li = h("li");
        li.appendChild(h("span", "page-ref", "【" + p.volume + "】" + p.page));
        li.appendChild(h("span", "err-msg", p.error || "解码失败"));
        r.failedList.appendChild(li);
      });
    } else {
      r.errorPanel.hidden = true;
    }

    if (job.status === "failed" && job.error) {
      r.batchError.hidden = false;
      r.batchError.textContent = "✖ " + job.error;
    } else {
      r.batchError.hidden = true;
      r.batchError.textContent = "";
    }

    // 样张
    if (job.status === "done" && job.sheet_url) {
      r.sheetBlock.hidden = false;
      r.dlBtn.href = job.sheet_url + "?dl=1";
      r.openBtn.href = job.sheet_url;
      if (r.img.dataset.loaded !== job.sheet_url) {
        r.img.src = job.sheet_url;
        r.img.dataset.loaded = job.sheet_url;
      }
    } else {
      r.sheetBlock.hidden = true;
    }

    // 事件日志
    r.log.innerHTML = "";
    (job.events || []).slice().reverse().forEach((ev) => {
      const li = h("li", ev.level === "error" ? "error" : ev.level === "ok" ? "ok" : "");
      li.appendChild(h("span", "t", ev.t || ""));
      li.appendChild(document.createTextNode(ev.msg || ""));
      r.log.appendChild(li);
    });

    return card;
  }

  // ---------- 轮询 ----------
  async function refreshJobs() {
    let data;
    try {
      const resp = await fetch("/api/jobs", { cache: "no-store" });
      data = await resp.json();
    } catch (err) {
      return; // 网络抖动下一轮再试
    }
    const jobs = data.jobs || [];
    emptyHint.style.display = jobs.length ? "none" : "";
    const seen = new Set();
    jobs.forEach((job) => {
      const card = renderCard(job);
      seen.add(job.id);
      grid.appendChild(card); // API  newest-first；append 保持顺序，已存在则移动
    });
    // 移除已不存在的卡片（一般不会发生）
    cards.forEach((card, id) => {
      if (!seen.has(id)) {
        card.remove();
        cards.delete(id);
      }
    });
  }

  async function refreshHealth() {
    try {
      const resp = await fetch("/api/health", { cache: "no-store" });
      const data = await resp.json();
      stationActive.textContent = String(data.active);
    } catch (err) { /* 忽略 */ }
  }

  refreshJobs();
  refreshHealth();
  setInterval(refreshJobs, POLL_MS);
  setInterval(refreshHealth, 2000);

  // ---------- 样张灯箱 ----------
  const lightbox = h("div", "lightbox");
  const lightImg = h("img");
  lightbox.appendChild(lightImg);
  document.body.appendChild(lightbox);
  lightbox.addEventListener("click", () => lightbox.classList.remove("open"));
  grid.addEventListener("click", (e) => {
    if (e.target.classList && e.target.classList.contains("sheet-preview")) {
      lightImg.src = e.target.src;
      lightbox.classList.add("open");
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") lightbox.classList.remove("open");
  });
})();
