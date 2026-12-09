/* Core Framebuffer Cropper — vanilla JS, no external dependencies. */
(function () {
  "use strict";

  const CATEGORIES = [
    { key: "readable", label: "可读", color: "#22c55e", bg: "rgba(34,197,94,0.12)",
      desc: "选区中在 core 里完整可读、已裁入成品的字节" },
    { key: "not_dumped", label: "未转储", color: "#0ea5e9", bg: "rgba(14,165,233,0.12)",
      desc: "属于映射段但 core 未转储（p_filesz < p_memsz）" },
    { key: "truncated", label: "断尾缺失", color: "#ef4444", bg: "rgba(239,68,68,0.12)",
      desc: "程序头声明了数据，但上传文件断尾、对应字节缺失" },
    { key: "unmapped", label: "无映射", color: "#64748b", bg: "rgba(100,116,139,0.16)",
      desc: "不在任何 PT_LOAD 内存区间内的地址" },
  ];
  const CAT_MAP = Object.fromEntries(CATEGORIES.map(c => [c.key, c]));

  const $ = (id) => document.getElementById(id);
  const els = {
    form: $("cropForm"), fileInput: $("fileInput"), dropzone: $("dropzone"),
    pickBtn: $("pickBtn"), fileChip: $("fileChip"), fileName: $("fileName"),
    fileSize: $("fileSize"), fileRemove: $("fileRemove"),
    startInput: $("startInput"), sizeInput: $("sizeInput"),
    submitBtn: $("submitBtn"), resetBtn: $("resetBtn"),
    btnLabel: document.querySelector("#submitBtn .btn-label"),
    btnSpinner: document.querySelector("#submitBtn .btn-spinner"),
    progressWrap: $("progressWrap"), progressFill: $("progressFill"),
    progressText: $("progressText"),
    errorBox: $("errorBox"), errorTitle: $("errorTitle"),
    errorMessage: $("errorMessage"), errorDetail: $("errorDetail"),
    resultSection: $("resultSection"), resultMeta: $("resultMeta"),
    statGrid: $("statGrid"), rangeBar: $("rangeBar"), barScale: $("barScale"),
    legend: $("legend"), rangeTabs: $("rangeTabs"), rangePanels: $("rangePanels"),
    artifactName: $("artifactName"), artifactSub: $("artifactSub"),
    downloadBtn: $("downloadBtn"), copyLinkBtn: $("copyLinkBtn"),
    gdbSnippet: $("gdbSnippet"), copyGdbBtn: $("copyGdbBtn"),
    artifactDiskBytes: $("artifactDiskBytes"), artifactSizeBytes: $("artifactSizeBytes"),
    artifactDiskBlocks: $("artifactDiskBlocks"),
    storeTotalBytes: $("storeTotalBytes"), storeTotalDisk: $("storeTotalDisk"),
    storeCount: $("storeCount"), storeFree: $("storeFree"),
    historyBody: $("historyBody"), refreshHistoryBtn: $("refreshHistoryBtn"),
    healthDot: $("healthDot"), healthText: $("healthText"),
    toast: $("toast"),
    liveBody: $("liveBody"), idleTimeoutInput: $("idleTimeoutInput"),
    saveIdleBtn: $("saveIdleBtn"), disableIdleBtn: $("disableIdleBtn"),
    idleState: $("idleState"),
  };

  let selectedFile = null;
  let lastResult = null;
  let activeTab = "readable";
  let tooltipEl = null;

  // --------------------------------------------------------------- utilities
  function formatBytes(n) {
    if (n == null || Number.isNaN(Number(n))) return "—";
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let v = Number(n), i = 0;
    while (Math.abs(v) >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return i === 0 ? `${v} B` : `${v.toFixed(v >= 100 ? 0 : v >= 10 ? 1 : 2)} ${units[i]}`;
  }

  function formatInt(n) {
    return Number(n).toLocaleString("en-US");
  }

  function hexToBig(s) {
    if (typeof s === "number") return BigInt(Math.trunc(s));
    let t = String(s).trim();
    if (t.toLowerCase().startsWith("0x")) t = t.slice(2);
    if (!t) return 0n;
    return BigInt("0x" + t);
  }

  function escapeHtml(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (ch) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
    ));
  }

  function showToast(msg) {
    els.toast.textContent = msg;
    els.toast.classList.add("show");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => els.toast.classList.remove("show"), 2200);
  }

  function scrollToResult() {
    try {
      if (els.resultSection && typeof els.resultSection.scrollIntoView === "function") {
        els.resultSection.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    } catch (_) { /* scrolling is a nicety; never break rendering */ }
  }

  async function copyText(text, okMsg) {
    try {
      await navigator.clipboard.writeText(text);
      showToast(okMsg || "已复制到剪贴板");
    } catch (e) {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); showToast(okMsg || "已复制到剪贴板"); }
      catch (_) { showToast("复制失败，请手动选择文本"); }
      document.body.removeChild(ta);
    }
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d)) return iso;
    const p = (x) => String(x).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ` +
           `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  // --------------------------------------------------------------- file pick
  function setFile(file) {
    if (!file) { selectedFile = null; els.fileChip.hidden = true; els.fileInput.value = ""; return; }
    selectedFile = file;
    els.fileName.textContent = file.name;
    els.fileName.title = file.name;
    els.fileSize.textContent = formatBytes(file.size);
    els.fileChip.hidden = false;
  }

  els.pickBtn.addEventListener("click", () => els.fileInput.click());
  els.dropzone.addEventListener("click", (e) => {
    if (e.target.closest(".file-chip")) return;
    els.fileInput.click();
  });
  els.dropzone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); els.fileInput.click(); }
  });
  els.fileInput.addEventListener("change", () => setFile(els.fileInput.files[0] || null));
  els.fileRemove.addEventListener("click", (e) => { e.stopPropagation(); setFile(null); });

  ["dragenter", "dragover"].forEach((ev) =>
    els.dropzone.addEventListener(ev, (e) => {
      e.preventDefault(); els.dropzone.classList.add("dragover");
    }));
  ["dragleave", "drop"].forEach((ev) =>
    els.dropzone.addEventListener(ev, (e) => {
      e.preventDefault(); els.dropzone.classList.remove("dragover");
    }));
  els.dropzone.addEventListener("drop", (e) => {
    const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) setFile(f);
  });

  els.resetBtn.addEventListener("click", () => {
    setFile(null);
    els.startInput.value = "";
    els.sizeInput.value = "";
    els.errorBox.hidden = true;
    els.resultSection.hidden = true;
    lastResult = null;
    setBusy(false);
  });

  // --------------------------------------------------------------- submit
  function setBusy(busy) {
    els.submitBtn.disabled = busy;
    els.btnLabel.textContent = busy ? "正在处理…" : "分析范围并裁取 core";
    els.btnSpinner.hidden = !busy;
    els.progressWrap.hidden = !busy;
    if (!busy) { els.progressFill.style.width = "0%"; els.progressText.textContent = ""; }
    els.healthDot.className = "dot " + (busy ? "busy" : "ok");
    if (busy) els.healthText.textContent = "处理中…";
  }

  function showError(payload, httpStatus) {
    els.resultSection.hidden = true;
    els.errorBox.hidden = false;
    const code = payload && payload.error ? payload.error : "UNKNOWN";
    els.errorTitle.textContent = `处理被拒绝（${code}${httpStatus ? " · HTTP " + httpStatus : ""}）`;
    els.errorMessage.textContent = (payload && payload.message) || "服务器返回了无法解析的响应。";
    if (payload && payload.detail && Object.keys(payload.detail).length) {
      els.errorDetail.hidden = false;
      els.errorDetail.textContent = JSON.stringify(payload.detail, null, 2);
    } else {
      els.errorDetail.hidden = true;
    }
    els.healthDot.className = "dot bad";
    els.healthText.textContent = "上次处理被拒绝";
  }

  function submitForm(e) {
    e.preventDefault();
    els.errorBox.hidden = true;

    if (!selectedFile) {
      showError({ error: "NO_FILE", message: "请先选择要上传的 Linux x86-64 ELF core 文件。" }, 400);
      return;
    }
    const start = els.startInput.value.trim();
    const size = els.sizeInput.value.trim();
    if (!start) { showError({ error: "BAD_PARAMS", message: "请填写缓冲区起始地址（如 0x7f1234560000）。" }, 400); return; }
    if (!size) { showError({ error: "BAD_PARAMS", message: "请填写选区字节数（如 8388608）。" }, 400); return; }

    const fd = new FormData();
    fd.append("start", start);
    fd.append("size", size);
    fd.append("core", selectedFile, selectedFile.name);

    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/process");
    setBusy(true);
    els.progressText.textContent = "正在上传文件…";
    els.progressFill.style.width = "2%";

    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable) {
        const pct = Math.min(92, Math.round((ev.loaded / ev.total) * 100));
        els.progressFill.style.width = pct + "%";
        els.progressText.textContent = `正在上传 ${formatBytes(ev.loaded)} / ${formatBytes(ev.total)}`;
      }
    };
    xhr.upload.onload = () => {
      els.progressFill.style.width = "94%";
      els.progressText.textContent = "上传完成，服务端正在解析头表、分类范围并流式裁取…";
    };
    xhr.onload = () => {
      setBusy(false);
      let data = null;
      try { data = JSON.parse(xhr.responseText); } catch (_) { /* ignore */ }
      if (xhr.status >= 200 && xhr.status < 300 && data && data.ok) {
        els.progressFill.style.width = "100%";
        renderResult(data);
        loadHistory();
        loadStorage();
      } else {
        if (data && data.error === "UPLOAD_IDLE_TIMEOUT") {
          data.message = data.message
            || "上传空闲超时：服务端在时限内没有收到新字节，已结束接收并释放暂存空间，本任务不出片。";
        }
        showError(data || { error: "HTTP_" + xhr.status, message: xhr.responseText.slice(0, 800) }, xhr.status);
        loadHistory();
      }
    };
    xhr.onerror = () => {
      setBusy(false);
      showError({ error: "NETWORK", message: "无法连接服务端，请确认应用已启动（默认 http://localhost:8080）。" }, 0);
    };
    xhr.send(fd);
  }
  els.form.addEventListener("submit", submitForm);

  // --------------------------------------------------------------- rendering
  function renderResult(data) {
    lastResult = data;
    els.errorBox.hidden = true;
    els.resultSection.hidden = false;

    const req = data.request || {};
    const src = data.source || {};
    const s = data.summary || {};
    els.resultMeta.innerHTML =
      `源文件 <b>${escapeHtml(src.name || req.source_name || "—")}</b>` +
      ` · 源大小 <b>${formatBytes(src.size_bytes)}</b> (${formatInt(src.size_bytes || 0)} B)` +
      ` · 程序头 <b>${src.phnum}</b> 项（PT_LOAD ${src.pt_load_count} / PT_NOTE ${src.pt_note_segment_count}）` +
      ` · 线程 NT_PRSTATUS <b>${src.prstatus_count}</b> 个` +
      `<br>选区 <b>${escapeHtml(req.start_hex)}</b> ~ <b>${escapeHtml(req.end_hex)}</b>` +
      `（不含 end）· <b>${formatInt(req.size)}</b> 字节` +
      ` · 处理耗时 ${data.elapsed_ms} ms · 任务 <span class="mono">${data.job_id.slice(0, 12)}…</span>`;

    // stat cards
    const stats = [
      { key: "selection_bytes", label: "选区总字节", value: s.selection_bytes, color: "#38bdf8", sub: req.size_hex },
      { key: "readable_bytes", label: "可读（已裁入）", value: s.readable_bytes, color: CAT_MAP.readable.color, sub: `${s.readable_runs} 个连续段` },
      { key: "not_dumped_bytes", label: "未转储", value: s.not_dumped_bytes, color: CAT_MAP.not_dumped.color, sub: "映射但无数据" },
      { key: "truncated_bytes", label: "断尾缺失", value: s.truncated_bytes, color: CAT_MAP.truncated.color, sub: "文件截断" },
      { key: "unmapped_bytes", label: "无映射", value: s.unmapped_bytes, color: CAT_MAP.unmapped.color, sub: "无 PT_LOAD" },
    ];
    els.statGrid.innerHTML = stats.map((st) => `
      <div class="stat" style="--cat-color:${st.color}">
        <div class="stat-label">${st.label}</div>
        <div class="stat-value">${formatBytes(st.value)}<span class="stat-unit">${formatInt(st.value)} B</span></div>
        <div class="stat-sub">${escapeHtml(st.sub || "")}</div>
      </div>`).join("");

    renderBar(data);
    renderLegend();
    renderTabsAndTables(data);
    renderArtifact(data);
    renderStorage(data.storage);

    scrollToResult();
  }

  function renderBar(data) {
    const req = data.request || {};
    const selStart = hexToBig(req.start_hex || req.start);
    const selSize = hexToBig(req.size_hex || req.size);
    const totalPermille = 1000n;
    els.rangeBar.innerHTML = "";

    const all = [];
    CATEGORIES.forEach((cat) => {
      (data.ranges[cat.key] || []).forEach((r) => {
        all.push({ cat: cat.key, start: hexToBig(r.start_hex || r.start),
                   end: hexToBig(r.end_hex || r.end), range: r });
      });
    });
    all.sort((a, b) => (a.start < b.start ? -1 : a.start > b.start ? 1 : 0));

    all.forEach((item) => {
      const leftPm = Number(((item.start - selStart) * totalPermille) / selSize);
      const widthPm = Number(((item.end - item.start) * totalPermille) / selSize);
      const block = document.createElement("div");
      block.className = `range-block ${item.cat}`;
      block.style.left = (leftPm / 10) + "%";
      block.style.width = Math.max(0.15, widthPm / 10) + "%";
      block.dataset.cat = item.cat;
      block.dataset.tip =
        `${CAT_MAP[item.cat].label}\n${item.range.start_hex} ~ ${item.range.end_hex}\n` +
        `长度 ${formatInt(item.range.length)} 字节（${formatBytes(item.range.length)}）`;
      block.addEventListener("mouseenter", (e) => showTip(block.dataset.tip, e));
      block.addEventListener("mousemove", moveTip);
      block.addEventListener("mouseleave", hideTip);
      els.rangeBar.appendChild(block);
    });

    // axis ticks: start / quarter / half / 3-quarter / end
    const ticks = [0n, selSize / 4n, selSize / 2n, (selSize * 3n) / 4n, selSize];
    els.barScale.innerHTML = "";
    ticks.forEach((off, i) => {
      const t = document.createElement("span");
      t.className = "bar-tick";
      t.style.left = (Number((off * 1000n) / selSize) / 10) + "%";
      t.textContent = "0x" + (selStart + off).toString(16);
      if (i === 0) t.style.transform = "translateX(0)";
      if (i === ticks.length - 1) t.style.transform = "translateX(-100%)";
      els.barScale.appendChild(t);
    });
  }

  function renderLegend() {
    els.legend.innerHTML = CATEGORIES.map((c) => `
      <span class="legend-item"><span class="swatch ${c.key}"></span>${c.label}
        <span style="color:var(--text-faint)">${c.desc}</span></span>`).join("");
  }

  function renderTabsAndTables(data) {
    els.rangeTabs.innerHTML = "";
    els.rangePanels.innerHTML = "";
    CATEGORIES.forEach((cat) => {
      const ranges = (data.ranges[cat.key] || []);
      const tab = document.createElement("button");
      tab.type = "button";
      tab.className = "range-tab" + (cat.key === activeTab ? " active" : "");
      tab.style.setProperty("--cat-color", cat.color);
      tab.style.setProperty("--cat-bg", cat.bg);
      tab.setAttribute("role", "tab");
      tab.innerHTML = `<span class="dot" style="width:9px;height:9px;border-radius:3px;background:${cat.color};display:inline-block"></span>` +
        `${cat.label}<span class="count">${ranges.length}</span>`;
      tab.addEventListener("click", () => {
        activeTab = cat.key;
        els.rangeTabs.querySelectorAll(".range-tab").forEach((t) => t.classList.remove("active"));
        tab.classList.add("active");
        els.rangePanels.querySelectorAll(".range-panel").forEach((p) =>
          p.classList.toggle("active", p.dataset.cat === cat.key));
      });
      els.rangeTabs.appendChild(tab);

      const panel = document.createElement("div");
      panel.className = "range-panel" + (cat.key === activeTab ? " active" : "");
      panel.dataset.cat = cat.key;
      const rows = ranges.map((r, i) => `
        <tr>
          <td class="num">${i + 1}</td>
          <td class="addr">${r.start_hex}</td>
          <td class="addr">${r.end_hex}<span style="color:var(--text-faint)">（不含）</span></td>
          <td class="num">${formatInt(r.length)}</td>
          <td class="num">${formatBytes(r.length)}</td>
          <td class="num" style="color:var(--text-faint)">+${formatInt(r.offset)}</td>
        </tr>`).join("");
      panel.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead><tr>
              <th>#</th><th>起始地址</th><th>结束地址（不含）</th>
              <th style="text-align:right">长度（字节）</th><th style="text-align:right">人类可读</th>
              <th style="text-align:right">相对选区偏移</th>
            </tr></thead>
            <tbody>${rows || `<tr><td colspan="6" class="empty-cell">选区内没有${cat.label}范围</td></tr>`}</tbody>
          </table>
        </div>`;
      els.rangePanels.appendChild(panel);
    });
  }

  function renderArtifact(data) {
    const a = data.artifact || {};
    els.artifactName.textContent = a.filename || "cropped.core";
    els.artifactSub.textContent =
      `含 ${a.pt_load_count} 个 PT_LOAD 可读段 · 原样保留 ${a.note_segment_count} 个 PT_NOTE（线程寄存器）`;
    els.downloadBtn.href = a.download_url || data.download_url || "#";
    els.downloadBtn.setAttribute("download", a.filename || "cropped.core");
    els.copyLinkBtn.dataset.url = window.location.origin + (a.download_url || data.download_url);

    els.artifactDiskBytes.textContent = formatBytes(a.disk_bytes);
    els.artifactSizeBytes.textContent = `${formatInt(a.size_bytes)} B（${formatBytes(a.size_bytes)}）`;
    els.artifactDiskBlocks.textContent = `${formatInt(a.disk_bytes / 512)} 块 × 512 B`;

    const startHex = (data.request && data.request.start_hex) || "0x0";
    const endHex = (data.request && data.request.end_hex) || "0x0";
    const firstReadable = (data.ranges.readable && data.ranges.readable[0]);
    const probeAddr = firstReadable ? firstReadable.start_hex : startHex;
    els.gdbSnippet.textContent =
      `# 单独用 GDB 打开成品（不依赖原件）\n` +
      `gdb -q -nx -batch ${a.filename || "cropped.core"} \\\n` +
      `  -ex 'info threads' \\\n` +
      `  -ex 'thread apply all info registers' \\\n` +
      `  -ex 'x/16gx ${probeAddr}'\n\n` +
      `# 选区范围：${startHex} ~ ${endHex}；可读首段：${probeAddr}`;
  }

  function renderStorage(st) {
    if (!st) return;
    els.storeTotalBytes.textContent = `${formatInt(st.total_bytes)} B（${formatBytes(st.total_bytes)}）`;
    els.storeTotalDisk.textContent = `${formatInt(st.total_disk_bytes)} B（${formatBytes(st.total_disk_bytes)}）`;
    els.storeCount.textContent = `${st.artifact_count} 个`;
    els.storeFree.textContent = st.filesystem_free_bytes != null
      ? `${formatBytes(st.filesystem_free_bytes)} 可用` : "—";
  }

  // --------------------------------------------------------------- tooltip
  function ensureTooltip() {
    if (!tooltipEl) {
      tooltipEl = document.createElement("div");
      tooltipEl.id = "barTooltip";
      document.body.appendChild(tooltipEl);
    }
    return tooltipEl;
  }
  function showTip(text, e) {
    const t = ensureTooltip();
    t.textContent = text;
    t.style.display = "block";
    moveTip(e);
  }
  function moveTip(e) {
    if (!tooltipEl) return;
    const pad = 14;
    let x = e.clientX + pad, y = e.clientY + pad;
    const rect = tooltipEl.getBoundingClientRect();
    if (x + rect.width > window.innerWidth - 8) x = e.clientX - rect.width - pad;
    if (y + rect.height > window.innerHeight - 8) y = e.clientY - rect.height - pad;
    tooltipEl.style.left = x + "px";
    tooltipEl.style.top = y + "px";
  }
  function hideTip() { if (tooltipEl) tooltipEl.style.display = "none"; }

  // --------------------------------------------------------------- history
  async function loadHistory() {
    try {
      const resp = await fetch("/api/jobs", { cache: "no-store" });
      if (!resp.ok) return;
      const data = await resp.json();
      renderHistory(data.jobs || []);
      renderStorage(data.storage);
    } catch (_) { /* offline / server restarted */ }
  }

  function renderHistory(jobs) {
    if (!jobs.length) {
      els.historyBody.innerHTML = `<tr><td colspan="6" class="empty-cell">暂无处理记录</td></tr>`;
      return;
    }
    els.historyBody.innerHTML = jobs.slice(0, 50).map((j) => {
      const req = j.request || {};
      const sel = req.start_hex
        ? `${escapeHtml(req.start_hex)}<br><span class="sel">${formatInt(req.size || 0)} B</span>`
        : (req.start_raw ? escapeHtml(`${req.start_raw} / ${req.size_raw}`) : "—");
      let status;
      let sizeCell;
      let action;
      if (j.status === "ok" && j.artifact) {
        status = `<span class="badge ok">成功出片</span>`;
        sizeCell = `<div class="mono">${formatBytes(j.artifact.size_bytes)}</div>
                    <div style="color:var(--text-faint);font-size:0.76rem">占盘 ${formatBytes(j.artifact.disk_bytes)}</div>`;
        action = `<a class="icon-link" href="${j.artifact.download_url || `/api/jobs/${j.job_id}/download`}" download="${escapeHtml(j.artifact.filename || "cropped.core")}">下载</a>`;
      } else if (j.status === "timeout") {
        const up = j.upload || {};
        const msg = (j.error && j.error.message) || "上传空闲超时，未出片";
        status = `<span class="badge timeout" title="${escapeHtml(msg)}">上传超时 · 不出片</span>`;
        sizeCell = `<span style="color:var(--text-faint)">已收 ${formatBytes(up.received_bytes || 0)}，无成品</span>`;
        action = `<span class="reason" title="${escapeHtml(msg)}">${escapeHtml(msg.slice(0, 40))}${msg.length > 40 ? "…" : ""}</span>`;
      } else {
        const code = (j.error && j.error.code) || "REJECTED";
        const msg = (j.error && j.error.message) || "处理被拒绝";
        status = `<span class="badge rejected" title="${escapeHtml(msg)}">拒绝 · ${escapeHtml(code)}</span>`;
        sizeCell = `<span style="color:var(--text-faint)">未生成成品</span>`;
        action = `<span class="reason" title="${escapeHtml(msg)}">${escapeHtml(msg.slice(0, 40))}${msg.length > 40 ? "…" : ""}</span>`;
      }
      return `<tr>
        <td style="white-space:nowrap">${fmtTime(j.created_at)}</td>
        <td style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(j.source_name || "")}">${escapeHtml(j.source_name || "—")}</td>
        <td>${sel}</td>
        <td>${status}</td>
        <td>${sizeCell}</td>
        <td>${action}</td>
      </tr>`;
    }).join("");
  }

  // --------------------------------------------------------------- storage / health
  async function loadStorage() {
    try {
      const resp = await fetch("/api/storage", { cache: "no-store" });
      if (resp.ok) {
        const data = await resp.json();
        renderStorage(data.storage);
      }
    } catch (_) { /* ignore */ }
  }

  async function checkHealth() {
    try {
      const resp = await fetch("/api/health", { cache: "no-store" });
      if (resp.ok) {
        els.healthDot.className = "dot ok";
        els.healthText.textContent = "服务正常";
      } else {
        els.healthDot.className = "dot bad";
        els.healthText.textContent = "服务异常";
      }
    } catch (_) {
      els.healthDot.className = "dot bad";
      els.healthText.textContent = "服务不可达";
    }
  }

  // --------------------------------------------------------------- buttons
  els.copyLinkBtn.addEventListener("click", () => {
    if (!lastResult) return;
    copyText(els.copyLinkBtn.dataset.url, "下载链接已复制（同一成品可重复下载）");
  });
  els.copyGdbBtn.addEventListener("click", () => copyText(els.gdbSnippet.textContent, "GDB 验证命令已复制"));
  els.refreshHistoryBtn.addEventListener("click", () => { loadHistory(); loadStorage(); showToast("记录已刷新"); });

  // Keep the download link honest if the page is opened from another host.
  els.downloadBtn.addEventListener("click", () => {
    // native navigation; nothing else needed
  });

  // --------------------------------------------------------------- init
  checkHealth();
  loadHistory();
  loadStorage();
  setInterval(checkHealth, 15000);

  // ----------------------------------------------------- live upload monitor
  const STAGE_LABELS = {
    receiving: "接收中（等待数据）",
    processing: "接收完成 · 正在裁取",
    ok: "完成出片",
    rejected: "已拒绝",
    timeout: "上传超时",
  };

  function fmtDuration(sec) {
    if (sec == null || Number.isNaN(Number(sec))) return "—";
    const v = Math.max(0, Number(sec));
    if (v < 60) return `${v.toFixed(v < 10 ? 1 : 0)} 秒`;
    const m = Math.floor(v / 60);
    const s = Math.round(v % 60);
    return `${m} 分 ${String(s).padStart(2, "0")} 秒`;
  }

  async function loadUploadSettings() {
    try {
      const resp = await fetch("/api/upload-settings", { cache: "no-store" });
      if (!resp.ok) return;
      const data = await resp.json();
      const st = data.settings || {};
      if (document.activeElement !== els.idleTimeoutInput) {
        els.idleTimeoutInput.value = st.idle_timeout_enabled
          ? String(Math.round(st.idle_timeout_seconds))
          : "";
      }
      if (st.idle_timeout_enabled) {
        els.idleState.textContent = `已启用 · ${fmtDuration(st.idle_timeout_seconds)}无新字节即超时（对在途上传生效）`;
        els.idleState.className = "idle-state on";
      } else {
        els.idleState.textContent = "已关闭 · 在途上传会持续等待数据";
        els.idleState.className = "idle-state off";
      }
    } catch (_) { /* offline */ }
  }

  async function saveIdleTimeout(value) {
    try {
      const resp = await fetch("/api/upload-settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ idle_timeout_seconds: value }),
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok || !data || !data.ok) {
        showToast((data && data.message) || "设置失败，请输入正数秒，或留空 / 0 关闭");
        return;
      }
      await loadUploadSettings();
      const st = data.settings || {};
      showToast(st.idle_timeout_enabled
        ? `空闲时限已设为 ${fmtDuration(st.idle_timeout_seconds)}，对在途上传立即生效`
        : "空闲时限已关闭，尚未超时的在途上传继续等待数据");
    } catch (_) {
      showToast("无法连接服务端，设置未生效");
    }
  }

  els.saveIdleBtn.addEventListener("click", () => {
    const raw = els.idleTimeoutInput.value.trim();
    if (raw === "") { saveIdleTimeout(null); return; }
    const secs = Number(raw);
    if (!Number.isFinite(secs) || secs <= 0) {
      showToast("请输入正数秒，或清空后点“关闭时限”");
      return;
    }
    saveIdleTimeout(secs);
  });
  els.disableIdleBtn.addEventListener("click", () => {
    els.idleTimeoutInput.value = "";
    saveIdleTimeout(null);
  });
  els.idleTimeoutInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); els.saveIdleBtn.click(); }
  });

  function renderLiveUploads(payload) {
    const list = (payload && payload.uploads) || [];
    if (!list.length) {
      els.liveBody.innerHTML =
        `<tr><td colspan="6" class="empty-cell">当前没有在途上传</td></tr>`;
      return;
    }
    // Active uploads first, then most recent finished ones.
    const order = { receiving: 0, processing: 1, ok: 2, rejected: 3, timeout: 4 };
    list.sort((a, b) => (order[a.stage] ?? 9) - (order[b.stage] ?? 9)
      || (b.started_at_epoch || 0) - (a.started_at_epoch || 0));
    els.liveBody.innerHTML = list.slice(0, 30).map((u) => {
      const stage = STAGE_LABELS[u.stage] || u.stage;
      const limit = u.idle_timeout_seconds;
      let idleClass = "";
      if (u.stage === "receiving" && limit) {
        if (u.idle_seconds >= limit) idleClass = "idle-danger";
        else if (u.idle_seconds >= limit * 0.7) idleClass = "idle-warn";
      }
      const bytesText = u.content_length
        ? `${formatInt(u.received_bytes)} / ${formatInt(u.content_length)} B`
          + (u.progress_fraction != null
             ? `（${Math.round(u.progress_fraction * 100)}%）` : "")
        : `${formatInt(u.received_bytes)} B`;
      const note = u.stage === "timeout"
        ? (u.message || "上传空闲超时，未出片")
        : (u.source_name || "—");
      return `<tr>
        <td class="mono-small" title="${escapeHtml(u.job_id)}">${escapeHtml(u.job_id.slice(0, 12))}…</td>
        <td><span class="stage-badge ${u.stage}">${escapeHtml(stage)}</span></td>
        <td class="num mono-small">${bytesText}</td>
        <td class="num ${idleClass}">${fmtDuration(u.idle_seconds)}${
          limit ? ` <span style="color:var(--text-faint)">/ 限 ${fmtDuration(limit)}</span>` : ""
        }</td>
        <td class="num">${fmtDuration(u.elapsed_seconds)}</td>
        <td style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"
            title="${escapeHtml(note)}">${escapeHtml(note)}</td>
      </tr>`;
    }).join("");
  }

  async function loadLiveUploads() {
    try {
      const resp = await fetch("/api/uploads", { cache: "no-store" });
      if (!resp.ok) return;
      const data = await resp.json();
      renderLiveUploads(data);
    } catch (_) { /* offline: keep last table */ }
  }

  loadUploadSettings();
  loadLiveUploads();
  setInterval(loadUploadSettings, 5000);
  setInterval(loadLiveUploads, 1500);
})();
