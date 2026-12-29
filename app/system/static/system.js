/* system.js — non-plugin system pages (system-monitor / system-logs /
 *              base-config / compute-config / discovery / power / coprocessor).
 *
 * Extracted from the legacy monolithic app.js during the v0.4 plugin refactor.
 * Each section preserves its original semantics; only the bootstrap (refresh-btn
 * click + hashchange routing) is rewritten so it integrates with framework.js.
 *
 * Loaded eagerly via <script src="/static/system/system.js" defer> in
 * index.html.template. No DemoGuard interaction — system pages don't have
 * background tasks.
 */

(function () {
  "use strict";

const API_PREFIX = "/api";
const DEFAULT_PAGE = "system-monitor";

async function fetchVersion() {
  try {
    const r = await fetch("/api/versions");
    if (!r.ok) return;
    const data = await r.json();
    const el = document.getElementById("brand-version");
    if (el && data && data.wdnwebui) el.textContent = "v" + data.wdnwebui;
    if (data && typeof data === "object") {
      document.querySelectorAll(".brand-component-version[data-component]").forEach((node) => {
        const key = node.getAttribute("data-component");
        const v = data[key];
        if (v == null) {
          node.textContent = "missing";
          node.setAttribute("data-missing", "true");
        } else {
          node.textContent = "v" + v;
          node.removeAttribute("data-missing");
        }
      });
    }
  } catch (_) { /* ignore */ }
}

function showError(target, msg) {
  target.textContent = "请求失败: " + msg;
}

function setBar(id, pct, warnAt = 70, critAt = 90) {
  const el = document.getElementById(id);
  if (!el) return;
  el.style.width = (pct == null ? 0 : Math.min(100, Math.max(0, pct))) + "%";
  el.classList.remove("warn", "crit");
  if (pct != null) {
    if (pct >= critAt) el.classList.add("crit");
    else if (pct >= warnAt) el.classList.add("warn");
  }
}

function fmtBytes(mb) {
  if (mb == null) return "--";
  if (mb >= 1024) return (mb / 1024).toFixed(2) + " GB";
  return mb.toFixed(1) + " MB";
}

// 字节 → 可读体积（模型下载进度用；注意 fmtBytes 收的是 **MB**）
function fmtSizeBytes(n) {
  if (n == null) return "--";
  const v = Number(n);
  if (!isFinite(v)) return "--";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  let x = v;
  while (x >= 1024 && i < units.length - 1) { x /= 1024; i++; }
  return (i === 0 ? x.toFixed(0) : x.toFixed(2)) + " " + units[i];
}

// 秒 → 可读时长
function fmtDuration(sec) {
  if (sec == null || !isFinite(sec) || sec < 0) return "--";
  const s = Math.round(sec);
  if (s < 60) return s + " 秒";
  if (s < 3600) return Math.round(s / 60) + " 分钟";
  return (s / 3600).toFixed(1) + " 小时";
}

function fmtNum(n, digits = 1) {
  if (n == null) return "--";
  return Number(n).toFixed(digits);
}

function renderSystemMonitor(data) {
  const json = document.getElementById("data-system-monitor");
  json.textContent = JSON.stringify(data, null, 2);

  document.getElementById("system-monitor-time").textContent =
    data.collected_at ? "采集于 " + data.collected_at : "";

  const cpu = data.cpu || {};
  const cpuPct = cpu.percent;
  document.getElementById("cpu-percent").textContent =
    cpuPct == null ? "--" : fmtNum(cpuPct) + " %";
  setBar("cpu-bar", cpuPct);
  const cpuMeta = [];
  if (cpu.count) cpuMeta.push(cpu.count + " 核");
  if (cpu.load_avg) cpuMeta.push("load " + cpu.load_avg["1"] + " / " + cpu.load_avg["5"] + " / " + cpu.load_avg["15"]);
  document.getElementById("cpu-meta").textContent = cpuMeta.join(" · ") || "";

  const cores = document.getElementById("cpu-cores");
  cores.innerHTML = "";
  (cpu.per_core || []).forEach((v, i) => {
    const cell = document.createElement("div");
    cell.className = "core-cell";
    cell.textContent = "C" + i + "\n" + fmtNum(v, 0) + "%";
    if (v >= 90) cell.style.background = "#fee2e2";
    else if (v >= 70) cell.style.background = "#fef3c7";
    cores.appendChild(cell);
  });

  const mem = data.memory || {};
  document.getElementById("mem-percent").textContent =
    mem.percent == null ? "--" : fmtNum(mem.percent) + " %";
  setBar("mem-bar", mem.percent);
  document.getElementById("mem-meta").textContent =
    (mem.used_mb != null ? "已用 " + fmtBytes(mem.used_mb) : "已用 --") +
    " / " +
    (mem.total_mb != null ? fmtBytes(mem.total_mb) : "--");

  // 磁盘剩余（与内存并排第三格）
  const disk = data.disk || {};
  const diskEl = document.getElementById("disk-percent");
  const diskBar = document.getElementById("disk-bar");
  const diskMeta = document.getElementById("disk-meta");
  if (disk.available) {
    const usedPct = disk.percent == null ? null : Number(disk.percent);
    // 仍按"已用%"显示（与上方内存卡一致），让用户一眼看出"快满了"。
    diskEl.textContent = usedPct == null ? "--" : "已用 " + fmtNum(usedPct) + " %";
    setBar("disk-bar", usedPct);
    const freeTxt = disk.free_mb != null ? fmtBytes(disk.free_mb) : "--";
    const totalTxt = disk.total_mb != null ? fmtBytes(disk.total_mb) : "--";
    diskMeta.textContent =
      "剩余 " + freeTxt + " / " + totalTxt + " （" + (disk.path || "/") + "）";
  } else {
    diskEl.textContent = "offline";
    setBar("disk-bar", null);
    diskMeta.textContent = (disk.path || "/") + ": " + (disk.reason || "unavailable");
  }

  const npu = data.npu || {};
  const badge = document.getElementById("npu-badge");
  const msgEl = document.getElementById("npu-message");
  const grid = document.getElementById("npu-grid");
  const rawEl = document.getElementById("npu-raw");

  const thermal = data.thermal || {};
  const tBadge = document.getElementById("thermal-badge");
  const tMsgEl = document.getElementById("thermal-message");
  const tGrid = document.getElementById("thermal-grid");
  tBadge.classList.remove("ok", "warn", "err");
  const sensors = thermal.sensors || [];
  if (thermal.available && sensors.length) {
    tBadge.textContent = sensors.length + " 路温控 · 在线";
    tBadge.classList.add("ok");
    tMsgEl.classList.add("hidden");
  } else {
    tBadge.textContent = "offline";
    tBadge.classList.add("err");
    tMsgEl.classList.remove("hidden");
    tMsgEl.textContent = (thermal.source || "sysfs") + ": " + (thermal.reason || "no thermal sensors");
  }
  tGrid.innerHTML = "";
  if (!sensors.length) {
    const empty = document.createElement("div");
    empty.className = "thermal-empty";
    empty.textContent = "未检测到温控传感器";
    tGrid.appendChild(empty);
  } else {
    const SCALE_MIN = -40;
    const SCALE_MAX = 85;
    const SPAN = SCALE_MAX - SCALE_MIN;
    sensors.forEach(s => {
      const tempC = s.temp_c == null ? null : Number(s.temp_c);
      const card = document.createElement("div");
      let level = "ok";
      if (tempC != null) {
        if (tempC < 0) level = "cold";
        else if (tempC >= 85) level = "crit";
        else if (tempC >= 80) level = "hot";
        else if (tempC >= 70) level = "warn";
      }
      card.className = "thermal-card " + level;

      const head = document.createElement("div");
      head.className = "thermal-card-head";
      const label = document.createElement("span");
      label.className = "thermal-label";
      label.textContent = s.label || s.name || "--";
      label.title = s.label || s.name || "";
      const loc = document.createElement("span");
      loc.className = "thermal-loc";
      loc.textContent = s.name || "";
      loc.title = s.name || "";
      head.appendChild(label);
      head.appendChild(loc);
      card.appendChild(head);

      const val = document.createElement("div");
      val.className = "thermal-value";
      if (tempC == null) {
        val.textContent = "--";
      } else {
        const num = document.createElement("span");
        num.textContent = tempC.toFixed(1);
        val.appendChild(num);
        const unit = document.createElement("span");
        unit.className = "thermal-value-unit";
        unit.textContent = " °C";
        val.appendChild(unit);
      }
      card.appendChild(val);

      const bar = document.createElement("div");
      bar.className = "thermal-bar";
      const fill = document.createElement("div");
      fill.className = "thermal-bar-fill " + (level === "ok" ? "" : level);
      if (tempC != null) {
        const pct = Math.min(100, Math.max(0, (tempC - SCALE_MIN) / SPAN * 100));
        fill.style.width = pct + "%";
      }
      bar.appendChild(fill);
      const track = document.createElement("div");
      track.className = "thermal-bar-track";
      bar.appendChild(track);
      card.appendChild(bar);

      tGrid.appendChild(card);
    });
  }

  badge.classList.remove("ok", "warn", "err");
  if (npu.available && (npu.devices || []).length > 0) {
    badge.textContent = npu.devices.length + " device(s) · online";
    badge.classList.add("ok");
    msgEl.classList.add("hidden");
  } else {
    badge.textContent = "offline";
    badge.classList.add("err");
    msgEl.classList.remove("hidden");
    msgEl.textContent = (npu.source || "rknn3lite") + ": " + (npu.reason || "no devices");
  }
  rawEl.textContent = JSON.stringify(npu, null, 2);

  grid.innerHTML = "";
  const devices = npu.devices || [];
  if (!devices.length) {
    const empty = document.createElement("div");
    empty.className = "npu-empty";
    empty.textContent = "未检测到 NPU 设备";
    grid.appendChild(empty);
    return;
  }
  devices.forEach(d => {
    const tempC = d.temp_c == null ? null : Number(d.temp_c);
    const npuPct = d.npu_percent == null ? null : Number(d.npu_percent);
    const powerMw = d.power_mw == null ? null : Number(d.power_mw);
    const memUsed = d.mem_used_mb == null ? null : Number(d.mem_used_mb);
    const memTotal = d.mem_total_mb == null ? null : Number(d.mem_total_mb);
    const memPct = (memUsed != null && memTotal && memTotal > 0)
      ? Math.min(100, Math.max(0, (memUsed / memTotal) * 100))
      : null;

    // Card-level severity: error if temp >= 85 or NPU% saturated, warn if >= 70 / 80
    let level = "ok";
    if (tempC != null && tempC >= 85) level = "error";
    else if (tempC != null && tempC >= 75) level = "warn";
    else if (npuPct != null && npuPct >= 95) level = "warn";
    if (d.status && /error|fail|down|offline/i.test(d.status) && level === "ok") level = "error";

    const card = document.createElement("div");
    card.className = "npu-card" + (level === "ok" ? "" : " is-" + level);

    // --- head ---
    const head = document.createElement("div");
    head.className = "npu-card-head";
    const title = document.createElement("span");
    title.className = "npu-card-title";
    title.textContent = (d.id || "NPU") + " #" + d.index;
    head.appendChild(title);
    if (d.status) {
      const statusBadge = document.createElement("span");
      statusBadge.className = "badge " + (level === "ok" ? "ok" : (level === "warn" ? "warn" : "err"));
      statusBadge.textContent = d.status;
      head.appendChild(statusBadge);
    }
    const meta = document.createElement("span");
    meta.className = "npu-card-meta";
    meta.textContent = d.bus_id || "";
    meta.title = d.bus_id || "";
    head.appendChild(meta);
    card.appendChild(head);

    // --- 3-stat row ---
    const stats = document.createElement("div");
    stats.className = "npu-stats";
    const mkStat = (label, value, unit, level) => {
      const stat = document.createElement("div");
      stat.className = "npu-stat";
      const num = document.createElement("div");
      num.className = "npu-stat-num";
      const val = document.createElement("span");
      val.className = "npu-stat-value" + (level ? " is-" + level : "");
      if (value == null || Number.isNaN(value)) {
        val.textContent = "--";
      } else {
        val.textContent = fmtNum(value, Number.isInteger(value) ? 0 : 1);
      }
      num.appendChild(val);
      if (unit && value != null && !Number.isNaN(value)) {
        const u = document.createElement("span");
        u.className = "npu-stat-unit";
        u.textContent = unit;
        num.appendChild(u);
      }
      stat.appendChild(num);
      const lbl = document.createElement("span");
      lbl.className = "npu-stat-label";
      lbl.textContent = label;
      stat.appendChild(lbl);
      return stat;
    };
    let tempLevel = null;
    if (tempC != null) {
      if (tempC >= 85) tempLevel = "error";
      else if (tempC >= 75) tempLevel = "warn";
    }
    let npuLevel = null;
    if (npuPct != null && npuPct >= 95) npuLevel = "warn";
    stats.appendChild(mkStat("温度", tempC, "°C", tempLevel));
    stats.appendChild(mkStat("功率", powerMw == null ? null : powerMw / 1000, "W", null));
    stats.appendChild(mkStat("NPU 占用", npuPct, "%", npuLevel));
    card.appendChild(stats);

    // --- memory bar ---
    if (memUsed != null || memTotal != null) {
      const memBlock = document.createElement("div");
      memBlock.className = "npu-mem";
      const memMeta = document.createElement("div");
      memMeta.className = "npu-mem-meta";
      const memLabel = document.createElement("span");
      memLabel.innerHTML = "显存 <strong>" +
        (memUsed != null ? fmtNum(memUsed, 0) : "--") +
        " / " +
        (memTotal != null ? fmtNum(memTotal, 0) : "--") +
        "</strong> MB";
      memMeta.appendChild(memLabel);
      const memPctText = document.createElement("span");
      memPctText.textContent = memPct == null ? "--" : memPct.toFixed(0) + " %";
      memMeta.appendChild(memPctText);
      memBlock.appendChild(memMeta);

      const bar = document.createElement("div");
      bar.className = "npu-mem-bar";
      const fill = document.createElement("div");
      let memLevel = null;
      if (memPct != null) {
        if (memPct >= 90) memLevel = "error";
        else if (memPct >= 70) memLevel = "warn";
      }
      fill.className = "npu-mem-bar-fill" + (memLevel ? " is-" + memLevel : "");
      fill.style.width = (memPct == null ? 0 : memPct) + "%";
      bar.appendChild(fill);
      memBlock.appendChild(bar);
      card.appendChild(memBlock);
    }

    grid.appendChild(card);
  });

  // --- Worker 进程枚举（OS 真相，与 ComputeRegistry 无关）---------------
  const w = data.workers || {};
  const wBadge = document.getElementById("worker-badge");
  const wMsgEl = document.getElementById("worker-message");
  const wBody = document.getElementById("worker-tbody");
  const wRaw = document.getElementById("worker-raw");
  wBadge.classList.remove("ok", "warn", "err");
  if (!w.available) {
    wBadge.textContent = "offline";
    wBadge.classList.add("err");
    wMsgEl.classList.remove("hidden");
    wMsgEl.textContent = (w.source || "/proc") + ": " + (w.reason || "unavailable");
    wBody.innerHTML = '<tr class="worker-empty"><td colspan="7">无法枚举 worker 进程</td></tr>';
    wRaw.textContent = JSON.stringify(w, null, 2);
    return;
  }
  const list = w.workers || [];
  // 按 model_id 分组，看每组是否都在 registry 里（registry 视角的镜像见
  // /api/compute）。这里只看 OS 真相：PPID=1 = 孤儿（reload 残留）。
  const byModel = {};
  for (const wk of list) {
    const k = wk.model_id || "?";
    (byModel[k] = byModel[k] || []).push(wk);
  }
  const dupModels = Object.entries(byModel).filter(([_, arr]) => arr.length > 1);
  if (dupModels.length === 0) {
    wBadge.textContent = list.length + " 个 · 在线";
    wBadge.classList.add("ok");
    wMsgEl.classList.add("hidden");
  } else {
    wBadge.textContent = list.length + " 个 · 重名 " + dupModels.length + " 组";
    wBadge.classList.add("warn");
    wMsgEl.classList.remove("hidden");
    wMsgEl.textContent =
      "发现重名 worker：每组应留 1 个。否则 reload 漏了 dedup。可执行 "
      + "`sudo kill -KILL <pid>` 清理。";
  }
  wBody.innerHTML = "";
  if (!list.length) {
    wBody.innerHTML = '<tr class="worker-empty"><td colspan="7">当前没有任何 worker 进程</td></tr>';
  } else {
    for (const wk of list) {
      const tr = document.createElement("tr");
      // 标记「孤儿」行：PPID=1 表示脱离父进程（reload 残留），或者同 model 出现 2+ 个
      const siblings = (byModel[wk.model_id] || []).length;
      if (wk.ppid === 1 || siblings > 1) tr.className = "worker-orphan";

      const tdPid = document.createElement("td");
      tdPid.textContent = wk.pid;
      tr.appendChild(tdPid);

      const tdPpid = document.createElement("td");
      tdPpid.className = wk.ppid === 1 ? "col-ppid-1" : "";
      tdPpid.textContent = wk.ppid == null ? "--" : wk.ppid;
      tr.appendChild(tdPpid);

      const tdComm = document.createElement("td");
      tdComm.textContent = wk.comm || "--";
      tdComm.title = wk.comm || "";
      tr.appendChild(tdComm);

      const tdModel = document.createElement("td");
      tdModel.textContent = wk.model_id || "--";
      tr.appendChild(tdModel);

      const tdState = document.createElement("td");
      const state = (wk.state || "").toLowerCase();
      tdState.className = "col-state-" + state;
      tdState.textContent = wk.state || "--";
      tr.appendChild(tdState);

      const tdRss = document.createElement("td");
      tdRss.textContent = wk.rss_mb == null ? "--" : fmtBytes(wk.rss_mb);
      tr.appendChild(tdRss);

      const tdStarted = document.createElement("td");
      tdStarted.textContent = wk.started_at
        ? new Date(wk.started_at * 1000).toLocaleString()
        : "--";
      tr.appendChild(tdStarted);

      wBody.appendChild(tr);
    }
  }
  wRaw.textContent = JSON.stringify(w, null, 2);

  // 局域网集群在网设备（wdn-cluster UDP+HTTPS；保留 SIMPLE 兼容分支）
  const dc = data.discovery || {};
  const dBadge = document.getElementById("discovery-badge");
  const dMsgEl = document.getElementById("discovery-message");
  const dBody  = document.getElementById("discovery-tbody");
  const dPeersBody = document.getElementById("discovery-peers-tbody");
  const dRaw   = document.getElementById("discovery-raw");

  const peerCount = dc.peer_count || 0;
  const isCluster = dc.protocol === "wdn-cluster";
  dBadge.classList.remove("ok", "warn", "err");
  dMsgEl.classList.add("hidden");
  if (isCluster && dc.own_guid) {
    dBadge.textContent = `wdn-cluster · ${peerCount} 台在网设备`;
    dBadge.classList.add("ok");
    if (peerCount === 0) {
      dMsgEl.classList.remove("hidden");
      const ip = (dc.cluster_static_peers || dc.wdndds_initial_peers || []).join(", ") || "<未设置>";
      dMsgEl.textContent =
        `局域网组播 ${dc.multicast_group} 上尚未发现其他 Wardner 设备 —— ` +
        `若 LAN 阻断 UDP 组播与广播，可设环境变量 WDN_CLUSTER_PEERS="${ip}" 后重启 web 服务。`;
    }
  } else if (dc.protocol === "SIMPLE" && dc.own_guid) {
    dBadge.textContent = `SIMPLE · ${peerCount} 个 peer`;
    dBadge.classList.add("ok");
    if (peerCount === 0) {
      dMsgEl.classList.remove("hidden");
      const ip = (dc.wdndds_initial_peers || []).join(", ") || "<未设置>";
      dMsgEl.textContent =
        `组播 ${dc.multicast_group} 上尚未看到任何 peer —— ` +
        `若 LAN 组播被防火墙 / AP 隔离阻断，可在本机设环境变量 ` +
        `WDNDDS_INITIAL_PEERS="${ip}" 后重启 web 服务，走单播 fallback。`;
    }
  } else if (dc.protocol === "SIMPLE" || isCluster) {
    dBadge.textContent = "发现服务未就绪";
    dBadge.classList.add("warn");
    dMsgEl.classList.remove("hidden");
    dMsgEl.textContent = dc.reason || "集群发现服务未启动";
  } else {
    dBadge.textContent = dc.protocol || "未知";
    dBadge.classList.add("warn");
  }

  const baseRows = isCluster ? [
    ["协议",          dc.protocol || "--"],
    ["组播/广播地址", dc.multicast_group || "--"],
    ["本机节点 ID",   dc.own_guid || "--"],
    ["本机设备名 / IP", `${dc.device_name || "--"} (${dc.local_ip || "--"})`],
    ["本机状态版本",  dc.state_rev ?? "--"],
    ["在网设备数",    peerCount],
    ["WDN_CLUSTER_PEERS",
      (dc.cluster_static_peers || []).join(", ") || "<未设置>"],
  ] : [
    ["协议",         dc.protocol || "--"],
    ["组播地址",     dc.multicast_group || "--"],
    ["本机 GUID",    dc.own_guid ? dc.own_guid.slice(0, 24) + "…" : "--"],
    ["peer 数量",    peerCount],
    ["WDNDDS_INITIAL_PEERS",
      (dc.wdndds_initial_peers || []).join(", ") || "<未设置>"],
  ];
  dBody.innerHTML = "";
  baseRows.forEach(([k, v]) => {
    const tr = document.createElement("tr");
    const tdK = document.createElement("td"); tdK.className = "daemon-key"; tdK.textContent = k;
    const tdV = document.createElement("td"); tdV.className = "daemon-val"; tdV.textContent = String(v);
    tdV.title = String(v);
    tr.appendChild(tdK); tr.appendChild(tdV);
    dBody.appendChild(tr);
  });

  dPeersBody.innerHTML = "";
  const peers = dc.peers || [];
  if (peers.length === 0) {
    const tr = document.createElement("tr");
    tr.className = "daemon-empty";
    const td = document.createElement("td");
    td.colSpan = 4;
    td.textContent = peerCount === 0 ? "暂无在网设备" : "加载中…";
    tr.appendChild(td);
    dPeersBody.appendChild(tr);
  } else {
    peers.forEach(p => {
      const tr = document.createElement("tr");
      const tdG = document.createElement("td");
      tdG.className = "daemon-val";
      tdG.textContent = (p.guid || "").slice(0, 24) + (p.guid && p.guid.length > 24 ? "…" : "");
      tdG.title = p.guid || "";
      const tdN = document.createElement("td");
      tdN.className = "daemon-val";
      if (isCluster) {
        const runStr = `${p.running_count || 0} 运行 / ${p.card_count || 0} 卡`;
        tdN.textContent = `${p.name || "(未命名)"} (${runStr})`;
      } else {
        tdN.textContent = p.name || "(未命名)";
      }
      const tdI = document.createElement("td");
      tdI.className = "daemon-val";
      tdI.textContent = (p.ip && p.port) ? `${p.ip}:${p.port}` : (p.ip || "--");
      const tdT = document.createElement("td");
      tdT.className = "daemon-val";
      tdT.textContent = p.discovered_at
        ? new Date(p.discovered_at * 1000).toLocaleTimeString()
        : "--";
      tr.appendChild(tdG); tr.appendChild(tdN); tr.appendChild(tdI); tr.appendChild(tdT);
      dPeersBody.appendChild(tr);
    });
  }
  dRaw.textContent = JSON.stringify(dc, null, 2);
}

async function refreshSystemMonitor() {
  const r = await fetch(API_PREFIX + "/system-monitor", { cache: "no-store" });
  if (!r.ok) return;
  renderSystemMonitor(await r.json());
}

const Logs = {
  ws: null,
  wsRetry: 0,
  wsTimer: null,
  init() { return initLogs(); },
  refresh() { return refreshLogs(); },
};

function setLogsStatus(text, isError) {
  const el = document.getElementById("system-logs-status");
  if (!el) return;
  el.textContent = text || "";
  el.style.color = isError ? "#b91c1c" : "";
}

function fmtLogTs(ts_ms) {
  if (!ts_ms) return "--:--:--";
  const d = new Date(ts_ms);
  if (isNaN(d.getTime())) return "--";
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${String(d.getMilliseconds()).padStart(3, "0")}`;
}

function appendLogEntry(entry) {
  const list = document.getElementById("logs-list");
  if (!list) return;
  // Drop the empty placeholder if it's still there.
  const empty = list.querySelector(".logs-empty");
  if (empty) empty.remove();
  const li = document.createElement("li");
  li.className = "log-entry prio-" + (entry.priority_name || "info");
  const ts = document.createElement("span");
  ts.className = "ts";
  ts.textContent = fmtLogTs(entry.ts_ms);
  const prio = document.createElement("span");
  prio.className = "prio";
  prio.textContent = entry.priority_name || "?";
  prio.title = "priority " + (entry.priority || "?");
  const unit = document.createElement("span");
  unit.className = "unit";
  unit.textContent = (entry.unit || "?") + (entry.pid ? "[" + entry.pid + "]" : "");
  const msg = document.createElement("span");
  msg.className = "msg";
  msg.textContent = entry.message || "";
  li.appendChild(ts);
  li.appendChild(prio);
  li.appendChild(unit);
  li.appendChild(msg);
  list.appendChild(li);

  // Cap the DOM at ~1500 rows so the page stays light under heavy
  // follow traffic. Trim from the front (oldest entries).
  while (list.childElementCount > 1500) {
    list.removeChild(list.firstElementChild);
  }

  // Auto-scroll only if user is parked at (or near) the bottom.
  const nearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
  if (nearBottom) {
    list.scrollTop = list.scrollHeight;
  }
}

function setLogsCounter(n) {
  const el = document.getElementById("logs-counter");
  if (el) el.textContent = n + " 条";
}

function setLogsEmpty(text, isError) {
  const list = document.getElementById("logs-list");
  if (!list) return;
  list.innerHTML = "";
  const div = document.createElement("div");
  div.className = "logs-empty" + (isError ? " error" : "");
  div.textContent = text;
  list.appendChild(div);
}

async function populateUnits() {
  const sel = document.getElementById("logs-unit");
  if (!sel) return;
  try {
    const r = await fetch(API_PREFIX + "/system-logs/units");
    if (!r.ok) return;
    const data = await r.json();
    if (!data.available) {
      setLogsStatus("journalctl 不可用", true);
      return;
    }
    // Keep the first "全部" option, drop the rest, then append fresh ones.
    while (sel.options.length > 1) sel.remove(1);
    (data.units || []).forEach((u) => {
      const opt = document.createElement("option");
      opt.value = u.unit;
      opt.textContent = `${u.unit} (${u.state})`;
      opt.title = u.description || "";
      sel.appendChild(opt);
    });
  } catch (_) { /* ignore */ }
}

async function refreshLogs() {
  const unitEl = document.getElementById("logs-unit");
  const prioEl = document.getElementById("logs-priority");
  const linesEl = document.getElementById("logs-lines");
  const params = new URLSearchParams();
  if (unitEl && unitEl.value) params.set("unit", unitEl.value);
  if (prioEl && prioEl.value) params.set("priority", prioEl.value);
  if (linesEl && linesEl.value) params.set("lines", linesEl.value);
  setLogsStatus("加载中…");
  setLogsEmpty("加载中…");
  try {
    const r = await fetch(API_PREFIX + "/system-logs?" + params.toString());
    const body = await r.json();
    if (!r.ok) {
      setLogsEmpty("加载失败: " + (body.detail || r.status), true);
      setLogsStatus("加载失败", true);
      return;
    }
    const list = document.getElementById("logs-list");
    if (list) list.innerHTML = "";
    (body.entries || []).forEach(appendLogEntry);
    setLogsCounter(body.entries ? body.entries.length : 0);
    setLogsStatus(body.truncated ? `已显示 ${body.entries.length} 行 (可能更多)` : `已显示 ${body.entries.length} 行`);
    document.getElementById("data-system-logs").textContent =
      JSON.stringify(body, null, 2);
  } catch (e) {
    setLogsEmpty("请求失败: " + e.message, true);
    setLogsStatus("请求失败", true);
  }
}

function logsWsUrl() {
  const unitEl = document.getElementById("logs-unit");
  const prioEl = document.getElementById("logs-priority");
  const params = new URLSearchParams();
  if (unitEl && unitEl.value) params.set("unit", unitEl.value);
  if (prioEl && prioEl.value) params.set("priority", prioEl.value);
  const qs = params.toString();
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${location.host}${API_PREFIX}/system-logs/ws${qs ? "?" + qs : ""}`;
}

function startLogsFollow() {
  if (Logs.ws) return;  // already following
  setLogsStatus("连接追踪…");
  const ws = new WebSocket(logsWsUrl());
  Logs.ws = ws;
  ws.onopen = () => {
    Logs.wsRetry = 0;
    setLogsStatus("追踪中…");
  };
  ws.onmessage = (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.type === "ready") {
      setLogsStatus(`追踪中 (journalctl pid=${msg.pid})`);
    } else if (msg.type === "line" && msg.entry) {
      appendLogEntry(msg.entry);
      const list = document.getElementById("logs-list");
      const n = list ? list.querySelectorAll(".log-entry").length : 0;
      setLogsCounter(n);
    } else if (msg.type === "info" || msg.type === "error") {
      setLogsStatus(msg.detail || msg.type, msg.type === "error");
    } else if (msg.type === "ping") {
      /* keepalive */
    }
  };
  ws.onclose = () => {
    Logs.ws = null;
    if (document.getElementById("logs-follow")?.checked) {
      const wait = Math.min(5000, 500 * Math.pow(2, Logs.wsRetry++));
      Logs.wsTimer = setTimeout(startLogsFollow, wait);
    } else {
      setLogsStatus("");
    }
  };
  ws.onerror = () => {
    try { ws.close(); } catch (_) {}
  };
}

function stopLogsFollow() {
  Logs.wsRetry = 0;
  if (Logs.wsTimer) {
    clearTimeout(Logs.wsTimer);
    Logs.wsTimer = null;
  }
  if (Logs.ws) {
    try { Logs.ws.close(); } catch (_) {}
    Logs.ws = null;
  }
}

function initLogs() {
  if (window.__logsInit) return;
  window.__logsInit = true;

  const followEl   = document.getElementById("logs-follow");
  const clearBtn   = document.getElementById("logs-clear");
  const unitEl     = document.getElementById("logs-unit");
  const prioEl     = document.getElementById("logs-priority");

  if (followEl) followEl.addEventListener("change", () => {
    if (followEl.checked) {
      Logs.refresh().then(startLogsFollow);
    } else {
      stopLogsFollow();
      setLogsStatus("");
    }
  });
  if (clearBtn) clearBtn.addEventListener("click", () => {
    const list = document.getElementById("logs-list");
    if (list) list.innerHTML = "";
    setLogsCounter(0);
    document.getElementById("data-system-logs").textContent = "";
  });
  // When filters change, re-fetch and (if following) restart the WS.
  if (unitEl)   unitEl.addEventListener("change",   onLogsFilterChanged);
  if (prioEl)   prioEl.addEventListener("change",   onLogsFilterChanged);
  document.getElementById("logs-lines")?.addEventListener("change", onLogsFilterChanged);

  populateUnits();
}

function onLogsFilterChanged() {
  stopLogsFollow();
  Logs.refresh().then(() => {
    if (document.getElementById("logs-follow")?.checked) startLogsFollow();
  });
}

/* ------------------------------------------------------------------ *
 *  base config page (基础配置) — currently just one field: the RKNN   *
 *  model_path. Read on click via GET /api/config/base; saved with    *
 *  PUT /api/config/base which validates the absolute-path shape and  *
 *  atomically swaps the "base" section in config.jsonc without       *
 *  touching other sections.                                         *
 * ------------------------------------------------------------------ */

const Base = {
  initialized: false,
  dirty: false,
  // 缓存 HW capability 当前状态（DOM 改 checkbox 时同步到此结构）
  _hwCaps: [],

  init() {
    if (this.initialized) return;
    this.initialized = true;

    const form = document.getElementById("base-config-form");
    const reloadBtn = document.getElementById("bc-reload");

    if (reloadBtn) reloadBtn.addEventListener("click", () => this.load());

    // Track edits so "放弃修改" actually drops them.
    form.addEventListener("input", () => {
      this.dirty = true;
      this.updateFieldStatus();
    });
    form.addEventListener("change", () => {
      this.dirty = true;
    });

    if (form) {
      form.addEventListener("submit", (e) => {
        e.preventDefault();
        this.save();
      });
    }

    const promptsResetBtn = document.getElementById("bc-prompts-reset");
    if (promptsResetBtn) promptsResetBtn.addEventListener("click", () => this.resetPrompts());

    // 算力实例列表固定列（所有 MODEL_PRESETS），无需添加按钮。
  },
  async load() {
    try {
      const r = await fetch(API_PREFIX + "/config/base");
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      this.render(data);
    } catch (e) {
      this.setFoot("加载失败: " + e.message, "danger");
    }
    // 异步拉 HW capability 状态并渲染到系统配置页
    try {
      const r2 = await fetch(API_PREFIX + "/compute/capabilities");
      if (r2.ok) {
        const caps = (await r2.json()).hw_capabilities || [];
        this.renderHwCaps(caps);
      } else {
        this.renderHwCapsError("加载失败: HTTP " + r2.status);
      }
    } catch (e2) {
      this.renderHwCapsError("加载失败: " + e2.message);
    }
    this.loadPrompts();
  },

  render(data) {
    this.dirty = false;
    const section = (data && data.section) || {};
    const deviceNameInput = document.getElementById("bc-device-name");
    if (deviceNameInput) deviceNameInput.value = section.device_name || "";
    const modelPathInput = document.getElementById("bc-model-path");
    if (modelPathInput) modelPathInput.value = section.model_path || "";
    const resourceDirInput = document.getElementById("bc-resource-dir");
    if (resourceDirInput) resourceDirInput.value = section.resource_dir || "";
    this.refreshPathLabel();
    document.getElementById("data-base-config").textContent =
      JSON.stringify({
        section,
        model_path_exists: data.model_path_exists,
        resource_dir_exists: data.resource_dir_exists,
      }, null, 2);
    this.updateFieldStatus(data.model_path_exists);
    this.updateResourceDirStatus(data.resource_dir_exists);
    this.setFoot("", "");
  },

  renderHwCaps(caps) {
    this._hwCaps = caps.map((c) => ({ ...c }));
    const root = document.getElementById("bc-hw-caps-list");
    if (!root) return;
    if (!caps.length) {
      root.innerHTML = `<div class="bc-status">无可配置项</div>`;
      return;
    }
    root.innerHTML = "";
    for (const c of this._hwCaps) {
      const card = document.createElement("label");
      card.className = "bc-hw-cap";
      card.dataset.cap = c.capability_type;
      card.innerHTML = `
        <input type="checkbox" ${c.enabled ? "checked" : ""} />
        <div class="bc-hw-cap-body">
          <div class="bc-hw-cap-title">${c.label}</div>
          <div class="bc-hw-cap-type">${c.capability_type} · ${c.class_name}</div>
          <div class="bc-hw-cap-desc">${c.description}</div>
        </div>
      `;
      const cb = card.querySelector('input[type="checkbox"]');
      cb.addEventListener("change", () => {
        c.enabled = cb.checked;
        this.dirty = true;
      });
      root.appendChild(card);
    }
  },

  renderHwCapsError(msg) {
    const root = document.getElementById("bc-hw-caps-list");
    if (!root) return;
    root.innerHTML = `<div class="bc-status danger">${msg}</div>`;
  },

  updateFieldStatus(existsOverride) {
    const v = (document.getElementById("bc-model-path")?.value || "").trim();
    const el = document.getElementById("bc-model-path-status");
    if (!el) return;
    el.classList.remove("ok", "warn", "danger");
    if (!v) {
      el.textContent = "请填写";
      el.classList.add("warn");
      return;
    }
    if (!v.startsWith("/")) {
      el.textContent = "✗ 必须是绝对路径";
      el.classList.add("danger");
      return;
    }
    const exists = (typeof existsOverride === "boolean")
      ? existsOverride
      : false;  // unknown without a server check; refresh for an accurate read
    if (exists) {
      el.textContent = "✓ 目录存在";
      el.classList.add("ok");
    } else {
      el.textContent = "保存后再确认目录是否存在";
      el.classList.add("warn");
    }
  },

  updateResourceDirStatus(existsOverride) {
    const v = (document.getElementById("bc-resource-dir")?.value || "").trim();
    const el = document.getElementById("bc-resource-dir-status");
    if (!el) return;
    el.classList.remove("ok", "warn", "danger");
    if (!v) {
      el.textContent = "请填写";
      el.classList.add("warn");
      return;
    }
    if (!v.startsWith("/")) {
      el.textContent = "✗ 必须是绝对路径";
      el.classList.add("danger");
      return;
    }
    const exists = (typeof existsOverride === "boolean")
      ? existsOverride
      : false;
    if (exists) {
      el.textContent = "✓ 目录存在";
      el.classList.add("ok");
    } else {
      el.textContent = "保存后再确认目录是否存在";
      el.classList.add("warn");
    }
  },

  async save() {
    const deviceName = (document.getElementById("bc-device-name")?.value || "").trim();
    const modelPath = (document.getElementById("bc-model-path")?.value || "").trim();
    const resourceDir = (document.getElementById("bc-resource-dir")?.value || "").trim();
    if (!deviceName) {
      this.setFoot("设备名不能为空", "danger");
      return;
    }
    if (!modelPath) {
      this.setFoot("模型目录不能为空", "danger");
      this.updateFieldStatus();
      return;
    }
    if (!modelPath.startsWith("/")) {
      this.setFoot("模型目录必须是绝对路径 (以 / 开头)", "danger");
      this.updateFieldStatus();
      return;
    }
    if (!resourceDir) {
      this.setFoot("资源存放目录不能为空", "danger");
      this.updateResourceDirStatus();
      return;
    }
    if (!resourceDir.startsWith("/")) {
      this.setFoot("资源存放目录必须是绝对路径 (以 / 开头)", "danger");
      this.updateResourceDirStatus();
      return;
    }

    const saveBtn = document.getElementById("bc-save");
    const reloadBtn = document.getElementById("bc-reload");
    saveBtn.disabled = true;
    if (reloadBtn) reloadBtn.disabled = true;
    this.setFoot("正在保存…", "warn");

    try {
      const r = await fetch(API_PREFIX + "/config/base", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          device_name: deviceName,
          model_path: modelPath,
          resource_dir: resourceDir,
        }),
      });
      const text = await r.text();
      let body;
      try { body = JSON.parse(text); } catch { body = { detail: text }; }
      if (!r.ok) {
        const msg = body.detail || ("HTTP " + r.status);
        this.setFoot("保存失败: " + msg, "danger");
        return;
      }
      this.refreshPathLabel();
      document.getElementById("data-base-config").textContent =
        JSON.stringify(body, null, 2);
      this.updateFieldStatus(body.model_path_exists);
      this.updateResourceDirStatus(body.resource_dir_exists);
      this.dirty = false;
      const parts = [];
      parts.push(body.model_path_exists ? "模型目录存在" : "⚠ 模型目录不存在");
      parts.push(body.resource_dir_exists ? "资源存放目录存在" : "⚠ 资源存放目录不存在");

      // HW capability checkbox 持久化：与“注册发现”页共用同一个 endpoint。
      // 只在有本地缓存时才发请求（首次加载后才有 _hwCaps）。
      if (this._hwCaps && this._hwCaps.length) {
        const updates = {};
        for (const c of this._hwCaps) updates[c.capability_type] = !!c.enabled;
        try {
          const r2 = await fetch(API_PREFIX + "/compute/hardware-capabilities", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ updates }),
          });
          if (r2.ok) {
            const body2 = await r2.json();
            if (Array.isArray(body2.hw_capabilities)) {
              this._hwCaps = body2.hw_capabilities.map((c) => ({ ...c }));
              this.renderHwCaps(this._hwCaps);
            }
            parts.push(`硬件能力已保存（${body2.applied.length} 项）`);
          } else {
            parts.push("⚠ 硬件能力保存失败");
          }
        } catch {
          parts.push("⚠ 硬件能力保存失败");
        }
      }

      try {
        const textVal = (document.getElementById("bc-prompts-vd-text")?.value || "").trim();
        const levelVal = (document.getElementById("bc-prompts-vd-level")?.value || "").trim();
        const descVal = (document.getElementById("bc-prompts-vtd-desc")?.value || "").trim();
        const r3 = await fetch(API_PREFIX + "/config/app-prompts", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            video_detection: { VLMDoc: { text: textVal, level: levelVal } },
            video_target_detection: { TargetDoc: { desc: descVal } },
          }),
        });
        if (r3.ok) {
          parts.push("提示词已保存");
        } else {
          let msg = "HTTP " + r3.status;
          try {
            const respText = await r3.text();
            const body3 = JSON.parse(respText);
            if (Array.isArray(body3.detail)) {
              msg = body3.detail
                .map((d) => (d && d.msg) ? d.msg : JSON.stringify(d))
                .join("; ");
            } else if (typeof body3.detail === "string") {
              msg = body3.detail;
            }
          } catch { /* keep HTTP status as fallback */ }
          parts.push("⚠ 提示词保存失败: " + msg);
        }
      } catch (e3) {
        parts.push("⚠ 提示词保存失败: " + e3.message);
      }

      // compute.autostart（开机自启模型）不在这里保存：它决定启动哪些
      // worker、绑哪张卡，属于部署配置，由 config.jsonc 直接编辑。

      this.setFoot("已保存（" + parts.join(" · ") + "）", "ok");
    } catch (e) {
      this.setFoot("保存失败: " + e.message, "danger");
    } finally {
      saveBtn.disabled = false;
      if (reloadBtn) reloadBtn.disabled = false;
    }
  },

  refreshPathLabel() {
    // Pull the on-disk path from /api/config and render it in the page
    // header. Fire-and-forget; the field is purely informational.
    const el = document.getElementById("base-config-path");
    if (!el) return;
    fetch(API_PREFIX + "/config")
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => { if (d && d.path) el.textContent = "存储于 " + d.path; })
      .catch(() => { /* leave prior value in place */ });
  },

  async loadPrompts() {
    try {
      const r = await fetch(API_PREFIX + "/config/app-prompts");
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      const section = (data && data.section) || {};
      const vd = section.video_detection && section.video_detection.VLMDoc;
      const vtd = section.video_target_detection && section.video_target_detection.TargetDoc;
      const textEl = document.getElementById("bc-prompts-vd-text");
      if (textEl) textEl.value = (vd && vd.text) || "";
      const levelEl = document.getElementById("bc-prompts-vd-level");
      if (levelEl) levelEl.value = (vd && vd.level) || "";
      const descEl = document.getElementById("bc-prompts-vtd-desc");
      if (descEl) descEl.value = (vtd && vtd.desc) || "";
    } catch (e) {
      console.error("loadPrompts failed:", e);
      this.setFoot("加载提示词失败: " + e.message, "danger");
    }
  },

  async resetPrompts() {
    if (!confirm("确认还原为默认提示词？此操作会清除已保存的自定义内容。")) return;
    this.setFoot("正在还原…", "warn");
    try {
      const r = await fetch(API_PREFIX + "/config/app-prompts", {
        method: "DELETE",
      });
      if (r.ok) {
        await this.loadPrompts();
        this.setFoot("已还原为默认提示词", "ok");
      } else {
        let msg = "HTTP " + r.status;
        try {
          const respText = await r.text();
          const body = JSON.parse(respText);
          if (Array.isArray(body.detail)) {
            msg = body.detail
              .map((d) => (d && d.msg) ? d.msg : JSON.stringify(d))
              .join("; ");
          } else if (typeof body.detail === "string") {
            msg = body.detail;
          }
        } catch { /* keep HTTP status as fallback */ }
        this.setFoot("还原失败: " + msg, "danger");
      }
    } catch (e) {
      this.setFoot("还原失败: " + e.message, "danger");
    }
  },

  setFoot(text, level) {
    const el = document.getElementById("bc-foot");
    if (!el) return;
    el.textContent = text || "";
    el.classList.remove("warn", "danger", "ok");
    if (level) el.classList.add(level);
  },
};

