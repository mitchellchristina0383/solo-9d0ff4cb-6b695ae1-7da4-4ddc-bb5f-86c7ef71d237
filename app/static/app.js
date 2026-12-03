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

  const STATUS_TEXT = {
    processing: "处理中",
    repair: "待补传",
    done: "已完成",
    failed: "失败",
  };
  const REPAIR_STATUS_TEXT = {
    waiting: "等待补传",
    queued: "已受理排队",
    rendering: "补传缩图中",
    done: "补传成功",
    failed: "补传失败",
  };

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

    const repairPanel = h("div", "repair-panel");
    repairPanel.hidden = true;
    const repairTitle = h("h3", "", "坏页补传（按册 / 页补传 PNG，原批次号不变）");
    const repairList = h("ul", "repair-list");
    const repairHint = h("p", "repair-hint");
    repairHint.textContent = "同一页可反复补传，只认最后受理的文件；所有坏页补传缩图齐备后自动出样张，下载链接不变。";
    repairPanel.append(repairTitle, repairList, repairHint);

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

    card.append(head, stageLine, track, stats, volumeList, repairPanel, batchError, sheetBlock, log);
    card._refs = {
      statusPill, spinner, stageText, bar, pagesStat, volStat,
      volumeList, repairPanel, repairList, batchError, sheetBlock,
      dlBtn, openBtn, img, log,
    };
    card._repairRows = new Map();
    cards.set(job.id, card);
    return card;
  }

  // ---------- 坏页补传面板 ----------
  function ensureRepairRow(card, repair) {
    let row = card._repairRows.get(repair.key);
    if (row) return row;
    row = h("li", "repair-row");
    row.dataset.key = repair.key;

    const head = h("div", "repair-row-head");
    const ref = h("span", "page-ref", "【" + repair.volume + "】" + repair.page);
    const badge = h("span", "repair-badge");
    head.append(ref, badge);

    const reason = h("p", "repair-reason");
    reason.hidden = true;

    const actions = h("div", "repair-actions");
    const fileInput = h("input", "repair-file");
    fileInput.type = "file";
    fileInput.accept = ".png,image/png";
    const fileLabel = h("span", "repair-file-label", "未选择 PNG");
    const uploadBtn = h("button", "btn btn-repair", "补传此页 PNG");
    uploadBtn.type = "button";
    const msg = h("span", "repair-msg");
    actions.append(fileInput, fileLabel, uploadBtn, msg);

    fileInput.addEventListener("change", () => {
      const f = fileInput.files && fileInput.files[0];
      if (!f) {
        fileLabel.textContent = "未选择 PNG";
        return;
      }
      if (!/\.png$/i.test(f.name)) {
        fileLabel.textContent = "只接受 .png 文件";
        fileInput.value = "";
        return;
      }
      fileLabel.textContent = f.name + "（" + (f.size / 1024).toFixed(1) + " KB）";
    });
    uploadBtn.addEventListener("click", () => submitRepair(card, repair, fileInput, uploadBtn, msg));

    row.append(head, reason, actions);
    card._refs.repairList.appendChild(row);
    card._repairRows.set(repair.key, row);
    row._refs = { badge, reason, fileInput, fileLabel, uploadBtn, msg };
    return row;
  }

  async function submitRepair(card, repair, fileInput, uploadBtn, msg) {
    const file = fileInput.files && fileInput.files[0];
    if (!file) {
      msg.textContent = "请先选择 PNG";
      msg.className = "repair-msg err";
      return;
    }
    const fd = new FormData();
    fd.append("volume", repair.volume);
    fd.append("page", repair.page);
    fd.append("png", file);
    uploadBtn.disabled = true;
    uploadBtn.textContent = "上传中…";
    msg.textContent = "正在受理补传…";
    msg.className = "repair-msg";
    try {
      const resp = await fetch("/api/jobs/" + card.dataset.jobId + "/repairs", {
        method: "POST",
        body: fd,
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || ("补传失败（HTTP " + resp.status + "）"));
      msg.textContent = "已受理，等待工位出缩图";
      msg.className = "repair-msg ok";
      fileInput.value = "";
      card._refs.repairList.querySelector('[data-key="' + cssEscape(repair.key) + '"] .repair-file-label')
        .textContent = "未选择 PNG";
      refreshJobs();
    } catch (err) {
      msg.textContent = String(err.message || err);
      msg.className = "repair-msg err";
    } finally {
      uploadBtn.disabled = false;
      uploadBtn.textContent = "补传此页 PNG";
    }
  }

  function cssEscape(value) {
    if (window.CSS && typeof window.CSS.escape === "function") {
      return window.CSS.escape(value);
    }
    return String(value).replace(/[^a-zA-Z0-9_-]/g, (ch) => "\\" + ch);
  }

  function renderRepairPanel(card, job) {
    const r = card._refs;
    const repairs = job.repairs || [];
    if (repairs.length === 0) {
      r.repairPanel.hidden = true;
      return;
    }
    // repair：面板常驻；done：保留最后一次补传结果（成功徽标、控件禁用）但收起面板。
    const visible = job.status === "repair" ||
      (job.status === "processing" && repairs.length > 0);
    r.repairPanel.hidden = !visible;
    repairs.forEach((repair) => {
      const row = ensureRepairRow(card, repair);
      const rr = row._refs;
      rr.badge.className = "repair-badge " + repair.status;
      rr.badge.textContent = REPAIR_STATUS_TEXT[repair.status] || repair.status;
      if (repair.status === "failed" && repair.error) {
        rr.reason.hidden = false;
        rr.reason.textContent = "失败原因：" + repair.error +
          (repair.attempts ? "（已补传 " + repair.attempts + " 次，可再次补传）" : "");
      } else if (repair.status === "waiting" && repair.attempts === 0) {
        const initial = (job.failed_pages || []).find(
          (p) => p.volume === repair.volume && p.page === repair.page
        ) || {};
        rr.reason.hidden = false;
        rr.reason.textContent = "初次解码失败原因：" + (initial.error || "解码失败");
      } else {
        rr.reason.hidden = true;
        rr.reason.textContent = "";
      }
      // 出样张后禁用补传控件
      const locked = job.status !== "repair";
      rr.uploadBtn.disabled = locked;
      rr.fileInput.disabled = locked;
    });
  }

  function renderCard(job) {
    const card = ensureCard(job);
    const r = card._refs;
    card.classList.remove("status-processing", "status-repair", "status-done", "status-failed");
    card.classList.add("status-" + job.status);

    r.statusPill.className = "status-pill " + job.status;
    r.statusPill.textContent = STATUS_TEXT[job.status] || job.status;
    r.spinner.style.display =
      job.status === "processing" || job.status === "repair" ? "inline-block" : "none";
    if (job.status === "done") {
      r.stageText.textContent = "样张已生成";
    } else if (job.status === "failed") {
      r.stageText.textContent = "批次已失败";
    } else if (job.status === "repair" && job.composing) {
      r.stageText.textContent = "正在合成样张（期间补传会作废旧样张）…";
    } else {
      r.stageText.textContent = (job.stage_label || job.stage) + "…";
    }

    // 进度条：以页处理数为主，尚未读到页数时给一个初始宽度。
    let pct = 0;
    if (job.pages_total > 0) {
      pct = Math.min(100, Math.round((job.pages_processed / job.pages_total) * 100));
    } else if (job.status === "done") {
      pct = 100;
    } else {
      pct = 6;
    }
    // 待补传时按补传完成度展示后半段进度。
    if (job.status === "repair" && job.repairs && job.repairs.length > 0) {
      const doneRepairs = job.repairs.filter((p) => p.status === "done").length;
      const repairPct = Math.round((doneRepairs / job.repairs.length) * 100);
      pct = Math.max(pct, repairPct);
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

    // 坏页补传面板（含每个坏页的进度、失败原因与补传控件）
    renderRepairPanel(card, job);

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