/* ------------------------------------------------------------------ *
 *  page loader / router                                              *
 * ------------------------------------------------------------------ */

async function loadPageData(name) {
  if (name === "system-monitor") {
    const json = document.getElementById("data-system-monitor");
    json.textContent = "加载中…";
    try {
      const r = await fetch(API_PREFIX + "/" + name);
      if (!r.ok) throw new Error("HTTP " + r.status);
      renderSystemMonitor(await r.json());
    } catch (err) {
      showError(json, err.message);
    }
    return;
  }

  if (name === "video-detection") {
    VD.init();
    // initial state sync — drives button enable/disable so the user
    // can tell which control is currently valid
    await vdStatus();
    return;
  }

  if (name === "video-target-detection") {
    initVideoTargetDetection();
    await vtdStatus();
    return;
  }

  if (name === "video-target-localization") {
    initVideoTargetLocalization();
    await vtlStatus();
    await refreshVtlDetector();
    return;
  }

  if (name === "video-retrieval") {
    if (window.VR && typeof window.VR.refresh === "function") {
      window.VR.refresh();
    }
    return;
  }

  if (name === "system-logs") {
    Logs.init();
    await Logs.refresh();
    return;
  }

  if (name === "base-config") {
    Base.init();
    await Base.load();
    return;
  }

  if (name === "tts") {
    TTS.init();
    await TTS.refresh();
    // Open the WS proactively so the page stays live even before the
    // first click on "开始生成". The server only pushes on state change,
    // so this is cheap.
    TTS.ensureWs();
    return;
  }



  if (name === "compute-config") {
    ComputeConfigPage.init();
    await ComputeConfigPage.load();
    ComputeConfigPage.startTicking();
    return;
  }

  if (name === "discovery") {
    await Discovery.load();
    return;
  }

  if (name === "im-bridge") {
    ImBridge.init();
    await ImBridge.load();
    ImBridge.ensureWs();
    return;
  }

  // 注：**没有** text-chat 分支 —— 那段代码引用的是一个从来不是全局变量的
  // ``TextChat``（真实定义在插件卡自己的 app.js 的 IIFE 作用域内），
  // 而本函数（system.js 的 showPage）压根没有调用者：框架走的是
  // framework.js 的 ``ROUTER.showPage()``。text-chat 卡的初始化由插件卡的
  // app.js 自己完成。

  const target = document.getElementById("data-" + name);
  if (!target) return;
  target.textContent = "加载中…";
  try {
    const r = await fetch(API_PREFIX + "/" + name);
    if (!r.ok) throw new Error("HTTP " + r.status);
    const data = await r.json();
    target.textContent = JSON.stringify(data, null, 2);
  } catch (err) {
    showError(target, err.message);
  }
}

function showPage(name) {
  if (!document.getElementById("page-" + name)) name = DEFAULT_PAGE;
  // Track previous page so we can stop page-local resources (e.g.
  // ComputeConfigPage's 1Hz countdown tick) when navigating away.
  const prev = currentPage();
  if (prev === "compute-config" && name !== "compute-config") {
    ComputeConfigPage.stopTicking();
  }
  if (prev === "im-bridge" && name !== "im-bridge") {
    ImBridge.closeWs();
  }
  // 注：**没有** text-chat 分支 —— 卡片已迁到 wdnapps_audio_chat 插件包，
  // 它的 WS 生命周期由插件卡自己的 app.js 管（system.js 的 showPage
  // 本就没有调用者，见上面 loadPageData 处的注释）。
  // 离开音视频描述页：关掉 AudioAnalysis WS（DemoGuard 才是 stop 入口）
  if (prev === "video-detection" && name !== "video-detection") {
    if (AudioAnalysis.ws) {
      try { AudioAnalysis.ws.close(); } catch (_) {}
      AudioAnalysis.ws = null;
    }
    if (AudioAnalysis.wsTimer) {
      clearTimeout(AudioAnalysis.wsTimer);
      AudioAnalysis.wsTimer = null;
    }
  }
  // 回到音视频描述页：兜底 ensureWs（防止 init 被 window.__vdInit 短路）
  if (name === "video-detection" && prev !== "video-detection") {
    AudioAnalysis.ensureWs();
  }
  document.querySelectorAll(".page").forEach(p => {
    p.classList.toggle("hidden", p.dataset.page !== name);
  });
  document.querySelectorAll(".nav-item").forEach(a => {
    a.classList.toggle("active", a.dataset.page === name);
  });
  loadPageData(name);
}

function currentPage() {
  const hash = (location.hash || "").replace(/^#/, "");
  return hash || DEFAULT_PAGE;
}

/* ------------------------------------------------------------------ *
 *  DemoGuard: 演示页 (音视频描述 / 视频目标监控 / 视频内容检索 /     *
 *  语音生成) 离开时的"必须关闭后台"守卫。                              *
 * ------------------------------------------------------------------ *
 *  三处入口：                                                          *
 *    1. 点击 sidebar 切换页面：confirm + await 后端 stop              *
 *    2. beforeunload（关 tab / 刷新 / 关闭浏览器）：原生对话框 +      *
 *       sendBeacon/keepalive 兜底发停                                  *
 *    3. popstate（前进/后退）：静默 fire-and-forget 停后端            *
 * ------------------------------------------------------------------ */

const PowerMenu = {
  btn: null,
  popover: null,
  status: null,
  busy: false,

  ACTION_LABELS: {
    shutdown:   { verb: "关机", pending: "正在关机…", confirm: "确定要立即关机吗？届时将无法访问该服务。" },
    reboot:     { verb: "重启", pending: "正在重启…", confirm: "确定要立即重启吗？届时连接会短暂中断。" },
  },

  init() {
    this.btn = document.getElementById("power-btn");
    this.popover = document.getElementById("power-popover");
    this.status = document.getElementById("power-popover-status");
    if (!this.btn || !this.popover) return;

    this.btn.addEventListener("click", (e) => {
      e.stopPropagation();
      this.toggle();
    });

    document.getElementById("power-popover-close")
      .addEventListener("click", () => this.close());

    this.popover.querySelectorAll(".power-popover-action").forEach((b) => {
      b.addEventListener("click", () => {
        const action = b.dataset.action;
        if (action) this.runAction(action);
      });
    });

    document.addEventListener("mousedown", (e) => {
      if (this.popover.classList.contains("hidden")) return;
      if (this.popover.contains(e.target) || this.btn.contains(e.target)) return;
      this.close();
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !this.popover.classList.contains("hidden")) {
        this.close();
      }
    });
  },

  isOpen() { return !this.popover.classList.contains("hidden"); },

  open() {
    this.popover.classList.remove("hidden");
    this.btn.setAttribute("aria-expanded", "true");
    this.setStatus("点击操作前请确认", "");
  },

  close() {
    this.popover.classList.add("hidden");
    this.btn.setAttribute("aria-expanded", "false");
  },

  toggle() {
    if (this.isOpen()) this.close(); else this.open();
  },

  setStatus(text, level) {
    if (!this.status) return;
    this.status.textContent = text || "";
    this.status.classList.remove("warn", "danger", "ok");
    if (level) this.status.classList.add(level);
  },

  setButtonsDisabled(disabled) {
    this.popover.querySelectorAll(".power-popover-action").forEach((b) => {
      b.disabled = disabled;
    });
  },

  async runAction(action) {
    if (this.busy) return;
    const meta = this.ACTION_LABELS[action];
    if (!meta) return;
    if (!window.confirm(meta.confirm)) return;

    this.busy = true;
    this.setButtonsDisabled(true);
    this.setStatus(meta.pending, "warn");

    try {
      const r = await fetch(API_PREFIX + "/power", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action }),
      });
      const text = await r.text();
      let body;
      try { body = JSON.parse(text); } catch { body = { detail: text }; }
      if (!r.ok) {
        const msg = body.detail || body.message || ("HTTP " + r.status);
        this.setStatus(`${meta.verb} 失败: ${msg}`, "danger");
        return;
      }
      this.setStatus(body.message || `${meta.verb} 已执行`, "ok");
      setTimeout(() => this.close(), 1500);
    } catch (err) {
      this.setStatus(`${meta.verb} 请求失败: ${err.message}`, "danger");
    } finally {
      this.busy = false;
      this.setButtonsDisabled(false);
    }
  },
};

PowerMenu.init();

/* ------------------------------------------------------------------ *
 *  config menu: gear icon next to the power button. Opens a popover   *
 *  with two actions — export (download the current config.jsonc) and  *
 *  import (upload a new config.jsonc to overwrite). The hidden file   *
 *  input is clicked programmatically when the user picks "导入配置".  *
 * ------------------------------------------------------------------ */


const ConfigMenu = {
  btn: null,
  popover: null,
  closeBtn: null,
  pathEl: null,
  statusEl: null,
  fileInput: null,
  busy: false,
  configPath: "--",

  init() {
    this.btn = document.getElementById("config-btn");
    this.popover = document.getElementById("config-popover");
    this.closeBtn = document.getElementById("config-popover-close");
    this.pathEl = document.getElementById("config-popover-path");
    this.statusEl = document.getElementById("config-popover-status");
    this.fileInput = document.getElementById("config-file-input");
    if (!this.btn || !this.popover) return;

    this.btn.addEventListener("click", (e) => {
      e.stopPropagation();
      this.toggle();
    });

    if (this.closeBtn) {
      this.closeBtn.addEventListener("click", () => this.close());
    }

    this.popover.querySelectorAll(".config-popover-action").forEach((b) => {
      b.addEventListener("click", () => {
        const action = b.dataset.configAction;
        if (action) this.runAction(action);
      });
    });

    if (this.fileInput) {
      this.fileInput.addEventListener("change", (e) => {
        const file = e.target.files && e.target.files[0];
        // Always reset so the user can re-pick the same file.
        e.target.value = "";
        if (file) this.importFile(file);
      });
    }

    document.addEventListener("mousedown", (e) => {
      if (this.popover.classList.contains("hidden")) return;
      if (this.popover.contains(e.target) || this.btn.contains(e.target)) return;
      this.close();
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !this.popover.classList.contains("hidden")) {
        this.close();
      }
    });

    this.refreshPath();
  },

  isOpen() { return !this.popover.classList.contains("hidden"); },

  open() {
    this.refreshPath();
    this.popover.classList.remove("hidden");
    this.btn.setAttribute("aria-expanded", "true");
  },

  close() {
    this.popover.classList.add("hidden");
    this.btn.setAttribute("aria-expanded", "false");
  },

  toggle() {
    if (this.isOpen()) this.close(); else this.open();
  },

  setStatus(text, level) {
    if (!this.statusEl) return;
    this.statusEl.textContent = text || "";
    this.statusEl.classList.remove("warn", "danger", "ok");
    if (level) this.statusEl.classList.add(level);
  },

  setActionsDisabled(disabled) {
    this.popover.querySelectorAll(".config-popover-action").forEach((b) => {
      b.disabled = disabled;
    });
  },

  async refreshPath() {
    if (!this.pathEl) return;
    try {
      const r = await fetch(API_PREFIX + "/config");
      if (!r.ok) {
        this.pathEl.textContent = "(无法读取配置路径)";
        return;
      }
      const data = await r.json();
      this.configPath = (data && data.path) || "--";
      this.pathEl.textContent = this.configPath;
      this.pathEl.title = this.configPath;
    } catch (_) {
      this.pathEl.textContent = "(无法读取配置路径)";
    }
  },

  async runAction(action) {
    if (this.busy) return;
    if (action === "export") {
      this.exportNow();
    } else if (action === "import") {
      if (this.fileInput) this.fileInput.click();
    }
  },

  async exportNow() {
    this.busy = true;
    this.setActionsDisabled(true);
    this.setStatus("正在导出…", "warn");
    try {
      const r = await fetch(API_PREFIX + "/config/export");
      if (!r.ok) {
        const detail = await r.text().catch(() => "");
        this.setStatus(`导出失败: ${detail || r.status}`, "danger");
        return;
      }
      const blob = await r.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "config.jsonc";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      this.setStatus("已导出 config.jsonc", "ok");
    } catch (err) {
      this.setStatus(`导出失败: ${err.message}`, "danger");
    } finally {
      this.busy = false;
      this.setActionsDisabled(false);
    }
  },

  async importFile(file) {
    this.busy = true;
    this.setActionsDisabled(true);
    this.setStatus(`正在导入 ${file.name}…`, "warn");
    try {
      const fd = new FormData();
      fd.append("file", file, file.name);
      const r = await fetch(API_PREFIX + "/config/import", {
        method: "POST",
        body: fd,
      });
      const text = await r.text();
      let body;
      try { body = JSON.parse(text); } catch { body = { detail: text }; }
      if (!r.ok) {
        const msg = body.detail || body.message || ("HTTP " + r.status);
        this.setStatus(`导入失败: ${msg}`, "danger");
        return;
      }
      this.setStatus("已导入并覆盖当前配置", "ok");
      this.refreshPath();
    } catch (err) {
      this.setStatus(`导入失败: ${err.message}`, "danger");
    } finally {
      this.busy = false;
      this.setActionsDisabled(false);
    }
  },
};

ConfigMenu.init();

/* ------------------------------------------------------------------ *
 *  coprocessor menu: third sidebar-foot button. Opens a popover with   *
 *  one action — "重启所有协处理器" — which POSTs to /api/coprocessor/ *
 *  restart and runs the same steps as /userdata/samples/reset_182x.sh *
 *  on the host (four NPU hardware resets + rknn3_startup restart).    *
 * ------------------------------------------------------------------ */


const CoprocessorMenu = {
  btn: null,
  popover: null,
  status: null,
  busy: false,
  ws: null,

  ACTION_LABELS: {
    restart: {
      verb:   "重启协处理器",
      pending: "正在重启所有协处理器 + 重启算力 worker…",
      confirm: "确定要立即重启所有协处理器与本地算力 worker 吗？"
              + "协处理器重启期间 NPU 推理不可用；worker 重启后需在"
              + "「算力配置」页重新选择 NPU 才能 inference。",
    },
  },

  init() {
    this.btn = document.getElementById("coprocessor-btn");
    this.popover = document.getElementById("coprocessor-popover");
    this.status = document.getElementById("coprocessor-popover-foot");
    if (!this.btn || !this.popover) return;

    this.btn.addEventListener("click", (e) => {
      e.stopPropagation();
      this.toggle();
    });

    document.getElementById("coprocessor-popover-close")
      .addEventListener("click", () => this.close());

    this.popover.querySelectorAll(".coprocessor-popover-action").forEach((b) => {
      b.addEventListener("click", () => {
        const action = b.dataset.coprocessorAction;
        if (action) this.runAction(action);
      });
    });

    document.addEventListener("mousedown", (e) => {
      if (this.popover.classList.contains("hidden")) return;
      if (this.popover.contains(e.target) || this.btn.contains(e.target)) return;
      this.close();
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !this.popover.classList.contains("hidden")) {
        this.close();
      }
    });
  },

  isOpen() { return !this.popover.classList.contains("hidden"); },

  open() {
    this.popover.classList.remove("hidden");
    this.btn.setAttribute("aria-expanded", "true");
    if (!this.busy) this.setStatus("点击操作前请确认", "");
  },

  close() {
    this.popover.classList.add("hidden");
    this.btn.setAttribute("aria-expanded", "false");
  },

  toggle() {
    if (this.isOpen()) this.close(); else this.open();
  },

  setStatus(text, level) {
    if (!this.status) return;
    this.status.textContent = text || "";
    this.status.classList.remove("warn", "danger", "ok");
    if (level) this.status.classList.add(level);
  },

  appendStatus(line) {
    if (!this.status) return;
    const cur = this.status.textContent || "";
    this.status.textContent = cur ? (cur + "\n" + line) : line;
    // Keep the latest line visible while the user is watching.
    this.status.scrollTop = this.status.scrollHeight;
  },

  setActionsDisabled(disabled) {
    this.popover.querySelectorAll(".coprocessor-popover-action").forEach((b) => {
      b.disabled = disabled;
    });
  },

  async runAction(action) {
    if (this.busy) return;
    const meta = this.ACTION_LABELS[action];
    if (!meta) return;
    if (!window.confirm(meta.confirm)) return;

    this.busy = true;
    this.setActionsDisabled(true);
    this.setStatus(meta.pending, "warn");

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}${API_PREFIX}/coprocessor/ws`;
    let ws;
    try {
      ws = new WebSocket(url);
    } catch (err) {
      this.setStatus(`${meta.verb} 请求失败: ${err.message}`, "danger");
      this.busy = false;
      this.setActionsDisabled(false);
      return;
    }
    this.ws = ws;

    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === "step_start") {
        this.setStatus(msg.message || `步骤 ${msg.index}/${msg.total}`, "warn");
      } else if (msg.type === "step_end") {
        const tag = `[${msg.index}/${msg.total}] ${(msg.command || []).join(" ")}`;
        const out = (msg.stdout || "").trim();
        const err = (msg.stderr || "").trim();
        const accepted = msg.accepted !== false;
        this.appendStatus(
          `${tag} 退出码=${msg.exit} (${msg.duration_ms}ms)` +
          (out ? `\n  stdout: ${out}` : "") +
          (err ? `\n  stderr: ${err}` : "")
        );
        this.status.classList.remove("warn", "ok", "danger");
        if (!accepted) {
          this.status.classList.add("danger");
        } else if (msg.exit !== 0) {
          this.status.classList.add("warn");
        } else {
          this.status.classList.add("ok");
        }
      } else if (msg.type === "done") {
        if (msg.ok) {
          this.setStatus(
            (this.status.textContent || "") +
            `\n✓ ${meta.verb} 已完成（含算力 worker 重启）`,
            "ok"
          );
        } else {
          this.setStatus(
            (this.status.textContent || "") +
            `\n✗ ${meta.verb} 在第 ${msg.failed_step} 步失败`,
            "danger"
          );
        }
      } else if (msg.type === "error") {
        this.setStatus(
          (this.status.textContent || "") +
          `\n✗ ${meta.verb} 服务端错误: ${msg.detail || ""}`,
          "danger"
        );
      }
    };

    ws.onerror = () => {
      this.appendStatus(`✗ ${meta.verb} 连接出错`);
      this.status.classList.remove("warn", "ok");
      this.status.classList.add("danger");
    };

    ws.onclose = () => {
      this.ws = null;
      this.busy = false;
      this.setActionsDisabled(false);
    };
  },
};

CoprocessorMenu.init();

/* ---------------------------------------------------------------- *
 * TTS (语音生成) page                                              *
 * ---------------------------------------------------------------- */

// --------------------------------------------------------------------------- //
// 本地算力卡片的元数据与排序 **全部来自后端**：
//   * 每个 service 条目自带 label / capability_types / instance_name /
//     memory_estimate_mb / description / available_targets / display_order
//     （由 workers/<id>.json 扫描而来，见 registry.to_dict / _unavailable_entry）；
//   * estimated_init_seconds 走 snapshot.estimated_init_seconds_per_model；
//   * 列表顺序走 snapshot.preset_order（manifest 的 display_order 升序）。
// v0.9 之前这里有两份硬编码表（CC_PRESET_META + CC_PRESET_ORDER，且
// system.js 与 tts/app.js 各抄一份）。它们早已和 manifest 漂移 ——
// qwen3.5-vl-4b 的 description 两边文案都不一样，且新增模型时漏改
// 就静默不显示。现在没有任何一份副本。
// --------------------------------------------------------------------------- //

// 系统拓扑：1× RK3588 主控（不占"算力卡"位置） + N× RK182x 协卡。
// wdnai 当前会把单个 RK1828 物理卡拆成多个 context 索引（同卡多
// npu_index）返回；按物理协卡数 cap 住，避免 UI 出现重复 option。
const CC_MAX_RK182X_CARDS = 2;

// 「本机内置 NPU（RK3588）」的**卡号哨兵** —— 与宿主
// app/core/compute/registry.py 的 CARD_LOCAL_ONLY 一致。
//
// 为什么是 -1 而不是「没有卡号」：实例在 registry 里的键是
// (卡号, 模型, 来源, 副本号)，卡号是键的一部分，不能缺。
//
// 算力页「运行在」把它当成**一等设备**渲染（一个可勾选的 RK3588
// 复选框）—— 不占 EP 协卡的模型（数字人 LiteAvatar）就跑在它上面。
const LOCAL_NPU_INDEX = -1;

// 数值字段的「**显式 0 安全**」读取。
//
// ⚠️ ``requires_cards: 0``（数字人 LiteAvatar 不占 EP 协卡）是**合法声明**，
// 不是「没填」。写成 ``v || 1`` 会把 0 当成 falsy ⇒ 吞成 1 ⇒
// 「本机 NPU only」的模型被当成「要占一张 EP 协卡」⇒
//   * 「运行在」里渲染出 RK182x 复选框（而模型根本跑不了协卡）
//   * 又因为 available_targets=["3588"] 而一张都渲染不出 ⇒
//     最后只剩一句「未检测到 NPU 卡 —— 等待 enumerate…」
//
// 空字符串也算「没填」—— ``Number("")`` 是 0，不是合法数字。
function numOrDefault(v, dflt) {
  if (v === undefined || v === null || v === "") return dflt;
  const n = Number(v);
  return Number.isFinite(n) ? n : dflt;
}

// v0.15: banner / 顶部汇总只对"本机算力"响。adopted 远端 peer 状态本机
// 无权干预,告警 = 误导。_source 缺失按 spawned 兜底(与 _renderBanners
// 错误桶 fallback 一致);unavailable 进本机桶以对齐"本机声明"语义,
// 但 status="unavailable" 实际不触发任何 banner。
function isLocalComputeSource(s) {
  return s === "spawned" || s === "adopted_local" || s === "unavailable" || !s;
}

// 判断响应是不是「远端 peer，本机无权操作」这一**预期内**的拒绝。
// 后端两处会这么回：403（compute.py::_require_owned 的安全护栏）与
// 400（registry.stop_instance_local 的 RuntimeError）。两个码都要留
// —— 真正的手动禁用失败（进程 kill 失败等）也走 400，所以必须再匹配
// 文案，不能只看 status。命中时调用方静默：远端算力本就不可操作，
// 弹窗只会让用户以为点错了。
const PEER_REJECT_HINT = /远端\s*peer|本机无权(停止|bind|操作)|来自\s*\S+/;
function isRemotePeerRejection(status, text) {
  if (status !== 400 && status !== 403) return false;
  return PEER_REJECT_HINT.test(String(text || ""));
}

// 从错误响应里取出**人话**原因。FastAPI 的 HTTPException body 是
// {"detail": "..."} —— 直接把 raw body 弹给用户会看到带引号的 JSON 串
// （{"detail":"npu_index=1 越界：…"}）。不是 JSON 的 body 原文就是原因。
function computeErrorDetail(status, raw) {
  const text = String(raw || "");
  if (!text) return "HTTP " + status;
  try {
    const j = JSON.parse(text);
    if (j && typeof j.detail === "string") return j.detail;
    if (j && typeof j.message === "string") return j.message;
  } catch (_) { /* 不是 JSON —— 原文就是原因 */ }
  return text;
}


const ComputeConfigPage = {
  initialized: false,
  _tickHandle: null,
  _snapshot: null,
  _system: null,        // /api/system-monitor 缓存
  _loading: false,
  _selectedTarget: {},  // {model_id: [npu_index, ...]} —— 用户勾选的卡（可多张）
  _pendingModels: new Set(),  // 在飞的启停请求（model_id）—— 防连点
  _peerSelectedTarget: {},    // {"<node_id>::<model_id>": ["0:0", ...]}
  _peerLastRunningSlots: {},  // {"<node_id>::<model_id>": "0:0,1:0"} —— 远端实际槽位变更检测
  _peerPendingActions: new Set(),
  _peerStartingActions: new Set(),
  _peerCollapsed: new Set(),
  _renderedPeerCard: {},      // {"<node_id>::<model_id>": {card, sig}}
  // 「已装 N/M」角标的数据源：/api/compute/model-repos 的清单（和下载弹框
  // 同一个口径）。30s 刷新一次 —— 不能 1Hz 拉，那个端点要扫本地模型目录。
  _repoInv: null,
  _repoInvAt: 0,
  _repoInvFetching: false,
  _dlHadActive: false,  // 上一 tick 是否有下载在跑 —— 用来发现「刚下载完」

  init() {
    if (this.initialized) return;
    this.initialized = true;
    document.getElementById("cc-stop-all")?.addEventListener("click", () => this.stopAll());
    document.getElementById("cc-refresh-models")
      ?.addEventListener("click", () => this.refreshModels());
  },

  // 重新扫描模型根目录。
  //
  // worker manifest 随模型文件夹分发，所以「装了哪些模型」是板子状态：
  // 用户从 HuggingFace clone 一个模型下来，本板就多一个模型。后台每
  // ~2s 自动扫一次，这个按钮是显式版本 —— clone 完等不及时点一下立刻生效。
  async refreshModels() {
    const btn = document.getElementById("cc-refresh-models");
    if (btn) btn.disabled = true;
    try {
      const r = await fetch(API_PREFIX + "/compute/refresh-models", {method: "POST"});
      if (!r.ok) {
        const text = await r.text();
        alert("刷新模型失败: " + text);
        return;
      }
      const data = await r.json();
      const installed = (data.installed || []).length;
      await this._reloadSnapshot();
      this._flashRefreshResult(installed);
    } catch (e) {
      alert("请求失败: " + e.message);
    } finally {
      if (btn) btn.disabled = false;
    }
  },

  // 刷新结果提示 —— 用「刷新模型」按钮自己的 title 提示，避免弹窗打断。
  _flashRefreshResult(installedCount) {
    const btn = document.getElementById("cc-refresh-models");
    if (!btn) return;
    const old = btn.getAttribute("title") || "";
    btn.setAttribute("title", `已刷新：当前安装 ${installedCount} 个模型`);
    setTimeout(() => btn.setAttribute("title", old), 4000);
  },

  // load() 有 _loading 守卫 —— 正在飞的时候直接调会立刻返回，界面停在旧
  // 快照。显式刷新时先等在飞的那次结束。
  async _reloadSnapshot() {
    for (let i = 0; i < 40 && this._loading; i++) {
      await new Promise((r) => setTimeout(r, 100));
    }
    await this.load();
  },

  async load() {
    if (this._loading) return;
    this._loading = true;
    try {
      const fetchCompute = () => fetch(API_PREFIX + "/compute", {
        cache: "no-store",
        headers: {"Cache-Control": "no-cache"},
      });
      const fetchSystem = () => fetch(API_PREFIX + "/system-monitor", {
        cache: "no-store",
        headers: {"Cache-Control": "no-cache"},
      });

      // 首屏：并行拉 compute + system-monitor。
      // 之后每 tick 只拉 compute（status 变化快）。system-monitor 不
      // 再高频轮询 —— 每次都会过 librknnsmi.so + libfastdds，3s 一
      // 次即可（v0.5 之前 fork rknn-smi 时它更扛不住，被砍到 3s）。
      const firstLoad = this._snapshot == null;
      // 下载状态与 compute 快照**并行**拉 —— 进度要在卡片上实时动，
      // 不能等 compute 回来再串行拉一次。
      const dlPromise = fetch(API_PREFIX + "/compute/model-download/status", {
        cache: "no-store",
      }).then((r) => (r.ok ? r.json() : null)).catch(() => null);
      // 「已装 N/M」角标的数据源 —— 30s 节流（见 _maybeFetchRepoInv）。
      // **不 await**：首次调用要访问镜像，可能几秒，不能拖慢 1Hz tick。
      this._maybeFetchRepoInv().then((j) => {
        if (j) this._updateDownloadCard();
      });
      const rComp = await fetchCompute();
      if (!rComp.ok) throw new Error("compute HTTP " + rComp.status);
      this._snapshot = await rComp.json();
      const dl = await dlPromise;
      if (dl) this._downloadStatus = dl;
      this._systemTickCount = (this._systemTickCount || 0) + 1;
      if (firstLoad || this._systemTickCount % 3 === 0) {
        // 每 3 个 compute tick（约 3s）刷新一次 system-monitor，
        // 顶部 3588 内存 + 每张 182x 卡显存 / 温度 / 功耗才能动。
        // librknnsmi.so ctypes 调用虽然比 fork rknn-smi 子进程轻，
        // 但 PCIe / sysfs 读仍然随每次拉取递增。3s 节拍已经够用。
        try {
          const rSys = await fetchSystem();
          if (rSys.ok) this._system = await rSys.json();
        } catch (_e) { /* 容错：不阻塞主路径 */ }
      }
      this.render();
    } catch (e) {
      // v0.8 调试兜底：this 在 tick 链路里偶尔丢失（setInterval 调
      // 裸 method 时 this 不是 ComputeConfigPage）。setFoot 不存在时
      // 直接 console.error，不让异常覆盖住 UI。
      console.error("ComputeConfigPage.load failed:", e);
      if (typeof this.setFoot === "function") {
        this.setFoot("加载失败: " + e.message, "danger");
      }
    } finally {
      this._loading = false;
    }
  },

  startTicking() {
    if (this._tickHandle) return;
    // v0.8 修复：setInterval callback 的 `this` 在 strict / 非严格
    // 模式下分别是 undefined / window，原来的箭头 form 在对象字面量
    // 里取 lexical `this` 也变成 undefined。改用 self capture 明确
    // 绑定到 ComputeConfigPage，避免 tick → load → render 链路里
    // `this` 丢失导致 setFoot 报 "not a function"。
    const self = this;
    this._tickHandle = setInterval(function () {
      if (!self._snapshot) return;
      self.load();
    }, 1000);
  },

  stopTicking() {
    if (this._tickHandle) {
      clearInterval(this._tickHandle);
      this._tickHandle = null;
    }
  },

  tick() {
    if (!this._snapshot) return;
    this.load();
  },

  async _postInstance(_npu_index, _model) {
    // Deprecated: replaced by _enableInstance. Kept as no-op stub so any
    // lingering caller doesn't crash. New callers should use the buttons
    // wired in _makeLocalCard.
  },

  async _deleteInstance(_npu_index, _model) {
    // Deprecated: replaced by _disableInstance.
  },

  async toggle(_model, _targetNpu) {
    // Deprecated: old switch UI removed in v0.7; replaced by three
    // explicit buttons (启用 / 重启 / 禁用) on _makeLocalCard.
  },

  async stopAll() {
    if (!confirm("确定要停止所有本地算力实例吗？\n"
                 + "（adopted peer 的实例不受影响；需要到对端机器操作）")) return;
    try {
      const r = await fetch(API_PREFIX + "/compute/stop-all", {method: "POST"});
      if (!r.ok) {
        const text = await r.text();
        alert("全部停止失败: " + text);
      }
    } catch (e) {
      alert("请求失败: " + e.message);
    }
    await this.load();
  },

  // -------------------------------------------------------------- render
  render() {
    this._renderMemStrip();
    this._renderBanners();
    this._renderServices();
    this._renderSummary();
  },

  // ---------- 顶部内存条（3588 系统内存 + 每张 RK182x 卡显存） ----------
  // 卡片选择规则：
  //   - 第一格固定显示 RK3588 系统内存（即使没有 NPU 卡也展示 psutil）。
  //   - 后续每张 RK182x 卡占一格，按 npu_index 升序。
  //   - /api/system-monitor 没拉到时只显示 RK3588，182x 显示 placeholder。
  _renderMemStrip() {
    const strip = document.getElementById("cc-mem-strip");
    if (!strip) return;
    strip.innerHTML = "";
    const sys = this._system || {};
    const cards = (this._snapshot && this._snapshot.cards) || [];

    // 3588 cell：永远先出。数据源 = /api/system-monitor.memory。
    strip.appendChild(this._makeMemCell({
      title: "RK3588 系统内存",
      sub:   "主控 SoC · LPDDR5 共享",
      usedMb:  sys.memory ? sys.memory.used_mb : null,
      totalMb: sys.memory ? sys.memory.total_mb : null,
      pct:     sys.memory ? sys.memory.percent : null,
      extra:   null,
    }));

    // 182x cells：以 wdnai 枚举（cards）作为唯一可信源。系统拓扑
    // 是 1× RK3588 主控（不占"算力卡"位置）+ N× RK182x 协卡。
    // v0.30 起 cards **只含本机 EP 协卡**，且 npu_index 就是**卡号**
    // （本机 EP 卡按 PCI BDF 排序后的序号，0 起）—— 对端机器上下线
    // 不再让这里的编号漂移。后端口径见 app.core.compute.cards。
    // 后续如增减协卡，调这里的 MAX_RK182X_CARDS 即可。
    const devices = (sys.npu && sys.npu.devices) || [];
    const npuByIdx = new Map(devices.map(d => [d.index, d]));
    const cardByIdx = new Map(cards.map(c => [c.npu_index, c]));
    // 遥测行 ↔ 算力卡：**按 bus_id 对齐**，不要按 index。
    //
    // 两边的枚举顺序不是一回事：卡片的 npu_index 来自 wdnai 的
    // RKNN3Lite 探测，遥测行的 index 是 wdnai get_devices_id() 的下标 ——
    // 两次探测看到的设备集合可以不同（mdns 发现的对端机器上下线、
    // PCIe 卡重新枚举），一旦不同，按 index 配对就会把 A 卡的温度画到
    // B 卡上（静默出错，不报错）。
    const npuByBus = new Map(
      devices.filter(d => d.bus_id).map(d => [d.bus_id, d])
    );
    // 遥测链路无响应时，/api/system-monitor 会带 reason 且 available=false。
    // 把原因写到每张算力卡上 —— 否则用户只看到一堆 "--"，分不清是
    // 「没数据」还是「链路坏了」。
    const npuNote = (sys.npu && sys.npu.available === false && sys.npu.reason)
      ? sys.npu.reason
      : null;

    const MAX_RK182X_CARDS = CC_MAX_RK182X_CARDS;
    // 按 npu_index 升序固定位置 —— 与 label "RK182x #N" 完全对齐，
    // 位置 1 ↔ #0、位置 2 ↔ #1，跨刷新稳定。详见 _sortNpuCards。
    //
    // **只列算力卡位**（``_modelCards``）：多画一格跑不了模型的卡，会让
    // 用户以为还有第二张卡可用（选它就会失败）。
    let rk182xCards = this._sortNpuCards(this._modelCards(cards))
      .slice(0, MAX_RK182X_CARDS);

    // wdnai 完全枚举不到 NPU 时，librknnsmi 兜底一次（host 没有 wdnai
    // / rknn3 的开发板情况），同样按 name 排序后再 cap。
    if (rk182xCards.length === 0 && devices.length > 0) {
      const seen = new Set();
      const fallback = [];
      for (const d of devices) {
        if (seen.has(d.index)) continue;
        seen.add(d.index);
        fallback.push({
          npu_index: d.index,
          device_id: d.id || null,
          // 这张卡本来就是从遥测行造出来的，直接挂上，别再绕 index 猜。
          telemetry: d,
        });
        if (fallback.length >= MAX_RK182X_CARDS) break;
      }
      rk182xCards = fallback.sort((a, b) => {
        const idxA = (a.npu_index || 0) - (b.npu_index || 0);
        if (idxA !== 0) return idxA;
        const da = (a.device_id || "").toString();
        const db = (b.device_id || "").toString();
        return da.localeCompare(db);
      });
    }

    if (rk182xCards.length === 0) {
      // 没有 182x —— 给一个 placeholder 占位，避免整行塌陷。
      const ph = document.createElement("div");
      ph.className = "cc-mem-cell is-missing";
      const t = document.createElement("div");
      t.className = "cc-mem-cell-head";
      const ti = document.createElement("span");
      ti.className = "cc-mem-cell-title";
      ti.textContent = "RK182x #0";
      t.appendChild(ti);
      ph.appendChild(t);
      const m = document.createElement("div");
      m.className = "cc-mem-cell-meta";
      m.textContent = "未检测到协卡";
      ph.appendChild(m);
      strip.appendChild(ph);
    } else {
      // enumerate index 就是 NPU 编号 —— 第 1 张 182x 是 #0，跟下面
      // 算力卡「运行在」的 #N 与系统信息页 NPU #N 完全对齐。
      // 排序已固定（见上方 _sortNpuCards），每张物理卡始终落在同一格。
      for (const card of rk182xCards) {
        const idx = card.npu_index;
        // 优先按 bus_id 配对；card.device_id 为空（只知道序号）时才退回 index。
        const dev = card.telemetry
          || npuByBus.get(card.device_id)
          || (card.device_id ? null : npuByIdx.get(idx));
        strip.appendChild(this._makeMemCell({
          title: `RK182x #${idx}`,
          sub:   card.device_id || `npu #${idx}`,
          usedMb:  dev ? dev.mem_used_mb : null,
          totalMb: dev ? dev.mem_total_mb : null,
          pct:     dev && dev.mem_used_mb != null && dev.mem_total_mb
                    ? (dev.mem_used_mb / dev.mem_total_mb) * 100 : null,
          extra:   dev ? {
            temp:    dev.temp_c,
            power:   dev.power_mw,
            npuPct:  dev.npu_percent,
            status:  dev.status,
          } : null,
          note:    npuNote,
        }));
      }
    }
  },

  _makeMemCell({title, sub, usedMb, totalMb, pct, extra, note}) {
    const cell = document.createElement("div");
    cell.className = "cc-mem-cell";

    const head = document.createElement("div");
    head.className = "cc-mem-cell-head";
    const titleEl = document.createElement("span");
    titleEl.className = "cc-mem-cell-title";
    titleEl.textContent = title;
    head.appendChild(titleEl);
    const pctEl = document.createElement("span");
    pctEl.className = "cc-mem-cell-pct";
    if (pct == null) {
      pctEl.textContent = "--";
    } else {
      pctEl.textContent = fmtNum(pct, 1) + " %";
      if (pct >= 90)      pctEl.classList.add("is-crit");
      else if (pct >= 70) pctEl.classList.add("is-warn");
    }
    head.appendChild(pctEl);
    cell.appendChild(head);

    const bar = document.createElement("div");
    bar.className = "cc-mem-bar";
    const fill = document.createElement("div");
    fill.className = "cc-mem-bar-fill";
    if (pct != null) {
      fill.style.width = Math.min(100, Math.max(0, pct)) + "%";
      if (pct >= 90)      fill.classList.add("is-crit");
      else if (pct >= 70) fill.classList.add("is-warn");
    }
    bar.appendChild(fill);
    cell.appendChild(bar);

    const meta = document.createElement("div");
    meta.className = "cc-mem-cell-meta";
    const usedText  = usedMb  != null ? fmtBytes(usedMb)  : "已用 --";
    const totalText = totalMb != null ? fmtBytes(totalMb) : "--";
    meta.textContent = `${usedText} / ${totalText}`;
    cell.appendChild(meta);

    if (sub) {
      const subEl = document.createElement("div");
      subEl.className = "cc-mem-cell-meta";
      subEl.textContent = sub;
      subEl.title = sub;
      cell.appendChild(subEl);
    }
    if (extra) {
      const ex = document.createElement("div");
      ex.className = "cc-mem-cell-meta";
      const parts = [];
      if (extra.temp != null)   parts.push(extra.temp.toFixed(1) + "°C");
      if (extra.npuPct != null) parts.push("NPU " + fmtNum(extra.npuPct, 0) + "%");
      if (extra.power != null)  parts.push((extra.power / 1000).toFixed(2) + " W");
      if (extra.status)         parts.push(extra.status);
      ex.textContent = parts.join(" · ");
      cell.appendChild(ex);
    }
    // 遥测链路无响应时，把**原因**直接写在卡上 —— 否则用户只看到一堆
    // "--"，分不清是「没有数据」还是「链路坏了」。
    if (note) {
      const nt = document.createElement("div");
      nt.className = "cc-mem-cell-meta is-warn";
      nt.textContent = note;
      nt.title = note;
      cell.appendChild(nt);
    }
    return cell;
  },

  // ---------- 顶部告警条 ----------
  _renderBanners() {
    const stack = document.getElementById("cc-banner-stack");
    if (!stack) return;
    const snap = this._snapshot || {};
    // missing_model_dir 单独在算力卡上提示，不进红色 banner —— 它
    // 是资源/环境缺失，不是真正的启动错误。
    // v0.15: 三个 banner 入口都按 isLocalComputeSource 过滤,本机无权
    // 干预的 adopted 远端 peer 不产生告警(详情见 _detectStuck / 错误桶)。
    const errored = (snap.instances || []).filter(
      i => i.status === "error" && isLocalComputeSource(i._source));
    const missingDirs = (snap.instances || []).filter(
      i => i.status === "missing_model_dir" && isLocalComputeSource(i._source));
    const stuck = this._detectStuck(snap);

    stack.innerHTML = "";

    if (errored.length) {
      // 按 source 分桶 —— 用户主动启的（spawned）、本机孤儿
      // （adopted_local，从上次 reload 留下的 worker）、远端 peer
      // （adopted，本机无权操作）三类的"出错了"含义完全不同。混在
      // 一起报"X 个算力实例启动失败"会让用户误以为是自己点的启用失败。
      const buckets = {
        spawned: [],
        adopted_local: [],
        adopted: [],
      };
      for (const inst of errored) {
        const k = inst._source in buckets ? inst._source : "spawned";
        buckets[k].push(inst);
      }
      const renderBucket = (kind, title, list) => {
        if (!list.length) return;
        const ul = document.createElement("ul");
        ul.className = "cc-banner-list";
        for (const inst of list) {
          const li = document.createElement("li");
          const head = document.createElement("div");
          const label = inst.label || inst.model;
          let line;
          if (inst._source === "adopted_local") {
            const pid = inst.pid ? ` · PID ${inst.pid}` : "";
            line = `${label}${pid} · NPU #${this._npuLabel(inst)}`;
            head.title = `本机孤儿 worker（uvicorn reload 残留），无 Popen 句柄；要清理请 kill ${inst.pid}`;
          } else if (inst._source === "adopted") {
            const peerLabel = inst._peer_name || "远端";
            line = `${label} @ ${peerLabel} · NPU #${this._npuLabel(inst)}`;
            head.title = `远端 peer 提供的 service，本机无权操作`;
          } else {
            line = `${label} · NPU #${this._npuLabel(inst)}`;
          }
          head.textContent = line;
          li.appendChild(head);
          const msg = document.createElement("pre");
          msg.className = "cc-banner-msg";
          msg.textContent = inst.error || "(无错误信息)";
          li.appendChild(msg);
          // 单条错误右侧加 ✕，清掉这一条
          const clearBtn = document.createElement("button");
          clearBtn.type = "button";
          clearBtn.className = "cc-banner-row-clear";
          clearBtn.textContent = "✕";
          clearBtn.title = `清掉 ${inst.model} 的错误`;
          clearBtn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            this._clearErrors(inst.model);
          });
          li.appendChild(clearBtn);
          ul.appendChild(li);
        }
        stack.appendChild(this._makeBanner({
          kind: kind,
          icon: kind === "is-error" ? "✖" : "⚠",
          title: title(list),
          body: ul,
          actions: [
            // v0.8 修复：之前误调 stopAll；banner 应该只清错误状态，
            // 不影响正在跑的 worker / capability。
            {label: "全部清空", onClick: () => this._clearErrors(null)},
          ],
        }));
      };

      // 三类按顺序渲染；标题文案区分清楚。
      // v0.15: 删除 buckets.adopted 整桶 —— 远端 peer 本机无权操作,
      // "对端失联"banner 违反"banner 只对本机算力响"原则(per-card 卡片
      // 仍会显示 adopted state dot / error 文案,信息保留)。
      renderBucket("is-error",
        (l) => `${l.length} 个算力实例启动失败（用户主动启用）`,
        buckets.spawned);
      renderBucket("is-warn",
        (l) => `${l.length} 个本机孤儿 worker 异常（reload 残留，需 kill PID 清理）`,
        buckets.adopted_local);
    }

    if (missingDirs.length) {
      const ul = document.createElement("ul");
      ul.className = "cc-banner-list";
      for (const inst of missingDirs) {
        const li = document.createElement("li");
        const head = document.createElement("div");
        head.textContent = `${inst.label || inst.model}${inst.model_dir ? " · " + inst.model_dir : ""}`;
        li.appendChild(head);
        ul.appendChild(li);
      }
      stack.appendChild(this._makeBanner({
        kind: "is-warn",
        icon: "⚠",
        title: `${missingDirs.length} 个算力模型目录缺失（不算"启动失败"，补齐后 toggle 一下）`,
        body: ul,
        actions: [
          {label: "刷新", onClick: () => this.load()},
        ],
      }));
    }

    // boot 时被裁掉的 autostart 条目 —— 「配了自启但没起来」必须让用户
    // 看见。以前只在服务日志里躺一行 INFO，UI 上完全无感（真机症状：
    // 卡号漂移导致一条 autostart 被丢弃 → 少起一个实例，用户不知道）。
    const skipped = snap.autostart_skipped || [];
    if (skipped.length) {
      const ul = document.createElement("ul");
      ul.className = "cc-banner-list";
      for (const s of skipped) {
        const li = document.createElement("li");
        const head = document.createElement("div");
        const no = Array.isArray(s.npu_index)
          ? s.npu_index.join("+")
          : String(s.npu_index);
        head.textContent = `${s.model} · NPU #${no}`;
        li.appendChild(head);
        const msg = document.createElement("pre");
        msg.className = "cc-banner-msg";
        msg.textContent = s.reason || "(未生效)";
        li.appendChild(msg);
        ul.appendChild(li);
      }
      stack.appendChild(this._makeBanner({
        kind: "is-warn",
        icon: "⚠",
        title: `${skipped.length} 条开机自启配置未生效（卡号不存在或与其它模型冲突）`,
        body: ul,
        actions: [
          {label: "刷新", onClick: () => this.load()},
        ],
      }));
    }

    if (stuck.length) {
      const ul = document.createElement("ul");
      ul.className = "cc-banner-list";
      for (const s of stuck) {
        const li = document.createElement("li");
        li.textContent = `${s.label} · NPU #${this._npuLabel(s)} · ${s.status} 累计 ${s.elapsed}s`;
        ul.appendChild(li);
      }
      stack.appendChild(this._makeBanner({
        kind: "is-warn",
        icon: "⚠",
        title: `${stuck.length} 个实例加载疑似卡住`,
        body: ul,
        actions: [
          {label: "刷新", onClick: () => this.load()},
        ],
      }));
    }
  },

  _makeBanner({kind, icon, title, body, actions}) {
    const el = document.createElement("div");
    el.className = `cc-banner ${kind}`;
    const iconEl = document.createElement("span");
    iconEl.className = "cc-banner-icon";
    iconEl.textContent = icon;
    const bodyEl = document.createElement("div");
    bodyEl.className = "cc-banner-body";
    const t = document.createElement("div");
    t.className = "cc-banner-title";
    t.textContent = title;
    bodyEl.appendChild(t);
    if (body) bodyEl.appendChild(body);
    el.appendChild(iconEl);
    el.appendChild(bodyEl);
    if (actions && actions.length) {
      const acts = document.createElement("div");
      acts.className = "cc-banner-actions";
      for (const a of actions) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "cc-banner-btn";
        btn.textContent = a.label;
        btn.addEventListener("click", a.onClick);
        acts.appendChild(btn);
      }
      el.appendChild(acts);
    }
    return el;
  },

  _detectStuck(snap) {
    const now = Date.now() / 1000;
    const perModel = snap.estimated_init_seconds_per_model || {};
    const out = [];
    for (const inst of snap.instances || []) {
      if (inst.status !== "queued" && inst.status !== "loading") continue;
      // v0.15: 过滤 adopted —— 它的 started_at 是 adopt 时刻(进程内全程
      // 不变),now - started_at 必然累积上千秒,触发假阳性卡住告警。
      if (!isLocalComputeSource(inst._source)) continue;
      const est = perModel[inst.model_id] ?? snap.default_estimated_init_seconds ?? 10;
      const startTs = inst.status === "queued"
        ? (inst.queued_at || 0)
        : (inst.started_at || inst.queued_at || 0);
      const elapsed = Math.max(0, Math.round(now - startTs));
      const threshold = est * 2 + 30;
      if (elapsed >= threshold) {
        out.push({...inst, elapsed, threshold});
      }
    }
    return out;
  },

  // 清空错误 banner —— POST /api/compute/clear-errors
  // ``modelId=null`` 清全部；'' 也走清全部
  async _clearErrors(modelId) {
    try {
      const r = await fetch(API_PREFIX + "/compute/clear-errors", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({model_id: modelId || null}),
      });
      if (!r.ok) {
        const text = await r.text();
        alert(`清空错误失败 (HTTP ${r.status}): ${text}`);
      }
    } catch (e) {
      alert("请求失败: " + e.message);
    }
    await this.load();
  },

  // ---------- 两栏 compute service 卡片 (v0.7 + wdn-cluster) ----------
  //   * 本机算力栏（平铺）：spawned / adopted_local / unavailable
  //   * 网络算力栏（按在线远端设备分组，每设备一框，无论是否启模型均显示）：
  //     数据源为 ``snapshot.peers``（wdn-cluster 实时同步），每框内渲染该
  //     远端板已安装的全部模型，支持远程选卡启停 / 重启 / 全部关闭。
  _renderServices() {
    const localRoot = document.getElementById("cc-local-cards");
    const peerRoot  = document.getElementById("cc-peer-cards");
    if (!localRoot || !peerRoot) return;
    const snap = this._snapshot || {};
    this._renderLocalServices(snap, localRoot);
    this._renderClusterPeers(snap, peerRoot);
  },

  _renderLocalServices(snap, localRoot) {
    const cards = snap.cards || [];
    const rawServices = (snap.services || []).filter(s => s._source !== "adopted");

    if (!rawServices.length) {
      // 清掉残留本地卡片
      for (const prev of Object.values(this._renderedCard || {})) {
        try { if (prev && prev.card) prev.card.remove(); } catch (_e) {}
      }
      this._renderedCard = {};
      const empty = this._emptyNode
        || (this._emptyNode = document.createElement("div"));
      empty.className = "cc-services-empty";
      empty.innerHTML = "本板尚未安装任何模型 —— worker 配置随模型文件夹一起分发，"
        + "把模型文件夹放到模型根目录（"
        + "<code>"
        + (snap.models_root || "（见基础配置的模型路径）")
        + "</code>）后点「刷新模型」，或点下方「模型下载」卡片直接拉取。";
      if (empty.parentNode !== localRoot) localRoot.appendChild(empty);
      this._appendDownloadCard(localRoot);
      return;
    }
    if (this._emptyNode && this._emptyNode.parentNode) {
      this._emptyNode.remove();
    }

    const ordered = [];
    const seen = new Set();
    const seenKey = (s) => `${s.model_id}__${s._source || ""}`;
    for (const id of (snap.preset_order || [])) {
      for (const s of rawServices.filter(x => x.model_id === id)) {
        const k = seenKey(s);
        if (!seen.has(k)) { ordered.push(s); seen.add(k); }
      }
    }
    for (const s of rawServices) {
      const k = seenKey(s);
      if (!seen.has(k)) { ordered.push(s); seen.add(k); }
    }

    const prevCard = this._renderedCard || {};
    const newCard = {};
    const newOrder = [];

    for (const s of ordered) {
      const meta = this._buildCardMeta(s, snap);
      const k = seenKey(s);
      const prev = prevCard[k];
      if (prev && prev.card && prev.card.parentNode && prev.card._h) {
        this._updateLocalCardState(prev.card, s, meta, cards);
        if (prev.card.parentNode !== localRoot) {
          prev.card.remove();
          localRoot.appendChild(prev.card);
        }
        newCard[k] = prev;
        newOrder.push({model_id: s.model_id, container: localRoot, card: prev.card});
        continue;
      }
      if (prev && prev.card && prev.card.parentNode) {
        prev.card.parentNode.removeChild(prev.card);
      }
      const card = this._makeLocalCard(s.model_id, meta, s, cards);
      newCard[k] = { card, isLocal: true };
      newOrder.push({model_id: s.model_id, container: localRoot, card});
    }

    this._appendDownloadCard(localRoot, newOrder);

    for (let i = newOrder.length - 1; i >= 0; i--) {
      const item = newOrder[i];
      const desiredNext = i + 1 < newOrder.length ? newOrder[i + 1].card : null;
      if (item.card.parentNode !== localRoot) {
        localRoot.insertBefore(item.card, desiredNext);
      } else if (item.card.nextSibling !== desiredNext) {
        localRoot.insertBefore(item.card, desiredNext);
      }
    }

    this._renderedCard = newCard;
    for (const [mid, prev] of Object.entries(prevCard)) {
      if (!(mid in newCard)) {
        try { prev.card.remove(); } catch (_e) {}
      }
    }
  },

  _buildCardMeta(s, sourceSnap) {
    const estMap = (sourceSnap && sourceSnap.estimated_init_seconds_per_model) || {};
    const defEst = (sourceSnap && sourceSnap.default_estimated_init_seconds) || 30;
    return {
      label:                  s.label || s.model_id,
      capability_types:       s.capability_types || [],
      memory_estimate_mb:     s.memory_estimate_mb || 0,
      estimated_init_seconds: estMap[s.model_id] || defEst,
      submodels:              [],
      description:            s.description || "",
      requires_cards:         numOrDefault(s.requires_cards, 1),
      max_replicas_per_card:  Number(s.max_replicas_per_card || 1),
      requires_devices:       numOrDefault(s.requires_devices, 1),
      card_requirements:      s.card_requirements || null,
      available_targets:      s.available_targets || ["182x"],
    };
  },

  // 网络算力栏（wdn-cluster）
  _renderClusterPeers(snap, peerRoot) {
    const peers = Array.isArray(snap.peers) ? snap.peers : [];
    const prevFrames = this._renderedPeerFrame || {};
    const newFrames = {};
    const prevPeerCards = this._renderedPeerCard || {};
    const newPeerCards = {};

    for (const peer of peers) {
      const nodeId = peer.node_id;
      if (!nodeId) continue;

      let frameEntry = prevFrames[nodeId];
      if (!frameEntry || !frameEntry.frame) {
        frameEntry = this._makePeerDeviceFrame(peer);
      }
      // 折叠该远端板的 services（同 model_id 多卡/多副本折叠成一张卡，按 preset_order 排）
      const peerSvcs = this._collapsePeerServices(peer);
      this._updatePeerDeviceFrame(frameEntry, peer, peerSvcs);
      newFrames[nodeId] = frameEntry;

      const grid = frameEntry.grid;
      const orderedCards = [];

      for (const s of peerSvcs) {
        const cardKey = `${nodeId}::${s.model_id}`;
        const meta = this._buildCardMeta(s, peer);
        let entry = prevPeerCards[cardKey];
        if (entry && entry.card && entry.card._h) {
          this._updateRemoteModelCardState(entry.card, peer, s, meta);
        } else {
          if (entry && entry.card && entry.card.parentNode) {
            entry.card.parentNode.removeChild(entry.card);
          }
          const card = this._makeRemoteModelCard(peer, s.model_id, meta, s);
          entry = { card };
        }
        newPeerCards[cardKey] = entry;
        orderedCards.push(entry.card);
      }

      // 反向 insertBefore 原地保序（不 detach 已有节点，避免失焦）
      for (let i = orderedCards.length - 1; i >= 0; i--) {
        const card = orderedCards[i];
        const desiredNext = i + 1 < orderedCards.length ? orderedCards[i + 1] : null;
        if (card.parentNode !== grid) {
          grid.insertBefore(card, desiredNext);
        } else if (card.nextSibling !== desiredNext) {
          grid.insertBefore(card, desiredNext);
        }
      }

      // 远端板空态提示（未完成首次同步 / 0 个已装模型）
      if (!peer.synced) {
        frameEntry.emptyEl.textContent = peer.sync_error
          ? `正在同步设备算力信息…（${peer.sync_error}）`
          : "设备在线，正在同步算力信息…";
        frameEntry.emptyEl.style.display = "";
      } else if (orderedCards.length === 0) {
        frameEntry.emptyEl.textContent = "该设备在线，但尚未安装任何模型。";
        frameEntry.emptyEl.style.display = "";
      } else {
        frameEntry.emptyEl.style.display = "none";
      }
    }

    // 清理已下线设备的旧卡片
    for (const [k, prev] of Object.entries(prevPeerCards)) {
      if (!(k in newPeerCards)) {
        try { if (prev && prev.card) prev.card.remove(); } catch (_e) {}
      }
    }
    this._renderedPeerCard = newPeerCards;

    // 按 peers 顺序把 frame 挂到 peerRoot
    for (let i = 0; i < peers.length; i++) {
      const f = newFrames[peers[i].node_id];
      if (!f) continue;
      const prevFrame = i > 0 ? newFrames[peers[i - 1].node_id]?.frame : null;
      const desiredNext = prevFrame ? prevFrame.nextSibling : peerRoot.firstChild;
      if (f.frame.parentNode !== peerRoot) {
        if (prevFrame && prevFrame.parentNode === peerRoot) {
          peerRoot.insertBefore(f.frame, prevFrame.nextSibling);
        } else {
          peerRoot.appendChild(f.frame);
        }
      } else if (prevFrame && f.frame.previousSibling !== prevFrame) {
        peerRoot.insertBefore(f.frame, prevFrame.nextSibling);
      } else if (i === 0 && f.frame !== desiredNext && desiredNext && desiredNext.id !== "cc-peer-empty") {
        peerRoot.insertBefore(f.frame, desiredNext);
      }
    }

    // 移除已下线设备的 frame
    for (const [nid, prev] of Object.entries(prevFrames)) {
      if (!(nid in newFrames)) {
        try { if (prev && prev.frame) prev.frame.remove(); } catch (_e) {}
      }
    }
    this._renderedPeerFrame = newFrames;

    const peerEmpty = document.getElementById("cc-peer-empty");
    if (peerEmpty) {
      peerEmpty.classList.toggle("hidden", peers.length > 0);
    }
  },

  _collapsePeerServices(peer) {
    const raw = (peer && Array.isArray(peer.services)) ? peer.services : [];
    const order = (peer && Array.isArray(peer.preset_order)) ? peer.preset_order : [];
    // 同 model_id 可能多卡运行：挑状态优先级最高的一条作为主状态代表
    const statusRank = { running: 0, loading: 1, error: 2, missing_model_dir: 3, not_loaded: 4, unavailable: 5 };
    const byModel = new Map();
    for (const s of raw) {
      if (!s || !s.model_id) continue;
      const cur = byModel.get(s.model_id);
      if (!cur) {
        byModel.set(s.model_id, s);
      } else {
        const rNew = statusRank[s.status] ?? 9;
        const rCur = statusRank[cur.status] ?? 9;
        if (rNew < rCur) byModel.set(s.model_id, s);
      }
    }
    const out = [];
    const used = new Set();
    for (const id of order) {
      if (byModel.has(id)) {
        out.push(byModel.get(id));
        used.add(id);
      }
    }
    for (const [id, s] of byModel.entries()) {
      if (!used.has(id)) out.push(s);
    }
    return out;
  },

  _makePeerDeviceFrame(peer) {
    const nodeId = peer.node_id;
    const frame = document.createElement("section");
    frame.className = "cc-device-frame";
    frame.dataset.nodeId = nodeId;

    const head = document.createElement("header");
    head.className = "cc-device-head";

    const dot = document.createElement("span");
    dot.className = "cc-device-dot";
    head.appendChild(dot);

    const title = document.createElement("h3");
    title.className = "cc-device-title";
    head.appendChild(title);

    const metaEl = document.createElement("span");
    metaEl.className = "cc-device-meta";
    head.appendChild(metaEl);

    const actions = document.createElement("div");
    actions.className = "cc-device-actions";

    const refreshBtn = document.createElement("button");
    refreshBtn.type = "button";
    refreshBtn.className = "cc-device-btn";
    refreshBtn.textContent = "刷新模型";
    refreshBtn.title = "重新扫描该远端板的模型目录并刷新状态";
    refreshBtn.addEventListener("click", () => this._refreshPeerModels(nodeId));
    actions.appendChild(refreshBtn);

    const stopAllBtn = document.createElement("button");
    stopAllBtn.type = "button";
    stopAllBtn.className = "cc-device-btn cc-device-btn-danger";
    stopAllBtn.textContent = "全部关闭";
    stopAllBtn.title = "卸载并关闭该远端板上的全部运行中模型，释放 NPU 显存";
    stopAllBtn.addEventListener("click", () => this._stopAllPeer(nodeId));
    actions.appendChild(stopAllBtn);

    const collapseBtn = document.createElement("button");
    collapseBtn.type = "button";
    collapseBtn.className = "cc-device-btn";
    collapseBtn.addEventListener("click", () => {
      if (this._peerCollapsed.has(nodeId)) {
        this._peerCollapsed.delete(nodeId);
      } else {
        this._peerCollapsed.add(nodeId);
      }
      const collapsed = this._peerCollapsed.has(nodeId);
      frame.classList.toggle("is-collapsed", collapsed);
      const curPeer = this._findPeerInSnapshot(nodeId) || peer;
      const curSvcs = this._collapsePeerServices(curPeer);
      const activeCnt = curSvcs.filter(s => this._isPeerServiceActive(curPeer, s)).length;
      const hasActive = activeCnt > 0;
      frame.classList.toggle("has-active-cards", hasActive);
      this._syncPeerCollapseButton(collapseBtn, collapsed, hasActive, curSvcs.length, activeCnt);
    });
    actions.appendChild(collapseBtn);

    head.appendChild(actions);
    frame.appendChild(head);

    const telemBar = document.createElement("div");
    telemBar.className = "cc-device-telemetry";
    frame.appendChild(telemBar);

    const emptyEl = document.createElement("div");
    emptyEl.className = "cc-device-empty";
    emptyEl.style.display = "none";
    frame.appendChild(emptyEl);

    const grid = document.createElement("div");
    grid.className = "cc-device-cards";
    frame.appendChild(grid);

    return {
      frame, dot, title, metaEl, refreshBtn, stopAllBtn, collapseBtn,
      telemBar, emptyEl, grid, lastTelemSig: "",
    };
  },

  _isPeerServiceActive(peer, svc) {
    if (!svc) return false;
    const st = svc.status || "";
    const tr = svc.transition || "";
    if (st === "running" || st === "loading" || st === "queued" || tr === "loading") {
      return true;
    }
    const nodeId = peer && peer.node_id;
    if (nodeId && svc.model_id && this._peerStartingActions
        && this._peerStartingActions.has(`${nodeId}::${svc.model_id}`)) {
      return true;
    }
    return false;
  },

  _syncPeerCollapseButton(collapseBtn, collapsed, hasActiveCards, modelCount, activeCardCount) {
    if (!collapseBtn) return;
    if (collapsed) {
      collapseBtn.textContent = hasActiveCards ? "展开全部 ▸" : "展开 ▸";
      collapseBtn.title = hasActiveCards
        ? `展开该设备的全部 ${modelCount} 个模型（当前保持显示 ${activeCardCount} 个启动中/运行中模型）`
        : "展开该设备的模型列表";
    } else {
      collapseBtn.textContent = "收起 ▾";
      collapseBtn.title = hasActiveCards
        ? "收起未启用的模型卡片（保留正在启动和已启动的模型）"
        : "收起该设备卡片";
    }
  },

  _updatePeerDeviceFrame(entry, peer, peerSvcs) {
    const nodeId = peer.node_id;
    const label = peer.ip ? `${peer.device_name}@${peer.ip}` : (peer.device_name || nodeId);
    entry.title.textContent = label;
    entry.title.title = `节点 ${nodeId} · 主机 ${peer.hostname || "--"} · rev=${peer.state_rev ?? 0}`;
    entry.dot.classList.toggle("is-syncing", !peer.synced || !peer.last_sync_ok);
    entry.dot.title = peer.synced && peer.last_sync_ok
      ? `在线 · 已实时同步 (rev=${peer.state_rev ?? 0})`
      : (peer.sync_error ? `同步异常: ${peer.sync_error}` : "同步中…");

    const collapsedSvcs = Array.isArray(peerSvcs) ? peerSvcs : this._collapsePeerServices(peer);
    const modelCount = collapsedSvcs.length;
    const activeCardCount = collapsedSvcs.filter(s => this._isPeerServiceActive(peer, s)).length;
    const hasActiveCards = activeCardCount > 0;
    const activeInsts = (peer.instances || []).length;
    const statusParts = [`${peer.card_count || 0} 张算力卡`];
    if (peer.running_count) statusParts.push(`${peer.running_count} 运行中`);
    if (peer.loading_count) statusParts.push(`${peer.loading_count} 加载中`);
    if (peer.error_count)   statusParts.push(`${peer.error_count} 异常`);
    if (!peer.running_count && !peer.loading_count && !peer.error_count) {
      statusParts.push("空闲");
    }
    statusParts.push(`共 ${modelCount} 模型`);
    entry.metaEl.textContent = statusParts.join(" · ");

    const stopKey = `${nodeId}::__stop_all__`;
    const stoppingAll = this._peerPendingActions.has(stopKey);
    const peerRunningSvcs = collapsedSvcs.filter(s => s.status === "running" || s.status === "loading");
    const peerIdleRunningCount = peerRunningSvcs.filter(
      s => !Array.isArray(s.consumers) || s.consumers.length === 0
    ).length;
    const allRunningOccupied = peerRunningSvcs.length > 0 && peerIdleRunningCount === 0;
    entry.stopAllBtn.disabled = stoppingAll
      || (activeInsts === 0 && !peer.running_count && !peer.loading_count)
      || allRunningOccupied;
    entry.stopAllBtn.textContent = stoppingAll ? "关闭中…" : "全部关闭";
    entry.stopAllBtn.title = allRunningOccupied
      ? "该远端设备上所有运行中模型均正被应用使用，不允许远程关闭"
      : (peerRunningSvcs.length > peerIdleRunningCount
          ? "仅关闭该远端板上的空闲模型（正被应用占用的模型会自动跳过）"
          : "卸载并关闭该远端板上的全部运行中模型，释放 NPU 显存");

    const refKey = `${nodeId}::__refresh__`;
    entry.refreshBtn.disabled = this._peerPendingActions.has(refKey);

    const collapsed = this._peerCollapsed.has(nodeId);
    entry.frame.classList.toggle("is-collapsed", collapsed);
    entry.frame.classList.toggle("has-active-cards", hasActiveCards);
    this._syncPeerCollapseButton(
      entry.collapseBtn, collapsed, hasActiveCards, modelCount, activeCardCount
    );

    // 远端板显存 / 内存摘要条
    const telem = peer.telemetry || {};
    const npuDevs = (telem.npu && telem.npu.devices) || [];
    const mem = telem.memory || null;
    const peerCards = this._sortNpuCards(this._peerModelCards(peer));
    const npuByBus = new Map(npuDevs.filter(d => d && d.bus_id).map(d => [d.bus_id, d]));
    const npuByIdx = new Map(npuDevs.filter(d => d && d.index != null).map(d => [d.index, d]));

    const pills = [];
    if (mem && mem.used_mb != null && mem.total_mb) {
      const pct = mem.percent != null ? mem.percent : (mem.used_mb / mem.total_mb) * 100;
      pills.push({
        text: `RK3588: ${fmtBytes(mem.used_mb)} / ${fmtBytes(mem.total_mb)} (${fmtNum(pct, 0)}%)`,
        cls: pct >= 90 ? "is-crit" : (pct >= 75 ? "is-warn" : ""),
      });
    }
    for (const c of peerCards) {
      const dev = npuByBus.get(c.device_id) || npuByIdx.get(c.npu_index);
      if (dev && dev.mem_used_mb != null && dev.mem_total_mb) {
        const pct = (dev.mem_used_mb / dev.mem_total_mb) * 100;
        const tempStr = dev.temp_c != null ? ` · ${dev.temp_c.toFixed(0)}°C` : "";
        pills.push({
          text: `RK182x #${c.npu_index}: ${fmtBytes(dev.mem_used_mb)} / ${fmtBytes(dev.mem_total_mb)}${tempStr}`,
          cls: pct >= 90 ? "is-crit" : (pct >= 70 ? "is-warn" : ""),
        });
      } else {
        pills.push({
          text: `RK182x #${c.npu_index}${c.device_id ? " (" + c.device_id + ")" : ""}`,
          cls: "",
        });
      }
    }
    const telemSig = pills.map(p => `${p.text}|${p.cls}`).join(";;");
    if (entry.lastTelemSig !== telemSig) {
      entry.telemBar.innerHTML = "";
      for (const p of pills) {
        const span = document.createElement("span");
        span.className = "cc-device-telem-pill" + (p.cls ? " " + p.cls : "");
        span.textContent = p.text;
        entry.telemBar.appendChild(span);
      }
      entry.lastTelemSig = telemSig;
    }
  },

  _findPeerInSnapshot(nodeId) {
    const peers = (this._snapshot && this._snapshot.peers) || [];
    return peers.find(p => p.node_id === nodeId) || null;
  },

  _findPeerSvc(peer, modelId) {
    if (!peer) return null;
    const collapsed = this._collapsePeerServices(peer);
    return collapsed.find(s => s.model_id === modelId) || null;
  },

  _peerModelCards(peer) {
    const cards = (peer && peer.cards) || [];
    const mc = peer && peer.model_cards;
    if (!Array.isArray(mc)) return cards;
    const keep = new Set(mc);
    return cards.filter(c => keep.has(c.npu_index));
  },

  _peerModelSlots(peer, modelId) {
    const out = [];
    for (const s of (peer && peer.services) || []) {
      if (s.model_id !== modelId) continue;
      if (s.status !== "running" && s.status !== "loading") continue;
      if (Array.isArray(s.npu_indices) && s.npu_indices.length) {
        for (const n of s.npu_indices) {
          if (Number.isInteger(n) && n >= 0) out.push(this._slotKey(n, s.replica || 0));
        }
      } else if (Number.isInteger(s.npu_index) && s.npu_index >= 0) {
        out.push(this._slotKey(s.npu_index, s.replica || 0));
      } else if (s.npu_index === LOCAL_NPU_INDEX) {
        out.push(this._slotKey(LOCAL_NPU_INDEX, 0));
      }
    }
    return [...new Set(out)].sort();
  },

  _peerSelectedSlots(nodeId, modelId) {
    const raw = this._peerSelectedTarget[`${nodeId}::${modelId}`];
    if (!Array.isArray(raw)) return [];
    return raw.filter(k => typeof k === "string" && k.indexOf(":") >= 0);
  },

  _peerSelectedTargets(nodeId, modelId) {
    const cards = [];
    for (const key of this._peerSelectedSlots(nodeId, modelId)) {
      const [n] = this._parseSlot(key);
      if (n >= 0 && !cards.includes(n)) cards.push(n);
    }
    return cards;
  },

  _peerHasTargetPicked(peer, modelId, svc) {
    if (svc && svc.npu_index >= 0) return true;
    if (this._peerModelSlots(peer, modelId).length) return true;
    if (this._isLocalOnlyModel(null, svc)) return true;
    return this._peerSelectedTargets(peer.node_id, modelId).length > 0;
  },

  _makeRemoteModelCard(peer, modelId, meta, svc) {
    const nodeId = peer.node_id;
    const card = document.createElement("article");
    card.className = "cc-service-card cc-service-card-remote";
    card.dataset.nodeId = nodeId;
    card.dataset.model = modelId;

    const head = document.createElement("header");
    head.className = "cc-service-head";
    card.appendChild(head);

    const titleEl = document.createElement("h3");
    titleEl.className = "cc-service-title";
    head.appendChild(titleEl);

    const pidEl = document.createElement("span");
    pidEl.className = "cc-pid";
    pidEl.style.display = "none";
    head.appendChild(pidEl);

    const headActions = document.createElement("div");
    headActions.className = "cc-head-actions";
    head.appendChild(headActions);

    const clearErrBtn = document.createElement("button");
    clearErrBtn.type = "button";
    clearErrBtn.className = "cc-btn-clear-err";
    clearErrBtn.textContent = "清除错误";
    clearErrBtn.style.display = "none";
    clearErrBtn.addEventListener("click", () => this._clearPeerErrors(nodeId, modelId));
    headActions.appendChild(clearErrBtn);

    const restartBtn = document.createElement("button");
    restartBtn.type = "button";
    restartBtn.className = "cc-btn cc-btn-restart";
    restartBtn.textContent = "重启服务";
    restartBtn.addEventListener("click", () => {
      const curPeer = this._findPeerInSnapshot(nodeId) || peer;
      const pName = curPeer.device_name || curPeer.ip || nodeId;
      if (confirm(`确认重启远端设备 ${pName} 上的 ${meta.label}？`)) {
        this._restartPeerInstance(nodeId, modelId);
      }
    });
    headActions.appendChild(restartBtn);

    const toggle = document.createElement("label");
    toggle.className = "cc-toggle";
    const toggleInput = document.createElement("input");
    toggleInput.type = "checkbox";
    toggleInput.addEventListener("change", () => {
      if (toggleInput.disabled) return;
      const curPeer = this._findPeerInSnapshot(nodeId) || peer;
      const curSvc = this._findPeerSvc(curPeer, modelId) || svc;
      const curMeta = curSvc ? this._buildCardMeta(curSvc, curPeer) : meta;
      const curCards = (curPeer && curPeer.cards) || [];
      const pName = curPeer.device_name || curPeer.ip || nodeId;
      if (toggleInput.checked) {
        const targets = this._peerSelectedSlots(nodeId, modelId);
        const localOnly = this._isLocalOnlyModel(curMeta, curSvc);
        const finalTargets = (targets && targets.length)
          ? targets
          : (localOnly
              ? [this._slotKey(LOCAL_NPU_INDEX, 0)]
              : [this._slotKey(
                  (curSvc && curSvc.npu_index >= 0)
                    ? curSvc.npu_index
                    : this._defaultTargetNpu(this._peerModelCards(curPeer)),
                  (curSvc && curSvc.replica) || 0,
                )]);
        this._enablePeerInstance(nodeId, finalTargets, modelId);
      } else {
        if (confirm(`确认禁用远端设备 ${pName} 上的 ${curMeta.label}？将卸载模型并关闭远端 worker 进程。`)) {
          this._disablePeerInstance(nodeId, modelId);
        } else {
          toggleInput.checked = true;
        }
      }
    });
    const toggleTrack = document.createElement("span");
    toggleTrack.className = "cc-toggle-track";
    const toggleThumb = document.createElement("span");
    toggleThumb.className = "cc-toggle-thumb";
    toggleTrack.appendChild(toggleThumb);
    toggle.appendChild(toggleInput);
    toggle.appendChild(toggleTrack);
    headActions.appendChild(toggle);

    const body = document.createElement("div");
    body.className = "cc-service-body";
    card.appendChild(body);

    const capsEl = document.createElement("div");
    capsEl.className = "cc-service-caps";
    body.appendChild(capsEl);

    const missingDirEl = document.createElement("div");
    missingDirEl.className = "cc-missing-dir";
    missingDirEl.style.display = "none";
    body.appendChild(missingDirEl);

    const deviceReqEl = document.createElement("div");
    deviceReqEl.className = "cc-device-req";
    deviceReqEl.style.display = "none";
    body.appendChild(deviceReqEl);

    const radioFieldsetEl = document.createElement("fieldset");
    radioFieldsetEl.className = "cc-target-pick";
    body.appendChild(radioFieldsetEl);

    const usageEl = this._makeUsageBox();
    body.appendChild(usageEl);

    const countdownEl = document.createElement("div");
    countdownEl.className = "cc-load-countdown";
    countdownEl.style.display = "none";
    body.appendChild(countdownEl);

    const errorEl = document.createElement("pre");
    errorEl.className = "cc-service-error-pre";
    errorEl.style.display = "none";
    body.appendChild(errorEl);

    card._h = {
      titleEl, pidEl, clearErrBtn, restartBtn, toggle, toggleInput,
      body, capsEl, missingDirEl, deviceReqEl, radioFieldsetEl,
      usageEl, countdownEl, errorEl, lastRadioSig: null, lastUsageSig: "",
    };

    this._updateRemoteModelCardState(card, peer, svc, meta);
    return card;
  },

  _updateRemoteModelCardState(card, peer, svc, meta) {
    const h = card._h;
    if (!h) return;
    const nodeId = peer.node_id;
    const modelId = svc.model_id;
    const selKey = `${nodeId}::${modelId}`;
    const cards = this._peerModelCards(peer);
    const state = svc.status || "unavailable";
    const isOn = state === "running" || state === "loading";
    const isLoad = state === "loading";
    const isErr = state === "error";
    const isMissingDir = state === "missing_model_dir";
    const isUnavail = svc._source === "unavailable" || state === "unavailable";
    const localOnly = this._isLocalOnlyModel(meta, svc);
    const noCards = (!cards || cards.length === 0) && !localOnly;
    const trans = svc.transition || "";
    const isPendingAction = this._peerPendingActions.has(selKey);
    const isStartingAction = !!(this._peerStartingActions && this._peerStartingActions.has(selKey));
    const isLoading = isLoad || state === "queued" || trans === "loading" || isStartingAction;

    const requiresCards = Number(
      (meta && meta.requires_cards !== undefined && meta.requires_cards !== null)
        ? meta.requires_cards
        : (svc && svc.requires_cards !== undefined && svc.requires_cards !== null)
          ? svc.requires_cards : 1
    );
    const modelCardCount = cards.length;
    const insufficientCards = requiresCards > 1 && modelCardCount < requiresCards;
    const devReq = (svc && svc.card_requirements) || (meta && meta.card_requirements) || null;
    const deviceBlocked = !!(devReq && devReq.ok === false);
    const devTotal = Number((devReq && devReq.total_devices) || (meta && meta.requires_devices) || 1);

    // 当远端该模型的实际运行槽位发生变化时，同步勾选状态以反映最新现实；
    // 否则保留用户在前端的勾选操作。
    const runningSlots = this._peerModelSlots(peer, modelId);
    const runningSig = runningSlots.join(",");
    if (this._peerLastRunningSlots[selKey] !== runningSig) {
      this._peerLastRunningSlots[selKey] = runningSig;
      if (runningSlots.length) {
        this._peerSelectedTarget[selKey] = runningSlots.slice();
      }
    }

    card.dataset.source = svc._source || "unavailable";
    card.classList.toggle("is-running", state === "running");
    card.classList.toggle("is-loading", isLoading);
    card.classList.toggle("is-pending", isLoad || isPendingAction);
    card.classList.toggle("has-error", isErr);

    h.titleEl.textContent = meta.label;

    if (svc.pid && !isUnavail) {
      h.pidEl.textContent = `PID ${svc.pid}`;
      h.pidEl.title = `远端 worker PID ${svc.pid}`;
      h.pidEl.style.display = "";
    } else {
      h.pidEl.style.display = "none";
    }

    h.clearErrBtn.style.display = isErr ? "" : "none";
    h.clearErrBtn.disabled = isPendingAction;

    const consumers = Array.isArray(svc.consumers) ? svc.consumers : [];
    const occupiedRemote = isOn && consumers.length > 0;
    const isOff = state === "not_loaded" || state === "missing_model_dir" || isUnavail;
    h.restartBtn.style.display = isOff ? "none" : "";
    h.restartBtn.disabled = isLoad || isPendingAction || trans === "stopping" || occupiedRemote;
    h.restartBtn.title = occupiedRemote
      ? "该远端模型正被应用占用，不允许通过远端重启"
      : "重启远端模型 worker";

    // 先更新「运行在」复选框（首次渲染会初始化默认槽位），再计算 toggle 可用态，
    // 避免首帧 toggle 出现 1 秒的误禁用窗口。
    const radioSig = [
      cards.map(c => `${c.npu_index}:${c.device_id || ""}`).join(","),
      (meta.available_targets || []).join(","),
      meta.max_replicas_per_card || 1,
      runningSig,
      this._peerSelectedSlots(nodeId, modelId).join(","),
      ((meta.card_requirements && meta.card_requirements.selected) || {}).id || "",
    ].join("|");
    if (h.lastRadioSig !== radioSig) {
      const newFs = this._makeRemoteTargetFieldset(peer, modelId, meta, svc);
      h.radioFieldsetEl.replaceWith(newFs);
      h.radioFieldsetEl = newFs;
      h.lastRadioSig = radioSig;
    }

    h.toggle.classList.toggle("is-on", isOn);
    h.toggle.classList.toggle("is-load", isLoad);
    h.toggle.classList.toggle("is-err", isErr);
    h.toggle.classList.toggle("is-disabled", noCards || insufficientCards || deviceBlocked || occupiedRemote);
    h.toggle.classList.toggle("is-locked-inuse", occupiedRemote);

    const targetPicked = this._peerHasTargetPicked(peer, modelId, svc);
    const needsTarget = !isOn && !isErr && !isMissingDir && !localOnly;
    const toggleBlocked = noCards
      || insufficientCards
      || deviceBlocked
      || isLoad
      || isErr
      || isPendingAction
      || !!trans
      || occupiedRemote
      || (needsTarget && !targetPicked);

    h.toggleInput.checked = isOn;
    h.toggleInput.disabled = toggleBlocked;
    const pName = peer.device_name || peer.ip || nodeId;
    h.toggleInput.setAttribute("aria-label", `${pName} · ${meta.label}：${isOn ? "已启用" : "未启用"}，点击切换`);

    if (isPendingAction) {
      h.toggle.title = "请求执行中…";
    } else if (occupiedRemote) {
      const brief = consumers.map(c => `${c.device_name || c.peer_ip || c.node_id}·${c.app_title || c.app_id}`).join("、");
      h.toggle.title = `该远端模型正被使用（${brief}），不允许通过远端关闭`;
    } else if (trans === "stopping") {
      h.toggle.title = "远端正在关闭中，已锁定";
    } else if (deviceBlocked) {
      h.toggle.title = `远端硬件不满足设备要求（需要 ${devTotal} 个 NPU）：${(devReq && devReq.reason) || "缺设备"}`;
    } else if (insufficientCards) {
      h.toggle.title = `需要 ${requiresCards} 张算力卡（该设备只有 ${modelCardCount} 张）`;
    } else if (noCards) {
      h.toggle.title = "该远端设备无可用 NPU 卡";
    } else if (isLoad) {
      h.toggle.title = "远端加载中，已锁定";
    } else if (isErr) {
      h.toggle.title = "远端启动失败，请点「清除错误」后重试";
    } else if (needsTarget && !targetPicked) {
      h.toggle.title = "请先选择运行 NPU";
    } else {
      h.toggle.title = isOn
        ? `远端运行中，点击禁用 ${pName} 上的 ${meta.label}`
        : `点击在 ${pName} 上启用 ${meta.label}`;
    }

    h.capsEl.innerHTML = "";
    if (meta.capability_types && meta.capability_types.length) {
      h.capsEl.style.display = "";
      for (const cap of meta.capability_types) {
        const c = document.createElement("span");
        c.className = "cc-service-cap";
        c.textContent = cap;
        h.capsEl.appendChild(c);
      }
    } else {
      h.capsEl.style.display = "none";
    }

    if (isMissingDir) {
      h.missingDirEl.innerHTML = "";
      const l = document.createElement("span");
      l.className = "cc-missing-dir-label";
      l.textContent = "⚠ 远端模型目录不存在";
      h.missingDirEl.appendChild(l);
      const p = document.createElement("code");
      p.className = "cc-missing-dir-path";
      p.textContent = svc.model_dir || "(未知路径)";
      h.missingDirEl.appendChild(p);
      h.missingDirEl.style.display = "";
    } else {
      h.missingDirEl.style.display = "none";
    }

    h.deviceReqEl.innerHTML = "";
    const devShow = !!(devReq && devTotal > 1 && (!devReq.ok || devReq.unverified));
    if (devShow) {
      const headEl = document.createElement("span");
      headEl.className = "cc-device-req-label";
      headEl.textContent = `需要 ${devTotal} 个 NPU 设备`;
      h.deviceReqEl.appendChild(headEl);
      const noteEl = document.createElement("span");
      noteEl.className = devReq.unverified ? "cc-device-req-layout" : "cc-device-req-bad";
      noteEl.textContent = (devReq.unverified ? devReq.note : devReq.reason) || "远端硬件不满足";
      h.deviceReqEl.appendChild(noteEl);
      h.deviceReqEl.classList.toggle("is-blocked", !devReq.ok);
      h.deviceReqEl.style.display = "";
    } else {
      h.deviceReqEl.style.display = "none";
    }

    this._updateUsageBox(h, svc, state === "running", true);

    if (isLoad) {
      const est = meta.estimated_init_seconds || 30;
      const elapsed = svc.started_at ? Math.max(0, Date.now() / 1000 - svc.started_at) : 0;
      const rem = Math.max(0, Math.round(est - elapsed));
      h.countdownEl.textContent = `远端初始化中… 约 ${rem}s`;
      h.countdownEl.style.display = "";
    } else {
      h.countdownEl.style.display = "none";
    }

    if (isErr && svc.error) {
      h.errorEl.textContent = svc.error;
      h.errorEl.style.display = "";
    } else {
      h.errorEl.style.display = "none";
    }
  },

  _makeRemoteTargetFieldset(peer, modelId, meta, inst) {
    const nodeId = peer.node_id;
    const selKey = `${nodeId}::${modelId}`;
    const fs = document.createElement("fieldset");
    fs.className = "cc-target-pick";
    const legend = document.createElement("legend");
    legend.textContent = "运行在";
    fs.appendChild(legend);

    const opts = document.createElement("div");
    opts.className = "cc-target-options";

    const MAX_RK182X_OPTIONS = CC_MAX_RK182X_CARDS;
    const sorted = this._sortNpuCards(this._peerModelCards(peer));
    const sortedIndices = sorted.map(c => c.npu_index);
    const requiresCards = Number(
      (meta && meta.requires_cards !== undefined && meta.requires_cards !== null)
        ? meta.requires_cards
        : (inst && inst.requires_cards !== undefined && inst.requires_cards !== null)
          ? inst.requires_cards : 1
    );
    const localOnly = this._isLocalOnlyModel(meta, inst);
    const supported = new Set(
      (meta.available_targets && meta.available_targets.length)
        ? meta.available_targets
        : (inst && inst.available_targets && inst.available_targets.length)
          ? inst.available_targets : ["182x"]
    );

    if (requiresCards > 1 && sortedIndices.length < requiresCards) {
      this._peerSelectedTarget[selKey] = [];
      const ph = document.createElement("span");
      ph.className = "cc-mem-empty";
      ph.style.fontSize = "12px";
      ph.textContent = sortedIndices.length > 0
        ? `需要 ${requiresCards} 张算力卡（该设备 ${sortedIndices.length} 张），无法启用`
        : "该设备未检测到 NPU 卡";
      opts.appendChild(ph);
      fs.appendChild(opts);
      return fs;
    }

    let defaults;
    if (requiresCards > 1) {
      defaults = new Set(
        sortedIndices.slice(0, requiresCards).map(idx => this._slotKey(idx, 0))
      );
    } else if (localOnly) {
      defaults = new Set([this._slotKey(LOCAL_NPU_INDEX, 0)]);
    } else {
      const hasUserPick = Object.prototype.hasOwnProperty.call(
        this._peerSelectedTarget, selKey
      );
      defaults = new Set(this._peerSelectedSlots(nodeId, modelId));
      if (!hasUserPick && defaults.size === 0) {
        const running = this._peerModelSlots(peer, modelId);
        if (running.length) defaults = new Set(running);
      }
      if (!hasUserPick && defaults.size === 0 && inst && inst.npu_index >= 0) {
        defaults.add(this._slotKey(inst.npu_index, inst.replica || 0));
      }
      if (!hasUserPick && defaults.size === 0 && inst
          && Number.isInteger(inst._default_npu_index)
          && inst._default_npu_index >= 0) {
        defaults.add(this._slotKey(inst._default_npu_index, 0));
      }
      if (!hasUserPick && defaults.size === 0) {
        for (const idx of sortedIndices) {
          if (supported.has("182x")) {
            defaults.add(this._slotKey(idx, 0));
            break;
          }
        }
      }
    }
    for (const key of Array.from(defaults)) {
      const [n] = this._parseSlot(key);
      if (n === LOCAL_NPU_INDEX) continue;
      if (!sortedIndices.includes(n)) defaults.delete(key);
    }
    this._peerSelectedTarget[selKey] = Array.from(defaults);

    let rendered = 0;
    let drewAny = false;
    const maxReplicas = Math.max(1, Number(
      (meta && meta.max_replicas_per_card)
      || (inst && inst.max_replicas_per_card) || 1
    ));

    const renderOpt = (npuIndex, title, sub, supportedFlag, replica, locked) => {
      if (supportedFlag === false) return;
      const isLocked = locked === true;
      const slot = this._slotKey(npuIndex, replica);
      const label = document.createElement("label");
      label.className = "cc-target-opt";
      if (Number(replica || 0) > 0) label.classList.add("cc-target-opt-bracket");
      if (isLocked) label.classList.add("cc-target-opt-locked");
      label.title = sub || "";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = slot;
      input.className = "cc-target-radio";
      if (isLocked) {
        input.checked = true;
        input.disabled = true;
      } else {
        if (defaults.has(slot)) input.checked = true;
        if (requiresCards > 1) {
          input.disabled = true;
          label.classList.add("cc-target-opt-locked");
        }
      }
      if (!isLocked) {
        input.addEventListener("change", () => {
          if (requiresCards > 1) return;
          const cur = new Set(this._peerSelectedSlots(nodeId, modelId));
          if (input.checked) cur.add(slot); else cur.delete(slot);
          this._peerSelectedTarget[selKey] = Array.from(cur);
          // 立即刷新 toggle 启用态，不等下一次 1Hz tick
          const cardEntry = (this._renderedPeerCard || {})[selKey];
          const curPeer = this._findPeerInSnapshot(nodeId) || peer;
          const curSvc = this._findPeerSvc(curPeer, modelId) || inst;
          if (cardEntry && cardEntry.card && curSvc) {
            this._updateRemoteModelCardState(
              cardEntry.card, curPeer, curSvc, this._buildCardMeta(curSvc, curPeer)
            );
          }
        });
      }
      label.appendChild(input);
      const txt = document.createElement("span");
      txt.textContent = title;
      label.appendChild(txt);
      opts.appendChild(label);
      drewAny = true;
      if (!isLocked) rendered += 1;
    };

    const devReq = (meta && meta.card_requirements) || null;
    const sel = (devReq && devReq.selected) || null;
    const localNpu = localOnly ? 0 : Number((sel && sel.local_npu) || 0);
    if (localOnly || localNpu > 0) {
      renderOpt(
        LOCAL_NPU_INDEX,
        "RK3588",
        (sel && sel.local_label) || "远端板载 RK3588 内置 NPU",
        true, 0, true,
      );
    }

    for (const card of sorted) {
      if (rendered >= MAX_RK182X_OPTIONS * maxReplicas) break;
      if (requiresCards > 1 && rendered >= requiresCards) break;
      const idx = card.npu_index;
      for (let rep = 0; rep < maxReplicas; rep++) {
        if (requiresCards > 1 && rep > 0) break;
        const title = rep === 0
          ? `RK182x #${idx}-${rep + 1}`
          : `#${idx}-${rep + 1}`;
        renderOpt(idx, title, card.device_id || `npu #${idx}`, supported.has("182x"), rep, false);
      }
    }
    if (!drewAny) {
      const ph = document.createElement("span");
      ph.className = "cc-mem-empty";
      ph.style.fontSize = "12px";
      ph.textContent = "该设备未检测到 NPU 卡";
      opts.appendChild(ph);
    }
    fs.appendChild(opts);
    return fs;
  },

  async _peerComputeAction(nodeId, keySuffix, path, method, body, actionLabel) {
    const pKey = `${nodeId}::${keySuffix}`;
    if (this._peerPendingActions.has(pKey)) return;
    this._peerPendingActions.add(pKey);
    const isStartingAction = (path === "/instances" && method === "POST") || path === "/restart";
    if (isStartingAction) this._peerStartingActions.add(pKey);
    // 立即重绘一次让按钮/开关显示执行中状态
    if (this._snapshot) this.render();
    try {
      const r = await fetch(API_PREFIX + `/compute/peers/${encodeURIComponent(nodeId)}${path}`, {
        method,
        headers: {"Content-Type": "application/json"},
        body: body != null ? JSON.stringify(body) : undefined,
      });
      if (!r.ok) {
        const text = await r.text();
        alert(`远端${actionLabel}失败 (HTTP ${r.status}): ` + computeErrorDetail(r.status, text));
      } else {
        try {
          const data = await r.json();
          if (data && data.snapshot) {
            this._snapshot = data.snapshot;
          }
          if (data && data.remote && Array.isArray(data.remote.skipped) && data.remote.skipped.length) {
            const stoppedList = Array.isArray(data.remote.stopped) ? data.remote.stopped : [];
            const skippedMsgs = data.remote.skipped.map(s => s.reason || s.model_id);
            const parts = [];
            if (stoppedList.length) parts.push(`已关闭空闲模型：${stoppedList.join("、")}`);
            parts.push(`以下模型正被占用，已自动跳过：\n` + skippedMsgs.join("\n"));
            alert(parts.join("\n\n"));
          }
          if (data && data.ok === false && data.remote && Array.isArray(data.remote.errors) && data.remote.errors.length) {
            const msgs = data.remote.errors.map(e => (typeof e === "string" ? e : (e.detail || JSON.stringify(e))));
            alert(`远端${actionLabel}部分失败：\n` + msgs.join("\n"));
          }
        } catch (_e) {}
      }
    } catch (e) {
      alert(`远端${actionLabel}请求失败: ` + e.message);
    } finally {
      this._peerPendingActions.delete(pKey);
      if (isStartingAction) this._peerStartingActions.delete(pKey);
    }
    await this._reloadSnapshot();
  },

  _enablePeerInstance(nodeId, slots, model) {
    const list = (Array.isArray(slots) ? slots : [slots]).map((s) => {
      if (typeof s === "string") {
        const [n, r] = this._parseSlot(s);
        return {npu_index: n, replica: r};
      }
      return {npu_index: s.npu_index, replica: s.replica || 0};
    });
    const cards = [...new Set(list.map(s => s.npu_index))];
    return this._peerComputeAction(
      nodeId, model, "/instances", "POST",
      {npu_index: cards, slots: list, model}, "启用",
    );
  },

  _disablePeerInstance(nodeId, model, npu_index, replica) {
    const body = {model};
    if (Number.isInteger(npu_index) && npu_index >= 0) {
      body.npu_index = npu_index;
      if (Number.isInteger(replica) && replica > 0) body.replica = replica;
    }
    return this._peerComputeAction(nodeId, model, "/instances", "DELETE", body, "禁用");
  },

  _restartPeerInstance(nodeId, model) {
    return this._peerComputeAction(nodeId, model, "/restart", "POST", {model}, "重启");
  },

  _stopAllPeer(nodeId) {
    const peer = this._findPeerInSnapshot(nodeId);
    const label = peer ? `${peer.device_name}@${peer.ip}` : nodeId;
    if (!confirm(`确定要关闭远端设备 ${label} 上的全部模型吗？\n将卸载所有运行中的模型并关闭远端 worker 进程以释放 NPU 显存。`)) {
      return;
    }
    return this._peerComputeAction(nodeId, "__stop_all__", "/stop-all", "POST", {}, "全部关闭");
  },

  _refreshPeerModels(nodeId) {
    return this._peerComputeAction(nodeId, "__refresh__", "/refresh-models", "POST", {}, "刷新模型");
  },

  _clearPeerErrors(nodeId, modelId) {
    return this._peerComputeAction(
      nodeId, modelId || "__clear_err__", "/clear-errors", "POST",
      {model_id: modelId || null}, "清除错误",
    );
  },

  _makeUsageBox() {
    const box = document.createElement("div");
    box.className = "cc-usage-box";
    box.style.display = "none";

    const busyHead = document.createElement("div");
    busyHead.className = "cc-usage-busy-head";
    const busyLabel = document.createElement("span");
    busyLabel.className = "cc-usage-label";
    busyLabel.textContent = "繁忙度";
    const busyVal = document.createElement("span");
    busyVal.className = "cc-usage-busy-val";
    busyHead.appendChild(busyLabel);
    busyHead.appendChild(busyVal);
    box.appendChild(busyHead);

    const barWrap = document.createElement("div");
    barWrap.className = "cc-usage-bar";
    const barFill = document.createElement("div");
    barFill.className = "cc-usage-bar-fill";
    barWrap.appendChild(barFill);
    box.appendChild(barWrap);

    const usersHead = document.createElement("div");
    usersHead.className = "cc-usage-users-head";
    const usersLabel = document.createElement("span");
    usersLabel.className = "cc-usage-label";
    usersLabel.textContent = "正在使用";
    const usersBadge = document.createElement("span");
    usersBadge.className = "cc-usage-lock-note";
    usersBadge.style.display = "none";
    usersHead.appendChild(usersLabel);
    usersHead.appendChild(usersBadge);
    box.appendChild(usersHead);

    const listEl = document.createElement("ul");
    listEl.className = "cc-usage-list";
    box.appendChild(listEl);

    box._u = { busyVal, barFill, usersBadge, listEl };
    return box;
  },

  _updateUsageBox(h, svc, isRunning, isRemoteCard) {
    const box = h && h.usageEl;
    if (!box || !box._u) return;
    if (!isRunning) {
      box.style.display = "none";
      h.lastUsageSig = "";
      return;
    }
    box.style.display = "";
    const busyPct = Math.max(0, Math.min(100, Number(svc && svc.busy_pct) || 0));
    const inFlight = Number(svc && svc.in_flight) || 0;
    const queueDepth = Number(svc && svc.queue_depth) || 0;
    const consumers = Array.isArray(svc && svc.consumers) ? svc.consumers : [];

    const sig = [
      busyPct, inFlight, queueDepth, isRemoteCard ? 1 : 0,
      consumers.map(c =>
        `${c.node_id}|${c.device_name}|${c.peer_ip}|${c.app_id}|${c.app_title}|${c.inferring ? 1 : 0}|${c.selected ? 1 : 0}|${c.queue_count || 0}`
      ).join(";"),
    ].join("#");
    if (h.lastUsageSig === sig) return;
    h.lastUsageSig = sig;

    const u = box._u;
    const level = busyPct >= 75 ? "is-high" : (busyPct >= 35 ? "is-mid" : "is-low");
    const statusBits = [`${busyPct}%`];
    if (inFlight > 0) statusBits.push("推理中");
    else if (busyPct === 0) statusBits.push("空闲");
    if (queueDepth > 0) statusBits.push(`排队 ${queueDepth}`);
    u.busyVal.textContent = statusBits.join(" · ");
    u.busyVal.className = `cc-usage-busy-val ${level}`;

    u.barFill.style.width = `${busyPct}%`;
    u.barFill.className = `cc-usage-bar-fill ${level}`;

    if (isRemoteCard && consumers.length > 0) {
      u.usersBadge.textContent = "🔒 正被占用 · 远端不可关闭";
      u.usersBadge.style.display = "";
    } else if (consumers.length > 0) {
      u.usersBadge.textContent = `${consumers.length} 项占用`;
      u.usersBadge.style.display = "";
    } else {
      u.usersBadge.style.display = "none";
    }

    u.listEl.innerHTML = "";
    if (!consumers.length) {
      const li = document.createElement("li");
      li.className = "cc-usage-empty";
      li.textContent = "暂无应用占用（空闲）";
      u.listEl.appendChild(li);
      return;
    }
    for (const c of consumers) {
      const li = document.createElement("li");
      li.className = "cc-usage-item";

      const who = document.createElement("span");
      who.className = "cc-usage-who";
      const devLabel = c.peer_ip
        ? `${c.device_name || c.node_id}@${c.peer_ip}`
        : (c.device_name || c.node_id || "本机");
      const appLabel = c.app_title || c.app_id || "系统推理";
      who.textContent = `${devLabel} · ${appLabel}`;
      who.title = `${devLabel} — ${appLabel}`;
      li.appendChild(who);

      const tag = document.createElement("span");
      if (c.inferring) {
        tag.className = "cc-usage-tag is-inferring";
        tag.textContent = (c.queue_count || 0) > 0 ? `推理中 +排队${c.queue_count}` : "推理中";
      } else if ((c.queue_count || 0) > 0) {
        tag.className = "cc-usage-tag is-queued";
        tag.textContent = `排队 ${c.queue_count}`;
      } else {
        tag.className = "cc-usage-tag is-selected";
        tag.textContent = "已选定";
      }
      li.appendChild(tag);
      u.listEl.appendChild(li);
    }
  },

  // ---------- 「模型下载」卡片 --------------------------------------------
  //
  // 需求：本地算力栏的最后一张模型卡片**后面**多一张下载卡片；点它弹出
  // 模型下载框；有下载任务时卡片上显示进度。
  //
  // 节点只创建一次并复用（1Hz tick 不重建它）—— 否则进度条每 tick 重建，
  // 动画/滚动位置全丢。
  _appendDownloadCard(container, newOrder) {
    if (!this._downloadCard) this._downloadCard = this._makeDownloadCard();
    const card = this._downloadCard;
    if (newOrder) {
      // 作为本地栏的**最后一项**参与排序
      newOrder.push({ model_id: "__model_download__", container, card });
    } else if (card.parentNode !== container) {
      container.appendChild(card);
    }
    this._updateDownloadCard();
    return card;
  },

  _makeDownloadCard() {
    const card = document.createElement("article");
    card.className = "cc-service-card cc-download-card";
    card.id = "cc-download-card";
    card.innerHTML = `
      <header class="cc-service-head">
        <h3 class="cc-service-title">模型下载</h3>
        <span class="cc-download-badge" id="cc-dl-badge"></span>
      </header>
      <div class="cc-service-body">
        <div class="cc-download-idle" id="cc-dl-idle">
          <div class="cc-download-desc">从 HuggingFace 把 wardner 的模型仓库拉到本板</div>
          <div class="cc-download-line cc-dl-muted hidden" id="cc-dl-last"></div>
          <button class="vd-btn vd-btn-primary" id="cc-dl-open" type="button">打开模型下载</button>
        </div>
        <div class="cc-download-busy hidden" id="cc-dl-busy">
          <div class="cc-download-line" id="cc-dl-line1"></div>
          <div class="cc-dl-bar"><div class="cc-dl-bar-fill" id="cc-dl-fill"></div></div>
          <div class="cc-download-line cc-dl-muted" id="cc-dl-line2"></div>
          <div class="cc-download-actions">
            <button class="vd-btn" id="cc-dl-cancel" type="button">取消下载</button>
          </div>
        </div>
      </div>`;
    const openBtn = card.querySelector("#cc-dl-open");
    if (openBtn) {
      openBtn.addEventListener("click", () => {
        if (window.ModelDownloadModal) window.ModelDownloadModal.open();
      });
    }
    const cancelBtn = card.querySelector("#cc-dl-cancel");
    if (cancelBtn) {
      cancelBtn.addEventListener("click", () => this._cancelDownload());
    }
    return card;
  },

  _updateDownloadCard() {
    const card = this._downloadCard;
    if (!card) return;
    const st = this._downloadStatus || {};
    const active = st.active || null;
    const idle = card.querySelector("#cc-dl-idle");
    const busy = card.querySelector("#cc-dl-busy");
    const badge = card.querySelector("#cc-dl-badge");
    const line1 = card.querySelector("#cc-dl-line1");
    const line2 = card.querySelector("#cc-dl-line2");
    const lastLine = card.querySelector("#cc-dl-last");
    const fill = card.querySelector("#cc-dl-fill");
    const cancelBtn = card.querySelector("#cc-dl-cancel");

    // ---- 库存：已装 N/M ----
    // 角标报的是**真实库存**，不是「上一次下载任务的结果」—— 后者会撒谎：
    // 任务流水在服务进程内存里，用户把模型目录删了，流水照样留着
    // state=done，角标就永远绿着「已安装」，而板上那个模型早没了。
    // N/M 用 /api/compute/model-repos（和下载弹框同一个口径）：
    // 分子 = 远端清单里且本板已装的个数，分母 = 远端仓库总数。
    // 本地自有模型（local_only）不计入 —— 它不在远端清单里。
    const inv = this._repoInv;
    const models = (inv && inv.models) || [];
    const remote = models.filter((m) => m.repo_id);
    const installedCount = remote.filter((m) => m.installed).length;
    const remoteTotal = remote.length;
    const invKnown = remoteTotal > 0;
    const invTitle = invKnown
      ? `本板已安装 ${installedCount} 个 / 远端共 ${remoteTotal} 个 wardner 仓库`
      : "";

    // 最近一次**终态**任务。history 按 finished_at 倒序 → [0] 就是最近那次。
    // ⚠️ 不要用 `history.find(h => h.state === "done")` —— 只要历史里
    // 有一条 done，绿色分支就短路，红色「失败」永远轮不到（死代码）。
    const history = st.history || [];
    const lastJob = history[0] || null;

    // 下载刚结束 → 强制刷一次库存计数（否则要等 30s 才更新）
    const hadActive = !!this._dlHadActive;
    this._dlHadActive = !!active;
    if (hadActive && !active) {
      this._maybeFetchRepoInv(true).then((j) => {
        if (j) this._updateDownloadCard();
      });
    }

    if (active) {
      if (idle) idle.classList.add("hidden");
      if (busy) busy.classList.remove("hidden");
      if (badge) {
        badge.textContent = active.name || active.repo || "";
        badge.title = active.repo || "";
        badge.className = "cc-download-badge cc-download-badge-active";
      }
      const done = active.bytes_done || 0;
      const total = active.bytes_total || 0;
      const pct = total > 0 ? Math.min(100, (done / total) * 100) : 0;
      if (fill) fill.style.width = pct.toFixed(1) + "%";
      if (line1) {
        line1.textContent = `${active.name || active.repo} · `
          + `${fmtSizeBytes(done)} / ${fmtSizeBytes(total)}`;
      }
      const speed = active.speed_bps || 0;
      const eta = active.eta_seconds;
      const parts = [];
      if (speed > 1024) parts.push(`${fmtSizeBytes(speed)}/s`);
      if (eta != null) parts.push(`剩余约 ${fmtDuration(eta)}`);
      if (active.current_file) parts.push(active.current_file);
      if (active.notice) parts.push(active.notice);
      if (line2) {
        line2.textContent = parts.join(" · ");
        line2.title = parts.join(" · ");
      }
      if (cancelBtn) cancelBtn.disabled = false;
      return;
    }

    // 空闲态
    if (idle) idle.classList.remove("hidden");
    if (busy) busy.classList.add("hidden");
    if (badge) {
      if (lastJob && lastJob.state === "failed") {
        // 最近一次下载失败了 —— 这是**任务**事实，不是库存事实，
        // 所以不覆盖库存计数之外的任何信息（标题里仍然带上库存）。
        badge.textContent = "✗ 下载失败";
        badge.title = (lastJob.error || "下载失败")
          + (invTitle ? "\n" + invTitle : "");
        badge.className = "cc-download-badge cc-download-badge-err";
      } else if (invKnown) {
        badge.textContent = `已装 ${installedCount}/${remoteTotal}`;
        badge.title = invTitle;
        // 全装齐了才是绿的；没齐保持中性，不给「差一点」的误导性绿灯
        badge.className = "cc-download-badge"
          + (installedCount === remoteTotal ? " cc-download-badge-ok" : "");
      } else {
        badge.textContent = "";
        badge.title = "";
        badge.className = "cc-download-badge";
      }
    }

    // 卡片正文：**只保留异常信息**。
    // 成功的下载流水（"上次：X 下载完成 · <path>"）是**操作流水**不是
    // **当前状态** —— 模型目录被用户删了它也照样留着，对用户没有价值；
    // 库存已由角标「已装 N/M」表达，正文再写一遍「本板已装 8/8」纯属重复。
    // 所以这里只在**失败 / 取消**时给一行，正常态整行隐藏。
    if (lastLine) {
      let txt = "";
      let tip = "";
      if (lastJob) {
        if (lastJob.state === "failed") {
          txt = `上次：${lastJob.name} 下载失败`
            + (lastJob.error ? ` · ${lastJob.error}` : "");
          tip = txt;
        } else if (lastJob.state === "cancelled") {
          txt = `上次：${lastJob.name} 已取消`;
          tip = txt;
        }
      }
      lastLine.textContent = txt;
      lastLine.title = tip;
      lastLine.classList.toggle("hidden", !txt);
    }
    if (fill) fill.style.width = "0%";
  },

  // 拉远端仓库清单（算「已装 N/M」用）。30s 节流；force=true 时立刻拉。
  // 不 await 它 —— 首次调用可能要几秒（镜像 tree API 慢），不能拖慢 1Hz tick。
  _maybeFetchRepoInv(force) {
    const now = Date.now();
    if (!force && now - (this._repoInvAt || 0) < 30000) {
      return Promise.resolve(this._repoInv);
    }
    if (this._repoInvFetching) return Promise.resolve(this._repoInv);
    this._repoInvFetching = true;
    return fetch(API_PREFIX + "/compute/model-repos", { cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then((j) => {
        if (j) this._repoInv = j;
        return j;
      })
      .catch(() => null)
      .finally(() => {
        // 成功失败都记时间 —— 端点挂了就别 1Hz  hammer 它
        this._repoInvAt = Date.now();
        this._repoInvFetching = false;
      });
  },

  // 下载弹框推清单过来 —— 弹框一打开，卡片上的计数立刻同步，
  // 不用等下一次 30s 轮询。
  setRepoInventory(inv) {
    if (!inv) return;
    this._repoInv = inv;
    this._repoInvAt = Date.now();
    this._updateDownloadCard();
  },

  async _cancelDownload() {
    const st = this._downloadStatus || {};
    const active = st.active;
    if (!active || !active.id) return;
    try {
      const r = await fetch(API_PREFIX + "/compute/model-download/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ job_id: active.id }),
      });
      if (!r.ok) {
        const detail = await r.text().catch(() => "");
        console.warn("取消下载失败:", detail || r.status);
      }
    } catch (e) {
      console.warn("取消下载失败:", e.message);
    }
    await this.load();
  },

  // 弹框提交完下载请求后回调：立刻拉一次快照，卡片马上进入进度态。
  onDownloadStarted() {
    this.load();
  },

  // 本机 worker —— spawned（本次启动由 Popen 起的）或 adopted_local
  // （uvicorn reload 留下的 worker）。adopted_local 可用 toggle 启用 /
  // bind，但 重启 按钮灰掉（worker 不在我们 Popen 控制内）。
  //
  // v0.10: 整个 card 结构（head/body 内部全部元素）一次性创建，元素
  // 全部挂到 ``card._h`` 钩子上；状态相关的内容统一交给
  // ``_updateLocalCardState`` 写入。这样 ``_renderServices`` 在 sig
  // 变化时只调 update 就能原地刷新卡片，**不会 removeChild / createElement
  // 整张卡** —— 彻底消除"点启动后卡片消失了一下"的视觉抖动。
  // radio fieldset 是唯一会结构变化的部分（cards 列表变 / available_targets
  // 变），通过 ``_h.lastRadioSig`` 检测后用 ``replaceWith`` 原地换掉，
  // 保留 body / head 不动。
  _makeLocalCard(modelId, meta, svc, cards) {
    const card = document.createElement("article");
    card.className = "cc-service-card";
    card.dataset.model = modelId;

    // ---- head: title + (optional) pid + headActions(restart / toggle)
    const head = document.createElement("header");
    head.className = "cc-service-head";
    card.appendChild(head);

    const titleEl = document.createElement("h3");
    titleEl.className = "cc-service-title";
    head.appendChild(titleEl);

    // 策略徽章：autostart=enabled 时显示"开机自启"提示用户这个实例
    // 是 boot 阶段就 spawn+bind 的，关掉只是 unload（worker 还在）；
    // 重启 / 进程退出后下次 boot 还会自动拉起。
    const autostartBadge = document.createElement("span");
    autostartBadge.className = "cc-autostart-badge";
    autostartBadge.style.display = "none";
    head.appendChild(autostartBadge);

    const pidEl = document.createElement("span");
    pidEl.className = "cc-pid";
    pidEl.style.display = "none";
    head.appendChild(pidEl);

    const headActions = document.createElement("div");
    headActions.className = "cc-head-actions";
    head.appendChild(headActions);

    // 重启按钮：永远挂 DOM 上，hidden via display:none（adopted_local /
    // unavailable 不显示）；click handler 永远绑定（display:none 期间不会
    // 被触发，避免 update 时还得重绑 listener）。
    const restartBtn = document.createElement("button");
    restartBtn.className = "cc-btn cc-btn-restart";
    restartBtn.textContent = "重启服务";
    restartBtn.title = "Q3 4 步：unload → shutdown → wait/kill → 走 boot 流程（不自动 bind）";
    restartBtn.addEventListener("click", () => {
      if (confirm(`确认重启 ${meta.label}？重启后需重新选择 NPU 才能 inference。`)) {
        this._restartInstance(modelId);
      }
    });
    headActions.appendChild(restartBtn);

    // toggle：label + hidden input + track + thumb。所有 listener / 属性
    // 一开始就绑好，后续只更新属性 & class（不重建节点）。
    const toggle = document.createElement("label");
    toggle.className = "cc-toggle";
    const toggleInput = document.createElement("input");
    toggleInput.type = "checkbox";
    toggleInput.setAttribute("aria-label", `${meta.label}：未启用，点击切换`);
    toggleInput.addEventListener("change", () => {
      if (toggleInput.disabled) return;
      // 用当前 snapshot 里的 svc，避免 update 后闭包 svc 过时。
      const curSvc = this._findSvcInSnapshot(modelId);
      const curCards = (this._snapshot && this._snapshot.cards) || [];
      // 「运行在」是多选：用户可能勾了多张卡 / 同一张卡的多个副本，
      // 启用时**每个槽位各起一个 worker**。
      const targets = this._selectedSlots(modelId);
      // ⚠️ 「本机 NPU only」的模型（数字人 LiteAvatar，requires_cards=0）
      // **没有 EP 协卡可选** —— 兜底不能落到 `_defaultTargetNpu()`（那是
      // 一张协卡的卡号）。它唯一的设备是板载 RK3588（卡号哨兵 -1）。
      const localOnly = this._isLocalOnlyModel(meta, curSvc);
      const finalTargets = (targets && targets.length)
        ? targets
        : (localOnly
            ? [this._slotKey(LOCAL_NPU_INDEX, 0)]
            : [ this._slotKey((curSvc && curSvc.npu_index >= 0)
                                ? curSvc.npu_index
                                : this._defaultTargetNpu(curCards),
                              (curSvc && curSvc.replica) || 0) ]);
      if (toggleInput.checked) {
        // 「运行在」里勾了什么就发什么（**已经没有「自动」这个选项了**）。
        //
        // ⚠️ 「本机 NPU only」的模型（数字人 LiteAvatar，requires_cards=0）
        // **没有 EP 协卡可挑** —— 别把兜底的 ``finalTargets``（一张协卡号）
        // 发出去：后端会按 local-only 分支忽略卡号、用 -1 哨兵起实例，
        // 于是「界面显示跑在协卡 #0、实际跑在板载 NPU」对不上。
        this._enableInstance(finalTargets, modelId);
      } else {
        // 只停**这张卡上这一份** —— 同一模型还跑在别的卡 / 别的副本上时，
        // 不该被一起停掉。
        const ownNpu = (svc && svc.npu_index >= 0) ? svc.npu_index : null;
        const ownRep = (svc && svc.replica) || 0;
        const onlyOne = this._modelSlots(modelId).length <= 1;
        if (confirm(`确认禁用 ${meta.label}`
                    + (ownNpu != null && !onlyOne
                       ? `（卡 #${ownNpu} 的第 ${ownRep + 1} 份）` : "")
                    + `？将卸载模型并关闭 worker 进程。`)) {
          this._disableInstance(modelId, ownNpu, ownRep);
        } else {
          // 用户取消：回滚 toggle 视觉（后端 API 调用还没真正发起）
          toggleInput.checked = true;
        }
      }
    });
    const toggleTrack = document.createElement("span");
    toggleTrack.className = "cc-toggle-track";
    const toggleThumb = document.createElement("span");
    toggleThumb.className = "cc-toggle-thumb";
    toggleTrack.appendChild(toggleThumb);
    toggle.appendChild(toggleInput);
    toggle.appendChild(toggleTrack);
    headActions.appendChild(toggle);

    // ---- body: caps + missing-dir-hint + radio + countdown + error-pre
    const body = document.createElement("div");
    body.className = "cc-service-body";
    card.appendChild(body);

    // SW capability chips（swcap_vision_chat / swcap_text_to_speech / …）
    const capsEl = document.createElement("div");
    capsEl.className = "cc-service-caps";
    body.appendChild(capsEl);

    // missing-dir 提示块：永远占位，hidden via display:none
    const missingDirEl = document.createElement("div");
    missingDirEl.className = "cc-missing-dir";
    missingDirEl.style.display = "none";
    body.appendChild(missingDirEl);

    // 设备拓扑要求块（EP 协卡 + 本机 NPU）：永远占位，hidden via display:none
    const deviceReqEl = document.createElement("div");
    deviceReqEl.className = "cc-device-req";
    deviceReqEl.style.display = "none";
    body.appendChild(deviceReqEl);

    // radio fieldset 占位（_updateLocalCardState 第一次调用会替换成真 fieldset）
    const radioFieldsetEl = document.createElement("fieldset");
    radioFieldsetEl.className = "cc-target-pick";
    body.appendChild(radioFieldsetEl);

    const usageEl = this._makeUsageBox();
    body.appendChild(usageEl);

    // 加载倒计时：永远占位
    const countdownEl = document.createElement("div");
    countdownEl.className = "cc-load-countdown";
    countdownEl.style.display = "none";
    body.appendChild(countdownEl);

    // error pre：永远占位（state==="error" 时显示 svc.error）
    const errorEl = document.createElement("pre");
    errorEl.className = "cc-service-error-pre";
    errorEl.style.display = "none";
    body.appendChild(errorEl);

    card._h = {
      titleEl, autostartBadge, pidEl, restartBtn, toggle, toggleInput,
      body, capsEl, missingDirEl, deviceReqEl, radioFieldsetEl,
      usageEl, countdownEl, errorEl,
      // radioSig：上一次 _makeTargetFieldset 的输入签名；
      // 变化时 replaceWith 替换 fieldset，未变则完全不动 —— 保证用户
      // 已选 radio / focus 不会丢。
      lastRadioSig: null,
      lastUsageSig: "",
    };

    // 一次性写入初始状态（state class / text / toggle / countdown …）。
    this._updateLocalCardState(card, svc, meta, cards);

    return card;
  },

  // 原地刷新 local card 的所有状态相关字段。调用时机：
  //   - 首次创建 _makeLocalCard 时
  //   - _renderServices 命中 sig 变化 / container 切换时
  // 不创建/销毁任何节点（除 radio fieldset 在 sig 变化时 replaceWith 替换）。
  _updateLocalCardState(card, svc, meta, cards) {
    const h = card._h;
    if (!h) return;
    const state = svc.status || "not_loaded";
    const isOn     = state === "running" || state === "loading";
    const isLoad   = state === "loading";
    const isErr    = state === "error";
    const isMissingDir = state === "missing_model_dir";
    // ⚠️ 「不占 EP 协卡」的模型（数字人 LiteAvatar）：``requires_cards = 0``
    // 是**合法声明**，不能被 `|| 1` 吞成 1（那会让它看起来像要占一张协卡）。
    const localOnly = this._isLocalOnlyModel(meta, svc);
    // 「本机 NPU only」的模型跑在板载 RK3588 上 ⇒ **有没有 EP 协卡跟它
    // 无关** ⇒ 不能因为本机没枚举到协卡就把开关锁掉。
    const noCards  = (!cards || cards.length === 0) && !localOnly;
    const isOrphan = svc._source === "adopted_local";
    const isUnavail = svc._source === "unavailable";
    // 远端 peer（其他板子的 worker）：本机无权启停，toggle 直接禁用，
    // 用户不必点得到、也不会再撞弹窗。
    const isPeer   = svc._source === "adopted";
    // 后端过渡态:"" | "loading" | "stopping" —— 启停操作进行中。
    const trans    = svc.transition || "";
    const requiresCards = Number(
      (meta && meta.requires_cards !== undefined && meta.requires_cards !== null)
        ? meta.requires_cards
        : (svc && svc.requires_cards !== undefined && svc.requires_cards !== null)
          ? svc.requires_cards : 1
    );
    const modelCardCount = this._modelCards(cards || []).length;
    const insufficientCards = requiresCards > 1
      && modelCardCount < requiresCards;
    // ⭐ 设备拓扑闸门：后端已按 manifest 的 card_requirements 评估过
    //    「EP 协卡 + 本机 NPU」是否凑得齐。不满足 ⇒ 不允许运行这个
    //    模型（后端 ensure_worker_for_model 也会抛 400，这里只是提前
    //    把开关锁掉 + 说清缺什么）。
    const devReq = (svc && svc.card_requirements)
                || (meta && meta.card_requirements) || null;
    const deviceBlocked = !!(devReq && devReq.ok === false);
    const devTotal = Number(
      (devReq && devReq.total_devices) || (meta && meta.requires_devices) || 1
    );

    // ---- card 整体 class
    card.dataset.source = svc._source || "spawned";
    card.classList.toggle("is-orphan", isOrphan);
    card.classList.toggle("is-running", state === "running");
    card.classList.toggle("is-pending", isLoad);
    card.classList.toggle("has-error", isErr);

    // ---- title
    h.titleEl.textContent = meta.label;

    // ---- autostart 徽章：在 compute.autostart[] 里声明 → 显示"开机自启"
    if (svc._autostart === "enabled") {
      h.autostartBadge.textContent = "开机自启";
      h.autostartBadge.title = "已列入 config.jsonc 的 compute.autostart —— boot 时自动 spawn worker 并绑定 NPU 卡；reload / 重启后会自动恢复";
      h.autostartBadge.style.display = "";
    } else {
      h.autostartBadge.style.display = "none";
      h.autostartBadge.textContent = "";
      h.autostartBadge.title = "";
    }

    // ---- PID
    if (svc.pid && svc._source !== "adopted" && svc._source !== "unavailable") {
      h.pidEl.textContent = `PID ${svc.pid}`;
      h.pidEl.title = isOrphan
        ? "uvicorn reload 留下的 worker，registry 没持有 Popen 句柄；要清理请 `kill " + svc.pid + "`"
        : "本机 spawn 的 worker，registry 持有 Popen 句柄；要清理优先用 UI 重启按钮";
      h.pidEl.style.display = "";
    } else {
      h.pidEl.style.display = "none";
    }

    // ---- 重启按钮：仅 spawned 且模型已加载（running / loading / error）
    // 时显示；loading 时禁用；卸载后（not_loaded / missing_model_dir）
    // 必须隐藏 —— 否则用户在禁用态残留看到按钮是 UX bug。adopted_local
    // / unavailable 本就无 Popen 句柄，always 隐藏。
    const isOff = state === "not_loaded" || state === "missing_model_dir";
    h.restartBtn.style.display = (isOrphan || isUnavail || isOff) ? "none" : "";
    // 关闭中也不能重启(restart = unload + spawn,必撞正在进行的关闭)
    h.restartBtn.disabled = isLoad || trans === "stopping";

    // ---- toggle 状态
    h.toggle.classList.toggle("is-on", isOn);
    h.toggle.classList.toggle("is-load", isLoad);
    h.toggle.classList.toggle("is-err", isErr);
    h.toggle.classList.toggle(
      "is-disabled", noCards || isPeer || insufficientCards || deviceBlocked);

    const targetPicked = this._hasTargetPicked(card.dataset.model, svc);
    const needsTarget = !isOn && !isErr && !isMissingDir
                     && !isPeer && !isUnavail;
    // 过渡态("loading"/"stopping")也锁住 toggle —— 后端会排队或 409,
    // 前端先锁掉能少一轮无谓请求。
    const toggleBlocked = noCards
                       || insufficientCards
                       || deviceBlocked
                       || isLoad
                       || isErr
                       || isPeer
                       || !!trans
                       || (needsTarget && !targetPicked);
    h.toggleInput.checked = isOn;
    h.toggleInput.disabled = toggleBlocked;
    if (isPeer) {
        const peerLabel = svc._peer_name || "其他板子";
        h.toggleInput.setAttribute("aria-label",
          `${meta.label}：由远端 ${peerLabel} 提供，本机无权启停`);
    } else if (deviceBlocked) {
        h.toggleInput.setAttribute("aria-label",
          `${meta.label}：需要 ${devTotal} 个 NPU 设备，本机硬件不满足`);
    } else if (insufficientCards) {
      h.toggleInput.setAttribute("aria-label",
        `${meta.label}：需要 ${requiresCards} 张算力卡，本机只有 ${modelCardCount} 张`);
    } else {
      h.toggleInput.setAttribute("aria-label",
        `${meta.label}：${isOn ? "已启用" : "未启用"}，点击切换`);
    }

    if (trans === "stopping") {
      h.toggle.title = "正在关闭中，已锁定";
    } else if (deviceBlocked) {
      h.toggle.title =
        `本机硬件不满足该模型的设备要求（需要 ${devTotal} 个 NPU 设备）：`
        + ((devReq && devReq.reason) || "缺设备");
    } else if (insufficientCards) {
      h.toggle.title =
        `需要 ${requiresCards} 张算力卡（本机只有 ${modelCardCount} 张），无法启用`;
    } else if (noCards) {
      h.toggle.title = "无可用 NPU 卡";
    } else if (isLoad) {
      h.toggle.title = "加载中，已锁定";
    } else if (isMissingDir) {
      h.toggle.title = svc.model_dir
        ? `模型目录 ${svc.model_dir} 不存在；点 toggle 重试 load`
        : `模型目录不存在；点 toggle 重试 load`;
    } else if (isErr) {
      if (svc._source === "adopted_local") {
        h.toggle.title = svc.pid
          ? `本机孤儿 worker 异常 (PID ${svc.pid})；点 toggle 重发 RPC load，若仍失败请 kill ${svc.pid} 重启`
          : `本机孤儿 worker 异常；点 toggle 重发 RPC load`;
      } else {
        h.toggle.title = "启动失败，点击重试";
      }
    } else if (needsTarget && !targetPicked) {
      h.toggle.title = "请先选择运行 NPU";
    } else {
      h.toggle.title = isOn
        ? `运行中，点击禁用 ${meta.label}`
        : `点击启用 ${meta.label}`;
    }

    // ---- caps（SW capability chips）：内容可能变（少见），每次重渲染
    h.capsEl.innerHTML = "";
    if (meta.capability_types && meta.capability_types.length) {
      h.capsEl.style.display = "";
      for (const cap of meta.capability_types) {
        const c = document.createElement("span");
        c.className = "cc-service-cap";
        c.textContent = cap;
        h.capsEl.appendChild(c);
      }
    } else {
      h.capsEl.style.display = "none";
    }

    // ---- missing-dir 提示（state==="missing_model_dir" 时显示）
    if (isMissingDir) {
      h.missingDirEl.innerHTML = "";
      const label = document.createElement("span");
      label.className = "cc-missing-dir-label";
      label.textContent = "⚠ 模型目录不存在";
      h.missingDirEl.appendChild(label);
      const path = document.createElement("code");
      path.className = "cc-missing-dir-path";
      path.textContent = svc.model_dir || "(未知路径)";
      h.missingDirEl.appendChild(path);
      const note = document.createElement("span");
      note.className = "cc-missing-dir-note";
      note.textContent = "补齐目录后点 toggle 重试 load，无需重启 worker";
      h.missingDirEl.appendChild(note);
      h.missingDirEl.style.display = "";
    } else {
      h.missingDirEl.style.display = "none";
    }

    // ---- 设备拓扑要求：**只在硬件不满足（或没法确认）时显示**。
    //     满足时那行「需要 N 个 NPU 设备 + 选中布局」是**冗余**的 —— 同一
    //     个信息「运行在」那一行已经用固定条目（▣ 本机 RK3588 NPU（VAE
    //     解码）[自动]）说清楚了，重复一遍只是把卡片撑得很奇怪。
    //     不满足时**必须**显示：那是 toggle 被锁住的理由；没法确认时
    //     也要说清楚 —— 「暂时无法确认」和「不满足」不是一回事。
    h.deviceReqEl.innerHTML = "";
    const devShow = !!(devReq && devTotal > 1
                       && (!devReq.ok || devReq.unverified));
    if (devShow) {
      const head = document.createElement("span");
      head.className = "cc-device-req-label";
      head.textContent = `需要 ${devTotal} 个 NPU 设备`;
      h.deviceReqEl.appendChild(head);

      if (devReq.unverified) {
        // 卡枚举失败（driver 争用）⇒ **不能**判「硬件不满足」，如实说
        // 「暂时无法确认」。
        const note = document.createElement("span");
        note.className = "cc-device-req-layout";
        note.textContent = devReq.note || "暂时无法确认设备拓扑是否满足";
        h.deviceReqEl.appendChild(note);
      } else {
        const bad = document.createElement("span");
        bad.className = "cc-device-req-bad";
        bad.textContent = devReq.reason || "本机硬件不满足";
        h.deviceReqEl.appendChild(bad);
        // 把每个可选布局的缺项也列出来，用户能看懂「差哪张卡」。
        const lays = Array.isArray(devReq.layouts) ? devReq.layouts : [];
        for (const lay of lays) {
          const li = document.createElement("span");
          li.className = "cc-device-req-layout";
          li.textContent = lay.ok
            ? `✓ ${lay.label}`
            : `✗ ${lay.label}：${lay.reason || "不满足"}`;
          h.deviceReqEl.appendChild(li);
        }
      }
      h.deviceReqEl.classList.toggle("is-blocked", !devReq.ok);
      h.deviceReqEl.style.display = "";
    } else {
      h.deviceReqEl.style.display = "none";
    }

    // ---- 运行在 fieldset：cards / available_targets / 本模型占用的卡 任一
    // 变化才换节点。勾选集合也进 sig —— 用户点 checkbox 后要立刻反映
    // 到 toggle 的可用状态上。
    const radioSig = [
      (cards || []).map(c => `${c.npu_index}:${c.device_id || ""}`).join(","),
      (meta.available_targets || []).join(","),
      // 「每卡几份」进 sig —— 它决定渲染几个复选框，变了就得重建 fieldset。
      meta.max_replicas_per_card || 1,
      this._modelNpus(card.dataset.model).join(","),
      this._selectedSlots(card.dataset.model).join(","),
      // 设备拓扑布局进了 sig —— 插了第三张卡 / 装了 rknn2-runtime 之后，
      // 「运行在」里的第三个设备（EP 卡 or 本机 NPU）要跟着变。
      ((meta.card_requirements && meta.card_requirements.selected) || {}).id || "",
    ].join("|");
    if (h.lastRadioSig !== radioSig) {
      const newFs = this._makeTargetFieldset(
        card.dataset.model, meta,
        this._findSvcInSnapshot(card.dataset.model), cards);
      h.radioFieldsetEl.replaceWith(newFs);
      h.radioFieldsetEl = newFs;
      h.lastRadioSig = radioSig;
    }

    this._updateUsageBox(h, svc, state === "running", false);

    // ---- 倒计时
    this._updateUsageBox(h, svc, state === "running", true);

    if (isLoad) {
      h.countdownEl.textContent = `初始化中… 约 ${this._countdownSec(svc, "loading")}s`;
      h.countdownEl.style.display = "";
    } else {
      h.countdownEl.style.display = "none";
    }

    // ---- error pre
    if (isErr && svc.error) {
      h.errorEl.textContent = svc.error;
      h.errorEl.style.display = "";
    } else {
      h.errorEl.style.display = "none";
    }
  },

  // 找当前 snapshot 里 modelId 对应的 svc（toggle handler 用，
  // 避免闭包 svc 过时）。
  _findSvcInSnapshot(modelId) {
    const svcs = (this._snapshot && this._snapshot.services) || [];
    return svcs.find(s => s.model_id === modelId) || null;
  },

  // 该模型当前**所有**实例占用的卡（同一个模型可能同时跑在多张卡上）。
  _npuLabel(inst) {
    const cards = inst && Array.isArray(inst.npu_indices) ? inst.npu_indices : [];
    if (cards.length > 1) return cards.join(" + ");
    if (cards.length === 1) return cards[0];
    return inst ? inst.npu_index : "";
  },

  _modelNpus(modelId) {
    const svcs = (this._snapshot && this._snapshot.services) || [];
    return Array.from(new Set(
      svcs.filter(s => s.model_id === modelId && s.npu_index >= 0)
           .map(s => s.npu_index))).sort((a, b) => a - b);
  },

  // 「运行在」的勾选集合。v0.19 起是**数组**（同模型可多卡），早期版本
  // 是单个数字 —— 这里做一次兼容读取，免得热更新后老状态把 toggle 卡死。
  // 「槽位」= 卡号 + 本卡第几份，编码成 "卡:份"（例 "0:1" = 1828#0 的第 2 份）。
  //
  // 为什么要有「份」：同一张卡上可以并行跑几份同一个模型（小模型同卡多开
  // 能提高吞吐 —— 实测 RK1828：1 份 → 2 份，24 条界面文案 3.30s → 2.74s；
  // 2 卡各 2 份 → 1.45s / 2.31×）。光有卡号定位不了一份实例。
  //
  // ⚠️ 一份实例 = 一个独立的 worker 进程（自己的 rknn3 context + 自己的
  // per-PID DDS service），所以它们能**同时**各跑一个推理。
  _slotKey(npu, replica) {
    return String(npu) + ":" + String(replica || 0);
  },

  _parseSlot(key) {
    const parts = String(key).split(":");
    const n = Number(parts[0]);
    const r = Number(parts[1]);
    return [Number.isInteger(n) ? n : -1, Number.isInteger(r) ? r : 0];
  },

  // 用户勾选的槽位（"卡:份" 数组）
  _selectedSlots(modelId) {
    const raw = this._selectedTarget[modelId];
    if (!Array.isArray(raw)) return [];
    return raw.filter(k => typeof k === "string" && k.indexOf(":") >= 0);
  },

  // 用户勾选的**卡号**（从槽位派生，去重升序）—— 老调用方要的仍是卡号。
  _selectedTargets(modelId) {
    const cards = [];
    for (const key of this._selectedSlots(modelId)) {
      const [n] = this._parseSlot(key);
      if (n >= 0 && !cards.includes(n)) cards.push(n);
    }
    return cards;
  },

  // 本模型**正在跑**的槽位（"卡:份"）
  _modelSlots(modelId) {
    const out = [];
    for (const s of (this._snapshot && this._snapshot.services) || []) {
      if (s.model_id !== modelId) continue;
      if (!(s.npu_index >= 0)) continue;
      out.push(this._slotKey(s.npu_index, s.replica || 0));
    }
    return [...new Set(out)].sort();
  },

  // adopted peer —— 只读
  _makePeerCard(modelId, meta, svc) {
    const card = document.createElement("article");
    card.className = "cc-service-card cc-service-card-peer";
    card.dataset.model = modelId;
    card.dataset.source = svc._source;  // "adopted"

    const state = svc.status || "not_loaded";
    if (state === "running") card.classList.add("is-running");
    if (state === "loading") card.classList.add("is-pending");
    if (state === "error")   card.classList.add("has-error");

    // ---- head: title + peer-id 行 + 状态 dot
    const head = document.createElement("header");
    head.className = "cc-service-head";
    const title = document.createElement("h3");
    title.className = "cc-service-title";
    // 远端 peer：<model> @ <device_name>（device_name 来自 worker 的
    // info_handler.device_name 字段；hostname 放 peer-id 行）
    title.textContent = svc._peer_name
      ? `${meta.label} @ ${svc._peer_name}`
      : meta.label;
    head.appendChild(title);

    const peerId = document.createElement("span");
    peerId.className = "cc-peer-id";
    const peerLabel = svc._peer_name || (svc._peer_guid || "").slice(0, 8) || "远端";
    peerId.textContent = `peer: ${peerLabel}`;
    if (svc.pid) {
      peerId.textContent += ` · PID ${svc.pid}`;
      peerId.title = `远端 worker 真实 PID ${svc.pid}`;
    }
    head.appendChild(peerId);

    // v0.8: 状态用一个小色点代替整块 badge —— title 旁的 toggle 旁边
    // 也是同样的小点。状态文案让用户从 model-desc 上方的 meta 行拿。
    const dot = document.createElement("span");
    dot.className = "cc-state-dot";
    dot.dataset.state = state;
    head.appendChild(dot);

    card.appendChild(head);

    const body = document.createElement("div");
    body.className = "cc-service-body";

    const ro = document.createElement("div");
    ro.className = "cc-readonly";
    ro.textContent = "只读 · 本机无权操作 peer service";
    body.appendChild(ro);

    if (state === "error" && svc.error) {
      const pre = document.createElement("pre");
      pre.className = "cc-service-error-pre";
      pre.textContent = svc.error;
      body.appendChild(pre);
    }

    // v0.15: adopted peer 卡 loading 时给中性文案(route A) —— 本机无权
    // 操作,精确秒数无意义且 adoption 后 locked_at - start_at 必是错的,
    // 只解释 state-dot 脉冲即可。其他状态不动。
    if (state === "loading") {
      const note = document.createElement("div");
      note.className = "cc-peer-loading-note";
      note.textContent = "远端正在加载…";
      body.appendChild(note);
    }

    card.appendChild(body);
    return card;
  },

  // 启用/禁用/重启三条路径的公共骨架：发请求 → 失败则按语义决定是否
  // 弹窗 → 刷新。抽出来是因为三者除 method/path/body/文案外完全同构。
  async _computeAction(path, method, body, actionLabel) {
    // 同模型的启停请求在飞 → 忽略重复点击(后端会排队,但重复请求会让
    // 用户多等一轮:启用 → 快照还没刷新的 1s 窗口内再点 → 变成"禁用")。
    const key = (body && body.model) || "";
    if (key && this._pendingModels.has(key)) return;
    if (key) this._pendingModels.add(key);
    try {
      const r = await fetch(API_PREFIX + path, {
        method,
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body),
      });
      if (!r.ok) {
        const text = await r.text();
        if (isRemotePeerRejection(r.status, text)) return;
        alert(`${actionLabel}失败 (HTTP ${r.status}): ` +
              computeErrorDetail(r.status, text));
      }
    } catch (e) {
      alert("请求失败: " + e.message);
    } finally {
      if (key) this._pendingModels.delete(key);
    }
    await this.load();
  },

  // 「运行在」是多选：一个模型可以同时跑在多张卡上**、同一张卡上跑多份**
  // （后端为每个**槽位**各 spawn 一个 worker）。
  //
  // ``slots`` 是槽位数组（"卡:份" 或 {npu_index, replica}）；``npu_index``
  // 仍然带上（老后端 / 排障时看快照用），但后端以 ``slots`` 为准。
  _enableInstance(slots, model) {
    // slots 为 null ⇒ 「自动」：**不带 npu_index / slots**，后端按卡位
    // 策略挑卡（app/core/compute/card_roles.py）。
    if (slots === null || slots === undefined) {
      return this._computeAction("/compute/instances", "POST",
                                 {model}, "启用");
    }
    const list = (Array.isArray(slots) ? slots : [slots]).map((s) => {
      if (typeof s === "string") {
        const [n, r] = this._parseSlot(s);
        return {npu_index: n, replica: r};
      }
      return {npu_index: s.npu_index, replica: s.replica || 0};
    });
    const cards = [...new Set(list.map(s => s.npu_index))];
    return this._computeAction("/compute/instances", "POST",
                               {npu_index: cards, slots: list, model}, "启用");
  },

  // 禁用：给了 npu_index / replica 就只停**那一份**，否则停该模型全部实例。
  _disableInstance(model, npu_index, replica) {
    const body = {model};
    if (Number.isInteger(npu_index) && npu_index >= 0) {
      body.npu_index = npu_index;
      if (Number.isInteger(replica) && replica > 0) body.replica = replica;
    }
    return this._computeAction("/compute/instances", "DELETE", body, "卸载");
  },

  _restartInstance(model) {
    return this._computeAction("/compute/restart", "POST", {model}, "重启");
  },

  _makeServiceCard(modelId, meta, inst, cards) {
    const card = document.createElement("article");
    card.className = "cc-service-card";
    card.dataset.model = modelId;

    // 状态 → 卡片整体边框色 + badge 文字
    const state = inst ? inst.status : "disabled";
    if (state === "running")    card.classList.add("is-running");
    if (state === "loading" || state === "queued")
                                card.classList.add("is-pending");
    if (state === "error")      card.classList.add("has-error");

    // ----- head
    const head = document.createElement("header");
    head.className = "cc-service-head";
    const title = document.createElement("h3");
    title.className = "cc-service-title";
    title.textContent = meta.label;
    head.appendChild(title);
    for (const cap of meta.capability_types || []) {
      const c = document.createElement("span");
      c.className = "cc-service-cap";
      c.textContent = cap;
      head.appendChild(c);
    }
    const badge = document.createElement("span");
    badge.className = "cc-service-badge";
    badge.dataset.state = state;
    if (state === "running")        { badge.classList.add("is-running");    badge.textContent = "运行中"; }
    else if (state === "loading")   { badge.classList.add("is-loading");    badge.textContent = "加载中…"; }
    else if (state === "queued")    { badge.classList.add("is-queued");     badge.textContent = "排队中"; }
    else if (state === "ready_lazy"){ badge.classList.add("is-ready-lazy"); badge.textContent = "已启用（待加载）"; }
    else if (state === "error")     { badge.classList.add("is-error");      badge.textContent = "启动失败"; }
    else                            { badge.textContent = "未启用"; }
    head.appendChild(badge);
    card.appendChild(head);

    const body = document.createElement("div");
    body.className = "cc-service-body";

    // ----- 子模型清单（informational）
    if (meta.submodels && meta.submodels.length) {
      const subs = document.createElement("div");
      subs.className = "cc-submodels";
      for (const sm of meta.submodels) {
        const row = document.createElement("div");
        row.className = "cc-submodel-row";
        const role = document.createElement("span");
        role.className = "cc-submodel-role";
        role.textContent = sm.role;
        row.appendChild(role);
        const mem = document.createElement("span");
        mem.className = "cc-submodel-mem";
        mem.textContent = `~${sm.memory_estimate_mb} MB · 加载 ${sm.estimated_init_seconds}s`;
        row.appendChild(mem);
        const tg = document.createElement("span");
        tg.className = "cc-submodel-targets";
        tg.textContent = this._targetsLabel(sm.files);
        tg.title = (sm.files || []).join(", ");
        row.appendChild(tg);
        subs.appendChild(row);
      }
      body.appendChild(subs);
    }

    // ----- 目标 checkbox（3588 / 182x#0 / 182x#1 / ...，可多选）
    const fieldset = this._makeTargetFieldset(modelId, meta, inst, cards);
    body.appendChild(fieldset);

    // ----- 操作控件：二元开关（左 off / 右 on）+ 状态行
    const actions = document.createElement("div");
    actions.className = "cc-service-actions";
    const sw = document.createElement("button");
    sw.type = "button";
    sw.className = "cc-svc-switch";
    // 已废弃的 switch 节点（v0.7 起被启用/禁用/重启三个显式按钮取代），
    // 这里保留 dataset.target 只是为了不破坏任何残留样式选择器。
    const selectedTarget = this._selectedTargets(modelId)[0]
      ?? (inst ? inst.npu_index : this._defaultTargetNpu(cards));
    sw.dataset.target = String(selectedTarget);

    const noCards = !cards || cards.length === 0;
    const isOn   = state === "running" || state === "loading" || state === "queued";
    const isLoad = state === "loading" || state === "queued";
    const isErr  = state === "error";
    sw.classList.toggle("is-on", isOn);
    sw.classList.toggle("is-loading", isLoad);
    sw.classList.toggle("is-error", isErr);
    // 加载期间锁定不可点（避免误取消）；无卡时也锁定。
    if (noCards || isLoad) {
      sw.classList.add("is-disabled");
      sw.disabled = true;
    }
    sw.title = noCards
      ? "无可用 NPU 卡"
      : this._switchTitle(meta, inst, isLoad);
    sw.setAttribute("aria-label",
      this._switchAriaLabel(meta, inst, noCards, isLoad));

    const knob = document.createElement("span");
    knob.className = "cc-svc-switch-knob";
    sw.appendChild(knob);

    sw.addEventListener("click", () => {
      if (sw.disabled) return;
      const target = parseInt(sw.dataset.target, 10);
      this.toggle(modelId, target);
    });
    actions.appendChild(sw);
    body.appendChild(actions);

    const statusLine = document.createElement("div");
    statusLine.className = "cc-service-status-line";
    statusLine.dataset.state = state;
    statusLine.textContent = this._statusLineText(modelId, meta, inst);
    body.appendChild(statusLine);

    // error 时挂错误信息块
    if (inst && inst.status === "error" && inst.error) {
      const pre = document.createElement("pre");
      pre.className = "cc-service-error-pre";
      pre.textContent = inst.error;
      body.appendChild(pre);
    }

    card.appendChild(body);
    return card;
  },

  // 把 submodel.files（["vision_Qwen3-VL-4B.1828.rknn", ...]）解析成可读标签
  _targetsLabel(files) {
    if (!files || !files.length) return "—";
    const suffixes = new Set();
    for (const f of files) {
      if (f.endsWith(".1828.rknn")) suffixes.add("182x");
      else if (f.endsWith(".3588.rknn")) suffixes.add("3588");
      else if (f.endsWith(".weight"))   suffixes.add("(共享权重)");
    }
    if (!suffixes.size) return files.join(", ");
    return Array.from(suffixes).join(" + ");
  },

  // 「不占 EP 协卡」的模型（requires_cards=0）—— 跑在板子**自带的** NPU 上。
  //
  // ⚠️ 判定必须用「显式 0」而不是「falsy」：``requires_cards: 0`` 是**合法
  // 声明**（数字人 LiteAvatar 就是），``|| 1`` 那种写法会把 0 当成「没填」。
  _isLocalOnlyModel(meta, inst) {
    const raw = (meta && meta.requires_cards !== undefined
                 && meta.requires_cards !== null)
      ? meta.requires_cards
      : (inst && inst.requires_cards !== undefined
         && inst.requires_cards !== null)
        ? inst.requires_cards
        : 1;
    return Number(raw) === 0;
  },

  _makeTargetFieldset(modelId, meta, inst, cards) {
    // v0.8 patch: 改回 radio + fieldset（v0.7 形态）。用户反馈
    // <select> 在 tick patch 路径下 dropdown 还是会被关闭（即使我们
    // 不再 detach 节点，浏览器对 <select> 的 open 状态机很敏感），
    // radio 没有 open 状态机，patch 算法能完全保留用户的勾选。
    // v0.8 的 patch（_renderedCard 复用节点）+ radio 组合：用户点了
    // 某个 radio 后，sig 在 _selectedTarget 变化时才会重建 card，
    // 重建前 radio 节点保持，焦点与勾选不变。
    const fs = document.createElement("fieldset");
    fs.className = "cc-target-pick";
    const legend = document.createElement("legend");
    legend.textContent = "运行在";
    fs.appendChild(legend);

    const opts = document.createElement("div");
    opts.className = "cc-target-options";

    // 历史 bug：之前假设 ``npu_index == 0`` 是 RK3588 主控 SoC，把
    // enumerate 第 1 张 182x 显示成 "RK182x #0"，导致顶部内存条
    // 「运行在」的 #K 与系统其它地方（比如 librknnsmi / 系统
    // 信息页）对不上 —— 选 #0 实际跑在 #1 上。
    //
    // 真相：``RKNN3Lite().get_devices_id()`` 枚举的是 RK182x 协卡
    // （wdnai SDK 把 3588 走 ``device_id="rk3588"`` 路径，不在
    // npu 枚举里）。enumerate index 就是真实的 NPU 编号，
    // "RK182x #N" 的 N 直接等于 enumerate index，不再 offset。
    const MAX_RK182X_OPTIONS = CC_MAX_RK182X_CARDS;
    const sorted = this._sortNpuCards(this._modelCards(cards));
    const sortedIndices = sorted.map(c => c.npu_index);
    // ⚠️ **不能写成** `(meta && meta.requires_cards) || (inst && inst.requires_cards) || 1`
    // —— 那个 `||` 链会把**显式的 0** 当成「没填」⇒ 回退到 1。
    //
    // 「不占 EP 协卡」的模型（数字人 LiteAvatar：requires_cards=0 +
    // card_requirements.layouts[0].ep_cards=0 + local_npu=1）会被算成
    // 「要占 1 张卡」⇒ 前端给它渲染一堆 RK182x 复选框，用户随手勾一张
    // 协卡，后端却按 local-only 分支起在板载 NPU 上 ⇒ 界面与实际不符。
    const _reqCards = (meta && meta.requires_cards !== undefined
                       && meta.requires_cards !== null)
      ? meta.requires_cards
      : (inst && inst.requires_cards !== undefined
         && inst.requires_cards !== null)
        ? inst.requires_cards
        : 1;
    const requiresCards = Number(_reqCards);
    // 「本机 NPU only」—— 不占 EP 协卡，没有卡可选。
    const localOnly = this._isLocalOnlyModel(meta, inst);

    // v0.8: 模型本身只支持某些 target（available_targets，如 ["182x"]）；
    // 不支持的卡灰掉 + 不可点。
    const supported = new Set(
      (meta.available_targets && meta.available_targets.length)
        ? meta.available_targets
        : (inst && inst.available_targets && inst.available_targets.length)
            ? inst.available_targets
            : ["182x"]
    );

    if (requiresCards > 1 && sortedIndices.length < requiresCards) {
      this._selectedTarget[modelId] = [];
      const ph = document.createElement("span");
      ph.className = "cc-mem-empty";
      ph.style.fontSize = "12px";
      if (sortedIndices.length > 0) {
        ph.textContent =
          `需要 ${requiresCards} 张算力卡（本机 ${sortedIndices.length} 张），无法启用`;
      } else {
        ph.textContent = "未检测到 NPU 卡 —— 等待 enumerate…";
      }
      opts.appendChild(ph);
      fs.appendChild(opts);
      return fs;
    }

    // 默认勾选：用户在「运行在」里选过的那些卡；其次是当前实例实际占用的
    // 卡（多卡时全部勾上）；再其次 config.compute.autostart 里声明的
    // npu_index；最后兜底第一个 supported target。
    let defaults;
    if (requiresCards > 1) {
      // 多卡模型（要占 N 张卡的那种）：仍是「按卡」，一份一个实例
      //
      // ⚠️ 必须是**槽位键**（"卡:份"）而不是裸卡号 —— 后面拿
      // ``defaults.has(slot)`` 去匹配复选框时对不上（裸卡号是数字
      // 0/1，槽位键是 "0:0"/"1:0"）⇒ 复选框显示成未勾选，而模型
      // 其实**必须占满**这些卡，用户也改不动（多卡模型本来就 disabled）
      // ⇒ 开关永远点不动。
      defaults = new Set(
        sortedIndices.slice(0, requiresCards).map(idx => this._slotKey(idx, 0))
      );
    } else if (localOnly) {
      // 「本机 NPU only」—— 这个模型**只能**跑在板载 RK3588 上，
      // 所以唯一可选的设备就是它（勾上 = npu_index=-1 的哨兵）。
      defaults = new Set([this._slotKey(LOCAL_NPU_INDEX, 0)]);
    } else {
      defaults = new Set(this._selectedSlots(modelId));
      if (defaults.size === 0) {
        const running = this._modelSlots(modelId);
        if (running.length) defaults = new Set(running);
      }
      if (defaults.size === 0 && inst && inst.npu_index >= 0) {
        defaults.add(this._slotKey(inst.npu_index, inst.replica || 0));
      }
      if (defaults.size === 0 && inst
          && Number.isInteger(inst._default_npu_index)
          && inst._default_npu_index >= 0) {
        defaults.add(this._slotKey(inst._default_npu_index, 0));
      }
      if (defaults.size === 0) {
        for (const idx of sortedIndices) {
          if (supported.has("182x")) {
            defaults.add(this._slotKey(idx, 0));
            break;
          }
        }
      }
    }
    // 只保留真实枚举出来的卡，避免 snapshot 里的陈旧卡号留下幽灵勾选。
    // ⚠️ defaults 现在装的是**槽位**（"卡:份"），要拆出卡号再比。
    // ⚠️ **本机 NPU（-1）不是枚举出来的卡** —— 它是板载 SoC 自己的 NPU，
    // 不在 RKNN3 的设备枚举里 ⇒ 不能拿 sortedIndices 去卡它。
    for (const key of Array.from(defaults)) {
      const [n] = this._parseSlot(key);
      if (n === LOCAL_NPU_INDEX) continue;
      if (!sortedIndices.includes(n)) defaults.delete(key);
    }
    this._selectedTarget[modelId] = Array.from(defaults);

    // ⚠️ **没有「自动（按卡位策略）」这个选项了**（2026-11-26）。
    //
    // 「运行在」现在**只列这个模型能跑的设备**：RK3588（板载内置 NPU）+
    // RK182x #N（EP 协卡）—— 每个设备一个复选框，勾哪个就跑在哪。
    //
    // 为什么去掉「自动」：那个选项让用户看到的是一个**抽象的策略**（让后端
    // 按卡位角色挑卡），而不是「这个模型到底能跑在哪」。用户在算力页上
    // 看到的设备清单（RK3588 / RK182x #0 / RK182x #1）才是真正要选的。
    // 后端的卡位策略（app/core/compute/card_roles.py）仍然保留 —— 向导
    // 「一键开启」等不经过这个 picker 的调用方照旧用它。

    let rendered = 0;      // 已渲染的**可勾选**槽位数（locked 项不计入）
    let drewAny = false;   // 至少画出了一个设备？占位文案靠它判断
    // 同一张卡上可以跑几份 —— 模型 manifest 的 ``max_replicas_per_card``。
    // 2 ⇒ 每张卡两个复选框（"1828#0" 的第 1 份 / 第 2 份）。
    const maxReplicas = Math.max(1, Number(
      (meta && meta.max_replicas_per_card)
      || (inst && inst.max_replicas_per_card) || 1
    ));

    const renderOpt = (npuIndex, title, sub, targetFamily, supportedFlag,
                       replica, locked) => {
      // 不支持的 target 不渲染（直接跳过）—— 用户只看到能用的 NPU 卡。
      const isSup = supportedFlag !== false;
      if (!isSup) return;
      // ---- locked：设备由**模型拓扑**决定 ⇒ 勾上且**不允许取消** ----
      //
      // 典型例子是本机 RK3588（板载 NPU）：它不在 RKNN3 的设备枚举里，
      // 不是通过 npu_index 绑定的（worker 在 open 阶段自己挑这个设备），
      // 用户改勾选不生效 ⇒ 界面上直接锁死，别给一个骗人的开关。
      //
      // ⚠️ locked 项**不计入 rendered**（它不是一个可选槽位，也不能让
      // 「RK182x #0/#1」的渲染上限被它挤掉）。
      const isLocked = locked === true;
      const slot = this._slotKey(npuIndex, replica);
      const label = document.createElement("label");
      label.className = "cc-target-opt";
      // 第 2 份起（每张卡的第二个复选框）**整个选项加括号**：
      // 「RK182x #0-1 | (☐ #0-2)」。
      //
      // ⚠️ 括号要包住**复选框本身** ⇒ 用 CSS 伪元素（::before/::after），
      // **不能**把括号写进标题文本 —— 那样会变成「☐ (#0-2)」，括号跑到框外，
      // 而且括号和框之间会被 flex gap 撑开。
      if (Number(replica || 0) > 0) label.classList.add("cc-target-opt-bracket");
      if (isLocked) label.classList.add("cc-target-opt-locked");
      label.title = sub || "";
      const input = document.createElement("input");
      // checkbox 而非 radio：同一个模型可以同时跑在多张卡上、同一张卡上
      // 跑多份（每个勾选的**槽位**各起一个 worker，各占一份 NPU 内存）。
      input.type = "checkbox";
      input.value = slot;
      input.className = "cc-target-radio";
      if (isLocked) {
        // 锁定：永远勾上、永远点不动。
        input.checked = true;
        input.disabled = true;
      } else {
        if (defaults.has(slot)) input.checked = true;
        if (requiresCards > 1) {
          input.disabled = true;
          // 多卡模型：这些卡是**必须占满**的，同样不可取消 ⇒ 跟 locked
          // 用同一套视觉（勾上 + 中性色 + 不可点），别一个灰一个蓝。
          label.classList.add("cc-target-opt-locked");
        }
      }
      // ⚠️ locked 项**不注册 change** —— 它不是用户的选择，变了也不该
      // 写进 _selectedTarget（那个键是「用户选中的槽位」，写进去会被
      // 当成「要起一个绑在 -1 上的 worker」发出去）。
      if (!isLocked) {
        input.addEventListener("change", () => {
          if (requiresCards > 1) return;
          const cur = new Set(this._selectedSlots(modelId));
          if (input.checked) cur.add(slot); else cur.delete(slot);
          this._selectedTarget[modelId] = Array.from(cur);
        });
      }
      label.appendChild(input);
      const txt = document.createElement("span");
      txt.textContent = title;
      label.appendChild(txt);
      opts.appendChild(label);
      drewAny = true;
      if (!isLocked) rendered += 1;
    };

    // ---- 设备清单：RK3588（板载内置 NPU）+ RK182x #N（EP 协卡）----
    //
    // 哪个设备出现，取决于 manifest 的 ``available_targets``：
    // * ["182x"] → 只有 EP 协卡（绝大多数模型）
    // * ["3588"] → 只有板载 RK3588（数字人 LiteAvatar 这类不占协卡的）
    //
    // RK3588 的卡号是 **-1**（LOCAL_NPU_INDEX 哨兵）：它不在 RKNN3 的设备
    // 枚举里（枚举出来的是 RK182x 协卡），但它是**真实存在的一个设备**，
    // 所以给它一个可勾选的复选框，而不是一句说明文字。

    // ① RK3588 —— 本机板载内置 NPU
    //
    // 出现在两种情况：
    //   * 「本机 NPU only」的模型（数字人 LiteAvatar）：它是**唯一**设备；
    //   * 其它模型、但 manifest 声明了 local_npu（Qwen-Image-2.1 的 VAE
    //     走本机 rknn2）：被模型**自动占用**，也在清单里露个面。
    //
    // ⚠️ 两种情况都**锁定**（勾上 + 不允许取消）：
    //   * 它不是通过 npu_index 绑定的（worker 在 open 阶段自己挑这个
    //     设备），用户改了勾选也不会生效 ⇒ 给一个能点的开关是骗人；
    //   * local-only 模型取消勾选后，界面显示「没勾」而实际仍跑在
    //     RK3588 上（兜底仍会发 -1）⇒ 状态对不上。
    //
    // ⚠️ 判断条件**不能**写成 ``supported.has("3588")`` —— Qwen-Image-2.1 的
    // available_targets 是 ["182x"]（它主要跑协卡），拿它当闸门会把
    // RK3588 整条藏掉，正好是用户要修的那个形态。
    const devReq = (meta && meta.card_requirements) || null;
    const sel = (devReq && devReq.selected) || null;
    const localNpu = localOnly ? 0 : Number((sel && sel.local_npu) || 0);
    if (localOnly || localNpu > 0) {
      renderOpt(LOCAL_NPU_INDEX, "RK3588",
                (sel && sel.local_label)
                  ? sel.local_label
                  : (localOnly
                      ? "本机内置 NPU（板载 RK3588，不占 EP 协卡）"
                      : "本机 RK3588 内置 NPU（模型自动占用）"),
                "3588", true, 0, /* locked */ true);
    }

    // ② RK182x #N —— EP 协卡
    // enumerate index 本身就是 NPU 编号。3588 走 device_id 路径不在
    // npu 枚举里 —— enumerate 0 就是第一张 182x 协卡，label 写
    // "RK182x #0"，input value 也是 0（直接给 worker 用）。
    // 排序按 npu_index 升序，与顶部 182x 内存条位置完全对齐。
    for (const card of sorted) {
      if (rendered >= MAX_RK182X_OPTIONS * maxReplicas) break;
      if (requiresCards > 1 && rendered >= requiresCards) break;
      const idx = card.npu_index;
      // 一张卡上几份 → 几个复选框：「RK182x #0」/「RK182x #0 (2)」。
      // 第 1 份的标题保持原样（老截图/文案不变），第 2 份起加后缀。
      for (let rep = 0; rep < maxReplicas; rep++) {
        if (requiresCards > 1 && rep > 0) break;   // 多卡模型：一份一个实例
        // 「RK182x #0-1」/「#0-2」= 卡 0 的第 1 份 / 第 2 份。
        //
        // ⚠️ **每张卡只有第一个写全名**，后面的省掉 "RK182x " 前缀 ——
        // 四个并排时全名太占地方（有溢出风险）。「卡号-份号」的形式本身
        // 已经能看出是哪个卡哪一份。
        //
        // 第 2 份起**整个选项被括号包住**（renderOpt 里加的
        // cc-target-opt-bracket ⇒ CSS 伪元素）：「(☐ #0-2)」。
        const title = rep === 0
          ? `RK182x #${idx}-${rep + 1}`
          : `#${idx}-${rep + 1}`;
        renderOpt(idx, title,
                  card.device_id || `npu #${idx}`,
                  "182x", supported.has("182x"), rep);
      }
    }
    if (!drewAny) {
      const ph = document.createElement("span");
      ph.className = "cc-mem-empty";
      ph.style.fontSize = "12px";
      ph.textContent = "未检测到 NPU 卡 —— 等待 enumerate…";
      opts.appendChild(ph);
    }

    fs.appendChild(opts);
    return fs;
  },

  _defaultTargetNpu(cards) {
    if (!cards || !cards.length) return 0;     // 兜底：选 enumerate #0
    const sorted = this._sortNpuCards(this._modelCards(cards));
    return sorted.length ? sorted[0].npu_index : 0;
  },

  // 只保留「能跑 rknn 模型」的卡。
  //
  // v0.30 起 ``snapshot.cards`` **只含本机 EP 协卡**（后端已按 PCI BDF
  // 排序编号，卡号 = 0 起连续），RGA/VPU 与 mdns 对端机器都不在里面 ——
  // 所以这个过滤在新后端上是恒等的；留着是为了兼容老后端。
  // 卡号口径见后端 ``app.core.compute.cards``。
  _modelCards(cards) {
    const mc = this._snapshot && this._snapshot.model_cards;
    if (!Array.isArray(mc)) return cards;
    const keep = new Set(mc);
    return (cards || []).filter((c) => keep.has(c.npu_index));
  },

  // NPU 卡片按卡号 (npu_index) 升序，与 label "RK182x #N" 完全对齐。
  //
  // **卡号 = 本机 EP 协卡按 PCI BDF 排序后的序号**（0 起），不是驱动
  // 枚举列表里的位置 —— 后者会被 mdns 发现的对端机器挤动（对端上线 →
  // 本机卡整体后移 1，label 与实际卡就对不上了）。
  //
  // ties 时按 device_id 字符串作 tiebreaker 稳定顺序。
  // 入参可能是 [{npu_index, device_id, ...}, ...]；按 npu_index 去重。
  _sortNpuCards(cards) {
    const seen = new Map();
    for (const c of (cards || [])) {
      if (c && !seen.has(c.npu_index)) seen.set(c.npu_index, c);
    }
    return Array.from(seen.values()).sort((a, b) => {
      const idxA = (a.npu_index || 0) - (b.npu_index || 0);
      if (idxA !== 0) return idxA;
      const da = (a.device_id || "").toString();
      const db = (b.device_id || "").toString();
      return da.localeCompare(db);
    });
  },

  // v0.8: 校验"已选 NPU"——用户必须先在「运行在」里勾至少一张卡，
  // toggle 才能启用。已 bind 的实例也算（多卡时任一张占用即算）。
  _hasTargetPicked(modelId, svc) {
    if (svc && svc.npu_index >= 0) return true;
    if (this._modelNpus(modelId).length) return true;
    // ⚠️ 「本机 NPU only」的模型（数字人 LiteAvatar）：它的设备是板载
    // RK3588，卡号哨兵 -1 ⇒ ``_selectedTargets``（只收 >= 0 的协卡号）
    // 会把它滤掉 ⇒ 这里必须单独放行，否则开关永远点不动。
    if (this._isLocalOnlyModel(null, svc)) return true;
    return this._selectedTargets(modelId).length > 0;
  },

  // v0.8: 加载中倒计时（按 estimated_init_seconds - (now - started_at)）
  _countdownSec(svc, kind) {
    const snap = this._snapshot || {};
    const perModel = snap.estimated_init_seconds_per_model || {};
    const est = perModel[svc.model_id] ?? snap.default_estimated_init_seconds ?? 30;
    if (kind === "loading") {
      const elapsed = Math.max(0, Date.now() / 1000 - (svc.started_at || 0));
      return Math.max(0, Math.round(est - elapsed));
    }
    return est;
  },

  _renderSummary() {
    const snap = this._snapshot || {};
    const cards = snap.cards || [];
    // v0.15: 双段汇总"本机 X / 远端 Y",不再合并。snapshot 端产出 6 个
    // per-source 字段(running/loading/error),客户端直接读。not_loaded
    // 不计入 —— 是默认态,per-card "未启用" badge 已显示。
    const rk182xCount = Math.min(
      CC_MAX_RK182X_CARDS,
      cards.length,
    );
    const L = {
      run:  snap.local_running_count  || 0,
      load: snap.local_loading_count || 0,
      err:  snap.local_error_count   || 0,
    };
    const R = {
      run:  snap.remote_running_count  || 0,
      load: snap.remote_loading_count || 0,
      err:  snap.remote_error_count   || 0,
    };
    const localParts = [];
    if (L.run)  localParts.push(`${L.run} 运行`);
    if (L.load) localParts.push(`${L.load} 加载`);
    if (L.err)  localParts.push(`${L.err} 失败`);
    const remoteParts = [];
    if (R.run)  remoteParts.push(`${R.run} 运行`);
    if (R.load) remoteParts.push(`${R.load} 加载`);
    if (R.err)  remoteParts.push(`${R.err} 失败`);
    const peerCount = Array.isArray(snap.peers) ? snap.peers.length : 0;
    const parts = [`${rk182xCount} 张算力卡`];
    if (peerCount)          parts.push(`${peerCount} 台远端设备`);
    if (localParts.length)  parts.push(`本机 ${localParts.join("/")}`);
    if (remoteParts.length) parts.push(`远端 ${remoteParts.join("/")}`);
    const at = document.getElementById("cc-collected-at");
    if (at) at.textContent = parts.join(" · ");
    const last = snap.last_updated;
    if (last) {
      const ago = Math.max(0, Math.round(Date.now() / 1000 - last));
      this.setFoot(`数据 ${ago} 秒前刷新`, ago > 5 ? "warn" : "");
    }
  },

  setFoot(msg, kind) {
    const el = document.getElementById("cc-foot");
    if (!el) return;
    el.className = "cc-foot " + (kind || "");
    el.textContent = msg || "";
  },
};

/* ---------------------------------------------------------------- *
 * 注册发现 (Discovery) page — 读 registry，不调 wdndds              *
 * ---------------------------------------------------------------- */

const Discovery = {
  // 缓存上一次 HW 渲染状态（用户改 checkbox 但未保存时需要回填 / diff）
  _hwCaps: [],
  _hwDirty: false,

  init() {
    if (this.initialized) return;
    this.initialized = true;

    const enableAll  = document.getElementById("discovery-hw-enable-all");
    const disableAll = document.getElementById("discovery-hw-disable-all");
    const saveBtn    = document.getElementById("discovery-hw-save");

    if (enableAll)  enableAll .addEventListener("click", () => this.setAllHw(true));
    if (disableAll) disableAll.addEventListener("click", () => this.setAllHw(false));
    if (saveBtn)    saveBtn   .addEventListener("click", () => this.saveHw());
  },

  async load() {
    this.init();
    try {
      const r = await fetch(API_PREFIX + "/compute/capabilities");
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      this.render(data);
    } catch (e) {
      const list = document.getElementById("discovery-list");
      if (list) list.innerHTML = `<div class="page-placeholder danger">加载失败: ${e.message}</div>`;
    }
  },

  render(data) {
    const swCaps = (data && data.sw_capabilities) || [];
    const hwCaps = (data && data.hw_capabilities) || [];

    this._hwCaps = hwCaps.map((c) => ({ ...c }));
    this._hwDirty = false;
    this._renderHwPane();
    this._renderSwPane(swCaps);
  },

  _renderSwPane(caps) {
    const at = document.getElementById("discovery-collected-at");
    const list = document.getElementById("discovery-list");
    const summary = document.getElementById("discovery-sw-summary");
    const hint = document.getElementById("discovery-sw-hint");
    if (!list) return;
    if (hint) hint.textContent = `${caps.length} 个 SW capability`;
    if (at) at.textContent = `SW ${caps.length} · HW ${this._hwCaps.length}`;
    if (summary) {
      summary.textContent = caps.length === 0
        ? "当前没有 SW capability —— 到 算力配置 启用模型后这里会显示。"
        : "运行中实例暴露的软件能力（SW）。每个能力由一个 RKNN 模型承载。";
    }
    if (caps.length === 0) {
      list.innerHTML = `
        <div class="page-placeholder">
          <div class="page-placeholder-icon" aria-hidden="true">⌖</div>
          <div class="page-placeholder-title">等待算力实例</div>
          <div class="page-placeholder-text">
            启用 算力配置 中的实例后，这里会列出对应的能力。
          </div>
        </div>`;
      return;
    }
    list.innerHTML = "";
    for (const c of caps) {
      const card = document.createElement("article");
      card.className = "discovery-card";
      card.innerHTML = `
        <header class="discovery-card-head">
          <span class="discovery-cap-type">${c.type}</span>
          <code class="discovery-cap-name">${c.name}</code>
        </header>
        <div class="discovery-card-meta">
          <span>来自 <strong>${c.model}</strong></span>
          <span>NPU #${c.npu_index}</span>
          <span>~${c.memory_estimate_mb} MB</span>
        </div>
      `;
      list.appendChild(card);
    }
  },

  _renderHwPane() {
    const list = document.getElementById("discovery-hw-list");
    const summary = document.getElementById("discovery-hw-summary");
    const hint = document.getElementById("discovery-hw-hint");
    const saveBtn = document.getElementById("discovery-hw-save");
    if (!list) return;

    const enabledCount = this._hwCaps.filter((c) => c.enabled).length;
    if (hint) hint.textContent = `${enabledCount} / ${this._hwCaps.length} 已启用`;
    if (summary) {
      summary.textContent = this._hwDirty
        ? "有未保存的修改 —— 点“保存修改”写入 config.jsonc。"
        : "本机硬件能力（HW）配置；勾选/取消勾选后保存即生效。";
    }
    if (saveBtn) {
      saveBtn.disabled = !this._hwDirty;
      saveBtn.classList.toggle("vd-btn-primary", this._hwDirty);
    }

    list.innerHTML = "";
    for (const c of this._hwCaps) {
      const card = document.createElement("article");
      card.className = "discovery-card" + (c.enabled ? "" : " is-disabled");
      card.dataset.cap = c.capability_type;
      card.innerHTML = `
        <header class="discovery-card-head">
          <span class="discovery-cap-type is-hw">${c.capability_type}</span>
          <code class="discovery-cap-name">${c.class_name}</code>
          <label class="toggle" title="${c.enabled ? "点击禁用" : "点击启用"}">
            <input type="checkbox" ${c.enabled ? "checked" : ""} />
            <span class="toggle-track"></span>
          </label>
        </header>
        <div class="discovery-card-meta">
          <span>类别：<strong>${c.category}</strong></span>
          <span class="discovery-card-status ${c.enabled ? "is-on" : "is-off"}">${c.enabled ? "已启用" : "已禁用"}</span>
        </div>
        <div class="discovery-card-desc">${c.description}</div>
      `;
      const cb = card.querySelector('input[type="checkbox"]');
      cb.addEventListener("change", () => {
        c.enabled = cb.checked;
        card.classList.toggle("is-disabled", !c.enabled);
        const status = card.querySelector(".discovery-card-status");
        status.textContent = c.enabled ? "已启用" : "已禁用";
        status.classList.toggle("is-on", c.enabled);
        status.classList.toggle("is-off", !c.enabled);
        cb.parentElement.title = c.enabled ? "点击禁用" : "点击启用";
        this._hwDirty = true;
        this._renderHwPane();
      });
      list.appendChild(card);
    }
  },

  setAllHw(value) {
    for (const c of this._hwCaps) c.enabled = !!value;
    this._hwDirty = true;
    this._renderHwPane();
  },

  async saveHw() {
    const saveBtn = document.getElementById("discovery-hw-save");
    if (saveBtn) saveBtn.disabled = true;
    const updates = {};
    for (const c of this._hwCaps) updates[c.capability_type] = !!c.enabled;
    try {
      const r = await fetch(API_PREFIX + "/compute/hardware-capabilities", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ updates }),
      });
      const text = await r.text();
      let body;
      try { body = JSON.parse(text); } catch { body = { detail: text }; }
      if (!r.ok) {
        const msg = body.detail || ("HTTP " + r.status);
        const summary = document.getElementById("discovery-hw-summary");
        if (summary) {
          summary.textContent = "保存失败: " + msg;
          summary.classList.add("danger");
        }
        return;
      }
      // 用服务端权威响应回填（含 rejected 等）
      if (Array.isArray(body.hw_capabilities)) {
        this._hwCaps = body.hw_capabilities.map((c) => ({ ...c }));
      }
      this._hwDirty = false;
      this._renderHwPane();
      const summary = document.getElementById("discovery-hw-summary");
      if (summary) {
        summary.classList.remove("danger");
        summary.textContent = `已保存 · applied=${body.applied.length} rejected=${body.rejected.length}`;
      }
    } catch (e) {
      const summary = document.getElementById("discovery-hw-summary");
      if (summary) {
        summary.textContent = "保存失败: " + e.message;
        summary.classList.add("danger");
      }
    } finally {
      if (saveBtn) saveBtn.disabled = !this._hwDirty;
    }
  },
};


/* ------------------------------------------------------------------ *
 *  im-bridge page — WeChat iLink bot (login + 调试收发)             *
/* ------------------------------------------------------------------ *
 *  im-bridge page — WeChat iLink bot (login + 调试收发)             *
 *                                                                    *
 *  调试收发 把发送简化为"发给本机 user_id" —— 即自动用 bot 自己登录      *
 *  后的 user_id 作为收件人，验证 round-trip。不暴露输入框也避免用户       *
 *  手动输入尚未建立 context_token 的陌生 user_id 后报 NoContextError。 *
 * ------------------------------------------------------------------ */

/* ─────────────────────────────────────────────────────────────────────
 * Bootstrap: refresh-btn click + hashchange routing for system pages
 * ───────────────────────────────────────────────────────────────────── */

const SYSTEM_PAGES = new Set([
  "system-monitor", "system-logs", "base-config",
  "compute-config", "discovery", "im-bridge", "apps",
]);

// Inline copy of framework.js's currentPage() — the original lives inside
// framework.js's IIFE so it's not visible from here.
function currentPage() {
  const h = (location.hash || "").replace(/^#\/?/, "");
  return h || "apps";
}

/* Per-page loaders. Each entry is invoked on first navigation to the page
 * (and on every navigation to the page). Each function is idempotent — modules
 * guard with `initialized` flags so repeat calls are cheap.
 */
const SYSTEM_PAGE_LOADERS = {
  "system-monitor": async () => {
    const json = document.getElementById("data-system-monitor");
    if (json) json.textContent = "加载中…";
    try {
      const r = await fetch(API_PREFIX + "/system-monitor", { cache: "no-store" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      if (typeof renderSystemMonitor === "function") {
        renderSystemMonitor(await r.json());
      }
    } catch (err) {
      if (json) json.textContent = "请求失败: " + err.message;
    }
  },
  "system-logs": () => {
    if (typeof Logs !== "undefined" && Logs.init) {
      Logs.init();
      Logs.refresh();
    }
  },
  "base-config": () => {
    if (typeof Base !== "undefined" && Base.init) {
      Base.init();
      Base.load();
    }
  },
  "compute-config": () => {
    if (typeof ComputeConfigPage !== "undefined" && ComputeConfigPage.init) {
      ComputeConfigPage.init();
      ComputeConfigPage.load();
      // v0.4 修复：算力配置页 enable 加载中模型时,倒计时 / RK182X 卡
      // 内存 / toggle 状态全靠 1Hz 轮询更新 —— 不开 setInterval 的话
      // 倒计时永远停在首次 load 的快照值(典型现象:"初始化中… 约 59s"
      // 卡 59s 不动,刷新网页后才看到已加载)。startTicking 内部有
      // _tickHandle 防重复,多次调用安全。
      ComputeConfigPage.startTicking();
    }
  },
  "discovery": () => {
    if (typeof Discovery !== "undefined" && Discovery.init) {
      Discovery.init();
      Discovery.load();
    }
  },
  // PowerMenu / ConfigMenu / CoprocessorMenu are sidebar-bottom popovers
  // (always-visible buttons). They self-init on first DOMContentLoaded but
  // we also call init() here for completeness in case the user navigates
  // around before they self-bootstrap.
  "power":       () => { /* PowerMenu already auto-inited by chunk 4 module-load */ },
  "coprocessor": () => { /* CoprocessorMenu already auto-inited by chunk 6 module-load */ },
  // im-bridge 是系统配置页(应用对接 / 微信机器人 = 同一页)。原本在
  // app/apps/im_bridge/ 作为卡片加载,v0.4 整理后归到 system/ —— 单独
  // 静态文件,首次进入页面时按需加载并 init。
  // v0.4 回归:loader 必须 ensureWs(),否则 WS 不建、server broadcast
  // 找不到 subscriber,登录按钮 click 后卡"正在向微信申请二维码"。
  "im-bridge": () => {
    if (typeof ImBridge !== "undefined" && ImBridge.init) {
      ImBridge.init();
      ImBridge.ensureWs();
      return;
    }
    const s = document.createElement("script");
    s.src = "/static/system/im_bridge/app.js";
    s.defer = false;
    s.onload = () => {
      if (typeof ImBridge !== "undefined" && ImBridge.init) {
        ImBridge.init();
        ImBridge.ensureWs();
      }
    };
    document.head.appendChild(s);
  },
  // apps is the home grid; framework.js renders it on boot.
};

async function loadSystemPageData(name) {
  const loader = SYSTEM_PAGE_LOADERS[name];
  if (!loader) return;
  try {
    await loader();
  } catch (err) {
    console.error("[system.js]", name, "load failed:", err);
  }
}

window.addEventListener("hashchange", () => {
  const name = currentPage();
  // v0.4 修复:离开算力配置页时关掉 1Hz 轮询 —— 否则 setInterval 持续
  // 每秒打 /api/compute,即便页面已经 hidden。loader 内部 startTicking
  // 的 _tickHandle 防重复,这里 stopTicking 必须放 hashchange 全局,
  // 因为框架 ROUTER.showPage (framework.js) 不会通知本页资源清理。
  if (name !== "compute-config"
      && typeof ComputeConfigPage !== "undefined"
      && ComputeConfigPage.stopTicking) {
    ComputeConfigPage.stopTicking();
  }
  if (SYSTEM_PAGES.has(name)) {
    loadSystemPageData(name);
  }
});

if (SYSTEM_PAGES.has(currentPage())) {
  loadSystemPageData(currentPage());
}

if (typeof fetchVersion === "function") fetchVersion();

// Sidebar 底栏 popover 互相排他(TTS 卡片需要引用)—— TTS 在 defer 加载后
// 找到 ``window.SystemMenus`` 即把三菜单的 .open() wrap 上 "打开前先关别人"。
window.SystemMenus = { PowerMenu, ConfigMenu, CoprocessorMenu };

// 「模型下载」弹框（app/static/core/model-download-modal.js）提交完下载
// 请求后要立刻拉一次快照，让卡片进入进度态 —— 它通过 window 回调这里。
window.ComputeConfigPage = ComputeConfigPage;

})();
