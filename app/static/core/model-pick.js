/* 共享本机/局域网算力模型选择器（单选 loadModelPick + 多选 loadInstancePickMulti）。 */
(function () {
  "use strict";

  const API_PREFIX = "/api";
  const LOCAL_SRC = new Set(["spawned", "adopted_local"]);
  const REFRESH_MS = 4000;

  // 注册活跃的选择器，供后台轻量轮询刷新（远端板新起/停模型时无需刷新整页）
  const _watchSelects = new Map(); // selId -> { capability, storageKey, opts }
  const _watchMultis = new Map();  // containerId -> { capability, storageKey }
  let _watchTimer = null;

  function _ensureWatcher() {
    if (_watchTimer !== null) return;
    _watchTimer = setInterval(() => {
      if (typeof document === "undefined" || document.hidden) return;
      for (const [selId, entry] of _watchSelects.entries()) {
        const el = document.getElementById(selId);
        if (!el || el.offsetParent === null) continue;
        if (document.activeElement === el) continue;
        loadModelPick(selId, entry.capability, entry.storageKey, entry.opts);
      }
      for (const [cid, entry] of _watchMultis.entries()) {
        const el = document.getElementById(cid);
        if (!el || el.offsetParent === null) continue;
        loadInstancePickMulti(cid, entry.capability, entry.storageKey);
      }
    }, REFRESH_MS);
  }

  function _capQuery(capability) {
    const caps = Array.isArray(capability) ? capability : [capability];
    return caps
      .filter((c) => typeof c === "string" && c)
      .map((c) => "capability=" + encodeURIComponent(c))
      .join("&");
  }

  function _isLocalInst(inst) {
    if (!inst) return true;
    if (typeof inst.is_remote === "boolean") return !inst.is_remote;
    return LOCAL_SRC.has(inst.source);
  }

  function _formatNpu(inst) {
    const idx = inst && typeof inst.npu_index === "number" ? inst.npu_index : -99;
    const rep = Number((inst && inst.replica) || 0);
    if (idx === -1) return "RK3588";
    if (idx >= 0) return rep > 0 ? `NPU${idx}#${rep + 1}` : `NPU${idx}`;
    return "NPU?";
  }

  function _formatBusyText(inst) {
    const busy = Math.max(0, Math.min(100, Number((inst && inst.busy_pct) || 0)));
    const inflight = Number((inst && inst.in_flight) || 0);
    const q = Number((inst && inst.queue_depth) || 0);
    if (q > 0) return `繁忙度 ${busy}%（排队 ${q}）`;
    if (inflight > 0) return `繁忙度 ${busy}%（推理中）`;
    return `繁忙度 ${busy}%`;
  }

  function _busyLevel(inst) {
    const busy = Math.max(0, Math.min(100, Number((inst && inst.busy_pct) || 0)));
    if (busy >= 75) return "is-high";
    if (busy >= 35) return "is-mid";
    return "is-low";
  }

  function _formatOptionText(inst, includeBusy = true) {
    const local = _isLocalInst(inst);
    const label = inst.label || inst.model_id || "未知模型";
    const npuText = _formatNpu(inst);
    const busySuffix = includeBusy ? ` · ${_formatBusyText(inst)}` : "";
    if (local) {
      return `[本机] ${label} · ${npuText}${busySuffix}`;
    }
    const host = inst.device_name && inst.peer_ip
      ? `${inst.device_name}@${inst.peer_ip}`
      : (inst.device_name || inst.peer_ip || inst.node_id || "远端");
    return `[远端 ${host}] ${label} · ${npuText}${busySuffix}`;
  }

  function _notifyPickChanged() {
    try {
      window.dispatchEvent(new CustomEvent("wdn:model-pick-change"));
    } catch (_) { /* ignore */ }
  }

  function _instTargetId(inst) {
    if (inst && typeof inst.target_id === "string" && inst.target_id) {
      return inst.target_id;
    }
    const mid = (inst && inst.model_id) || "";
    const npu = (inst && typeof inst.npu_index === "number") ? inst.npu_index : -1;
    const rep = Number((inst && inst.replica) || 0);
    if (_isLocalInst(inst)) {
      return `local::${mid}::${npu}::${rep}`;
    }
    return `peer::${(inst && inst.node_id) || ""}::${mid}::${npu}::${rep}`;
  }

  function _instListSig(insts) {
    return insts.map((i) => [
      _instTargetId(i),
      i.label || "",
      i.device_name || "",
      i.peer_ip || "",
      i.npu_index,
      i.replica || 0,
    ].join("|")).join(";;");
  }

  async function _fetchInstances(capability) {
    const q = _capQuery(capability);
    if (!q) return [];
    try {
      const r = await fetch(`${API_PREFIX}/compute/instances-by-capability?${q}`, {
        cache: "no-store",
      });
      if (!r.ok) return [];
      const data = await r.json();
      return Array.isArray(data.instances) ? data.instances : [];
    } catch (_) {
      return [];
    }
  }

  async function loadModelPick(selId, capability, storageKey, opts) {
    const sel = document.getElementById(selId);
    if (!sel) return [];
    const options = opts || {};
    _watchSelects.set(selId, { capability, storageKey, opts: options });
    _ensureWatcher();

    const insts = await _fetchInstances(capability);
    const sig = _instListSig(insts);
    const prevValue = sel.value || "";

    // 列表实例集合没变化且已初始化过：仅原地刷新繁忙度文案（不重建 option，避免下拉弹回）
    if (sel.dataset.mpSig === sig && sel.options.length > 0) {
      sel.disabled = insts.length === 0;
      const byTid = new Map(insts.map((i) => [_instTargetId(i), i]));
      for (const opt of Array.from(sel.options)) {
        if (!opt.value) continue;
        const inst = byTid.get(opt.value);
        if (!inst) continue;
        const nextText = _formatOptionText(inst, true);
        if (opt.textContent !== nextText) opt.textContent = nextText;
        opt.dataset.busyPct = String(Number(inst.busy_pct) || 0);
      }
      return insts;
    }
    sel.dataset.mpSig = sig;

    let savedVal = "";
    try {
      savedVal = window.localStorage?.getItem(storageKey) || "";
    } catch (_) { /* localStorage may be blocked */ }

    sel.innerHTML = "";
    const autoOpt = document.createElement("option");
    autoOpt.value = "";
    autoOpt.textContent = insts.length === 0
      ? "自动 (暂无可用模型，请先在算力配置中启用)"
      : "自动 (本机优先，无则用远端)";
    sel.appendChild(autoOpt);

    for (const inst of insts) {
      const opt = document.createElement("option");
      const tid = _instTargetId(inst);
      opt.value = tid;
      opt.textContent = _formatOptionText(inst);
      opt.dataset.targetId = tid;
      opt.dataset.modelId = inst.model_id || "";
      opt.dataset.nodeId = inst.node_id || "";
      opt.dataset.npuIndex = String(inst.npu_index ?? -1);
      opt.dataset.replica = String(inst.replica || 0);
      opt.dataset.isRemote = _isLocalInst(inst) ? "0" : "1";
      opt.dataset.deviceName = inst.device_name || "";
      opt.dataset.peerIp = inst.peer_ip || "";
      opt.dataset.busyPct = String(Number(inst.busy_pct) || 0);
      sel.appendChild(opt);
    }

    const optValues = Array.from(sel.options).map((o) => o.value);
    const matchSaved = (val) => {
      if (!val) return "";
      if (optValues.includes(val)) return val;
      // 兼容老版本 localStorage 里保存的裸 model_id
      const found = Array.from(sel.options).find(
        (o) => o.dataset && o.dataset.modelId === val
      );
      return found ? found.value : "";
    };

    let chosen = matchSaved(prevValue) || matchSaved(savedVal);
    if (!chosen && options.defaultFirst && insts.length > 0) {
      chosen = _instTargetId(insts[0]);
    }
    sel.value = chosen || "";
    sel.disabled = insts.length === 0;

    sel.onchange = () => {
      try {
        if (storageKey) window.localStorage?.setItem(storageKey, sel.value || "");
      } catch (_) { /* best-effort */ }
      if (typeof options.onChange === "function") {
        try { options.onChange(sel.value || "", sel); } catch (_) {}
      }
      _notifyPickChanged();
    };

    if (typeof options.onLoaded === "function") {
      try { options.onLoaded(insts, sel.value || "", sel); } catch (_) {}
    }
    _notifyPickChanged();
    return insts;
  }

  function getModelPickTarget(selId) {
    const sel = document.getElementById(selId);
    if (!sel) return null;
    const v = (sel.value || "").trim();
    return v || null;
  }

  window.loadModelPick = loadModelPick;
  window.getModelPickTarget = getModelPickTarget;

  /* 多选算力实例列表（本机 + 局域网跨板并行） */
  function _savedList(storageKey) {
    try {
      const raw = window.localStorage?.getItem(storageKey);
      const v = raw ? JSON.parse(raw) : null;
      return Array.isArray(v) ? v.filter((x) => typeof x === "string") : null;
    } catch (_) {
      return null;
    }
  }

  function _parseLegacyOrTarget(cb) {
    const tid = (cb.dataset && cb.dataset.targetId) || cb.value || "";
    const mid = (cb.dataset && cb.dataset.modelId) || "";
    const npuRaw = cb.dataset ? parseInt(cb.dataset.npuIndex, 10) : NaN;
    const repRaw = cb.dataset ? parseInt(cb.dataset.replica, 10) : 0;
    const isRemote = cb.dataset && cb.dataset.isRemote === "1";
    const nodeId = (cb.dataset && cb.dataset.nodeId) || "";
    const deviceName = (cb.dataset && cb.dataset.deviceName) || "";
    const peerIp = (cb.dataset && cb.dataset.peerIp) || "";
    return {
      target_id: tid,
      model_id: mid,
      npu_index: Number.isFinite(npuRaw) ? npuRaw : -1,
      replica: Number.isFinite(repRaw) ? repRaw : 0,
      node_id: nodeId,
      source: isRemote ? "cluster_peer" : "spawned",
      is_remote: !!isRemote,
      device_name: deviceName,
      peer_ip: peerIp,
    };
  }

  async function loadInstancePickMulti(containerId, capability, storageKey) {
    const box = document.getElementById(containerId);
    if (!box) return [];
    _watchMultis.set(containerId, { capability, storageKey });
    _ensureWatcher();

    const insts = await _fetchInstances(capability);
    const uniq = new Map();
    for (const i of insts) uniq.set(_instTargetId(i), i);
    const rows = Array.from(uniq.values());

    const sig = _instListSig(rows);
    if (box.dataset.mpSig === sig && box.children.length > 0) {
      const byTid = new Map(rows.map((i) => [_instTargetId(i), i]));
      for (const row of Array.from(box.querySelectorAll(".vtd-inst-row"))) {
        const cb = row.querySelector('input[type="checkbox"]');
        const badge = row.querySelector(".vtd-inst-busy");
        if (!cb || !badge) continue;
        const inst = byTid.get(cb.value);
        if (!inst) continue;
        const nextTxt = _formatBusyText(inst);
        const nextCls = `vtd-inst-busy ${_busyLevel(inst)}`;
        if (badge.textContent !== nextTxt) badge.textContent = nextTxt;
        if (badge.className !== nextCls) badge.className = nextCls;
      }
      return rows;
    }

    // 保留刷新前用户当前勾选状态
    const liveChecked = new Set(
      Array.from(box.querySelectorAll('input[type="checkbox"]:checked'))
        .map((cb) => cb.value)
    );
    box.dataset.mpSig = sig;
    box.innerHTML = "";

    const allKeys = new Set(rows.map((i) => _instTargetId(i)));
    const localKeys = new Set(
      rows.filter((i) => _isLocalInst(i)).map((i) => _instTargetId(i))
    );

    let saved = liveChecked.size > 0
      ? Array.from(liveChecked).filter((k) => allKeys.has(k))
      : _savedList(storageKey);
    if (saved) {
      // 兼容老格式 "model_id|npu|spawned" -> 尝试映射到新 target_id
      const normalized = [];
      for (const k of saved) {
        if (allKeys.has(k)) {
          normalized.push(k);
        } else if (k.includes("|")) {
          const [mid, npu] = k.split("|");
          const mapped = `local::${mid}::${npu}::0`;
          if (allKeys.has(mapped)) normalized.push(mapped);
        }
      }
      saved = normalized.length > 0 ? normalized : null;
    }

    // 默认勾选策略：
    //   - 有历史勾选且仍在线 → 沿用历史勾选
    //   - 无历史勾选 + 有本机实例 → 默认勾本机实例（远端随时可勾）
    //   - 无历史勾选 + 仅远端实例 → 默认勾第一个远端实例，点启动即可用
    let defaultSelected = new Set();
    if (saved) {
      defaultSelected = new Set(saved);
    } else if (localKeys.size > 0) {
      defaultSelected = new Set(localKeys);
    } else if (rows.length > 0) {
      defaultSelected.add(_instTargetId(rows[0]));
    }

    for (const inst of rows) {
      const tid = _instTargetId(inst);
      const local = _isLocalInst(inst);
      const row = document.createElement("label");
      row.className = "vtd-inst-row" + (local ? " is-local" : " is-remote-ready");
      row.title = local
        ? "本机运行的模型实例"
        : `局域网远端设备 ${inst.device_name || ""}@${inst.peer_ip || ""}（HTTPS 跨板推理）`;

      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = tid;
      cb.checked = defaultSelected.has(tid);
      cb.dataset.targetId = tid;
      cb.dataset.modelId = inst.model_id || "";
      cb.dataset.npuIndex = String(inst.npu_index ?? -1);
      cb.dataset.replica = String(inst.replica || 0);
      cb.dataset.nodeId = inst.node_id || "";
      cb.dataset.isRemote = local ? "0" : "1";
      cb.dataset.deviceName = inst.device_name || "";
      cb.dataset.peerIp = inst.peer_ip || "";

      const txt = document.createElement("span");
      txt.className = "vtd-inst-label";
      txt.textContent = _formatOptionText(inst, false);

      const busyBadge = document.createElement("span");
      busyBadge.className = `vtd-inst-busy ${_busyLevel(inst)}`;
      busyBadge.textContent = _formatBusyText(inst);

      row.appendChild(cb);
      row.appendChild(txt);
      row.appendChild(busyBadge);
      box.appendChild(row);

      cb.addEventListener("change", () => {
        try {
          if (storageKey) {
            window.localStorage?.setItem(
              storageKey,
              JSON.stringify(getSelectedInstances(containerId).map((x) => x.target_id))
            );
          }
        } catch (_) { /* best-effort */ }
        _notifyPickChanged();
      });
    }

    if (rows.length === 0) {
      const empty = document.createElement("div");
      empty.className = "vtd-inst-empty";
      empty.textContent = "本机与局域网均无可用实例 —— 请先在「算力配置」页启用对应模型。";
      box.appendChild(empty);
    }
    _notifyPickChanged();
    return rows;
  }

  function getSelectedInstances(containerId) {
    const box = document.getElementById(containerId);
    if (!box) return [];
    return Array.from(box.querySelectorAll('input[type="checkbox"]'))
      .filter((cb) => cb.checked && !cb.disabled)
      .map(_parseLegacyOrTarget);
  }

  /* ------------------------------------------------------------------
   * MultiCard —— 多卡 / 跨板并行推理的前端助手（vtd / vtl / vdp 共用）。
   */
  function activeChannels(vlm) {
    vlm = vlm || {};
    if (Array.isArray(vlm.inflight_channels) && vlm.inflight_channels.length) {
      return vlm.inflight_channels;
    }
    return typeof vlm.current === "number" ? [vlm.current] : [];
  }

  function selectedModels(containerId) {
    const models = (window.getSelectedInstances?.(containerId) || [])
      .map((m) => ({
        target_id: m.target_id,
        model_id: m.model_id,
        npu_index: m.npu_index,
        replica: m.replica || 0,
        node_id: m.is_remote ? m.node_id : null,
      }));
    return models.length ? models : null;
  }

  function isMultiCard(snap, containerId) {
    const n = snap?.slot_count;
    if (typeof n === "number" && n > 0) return n > 1;
    return (window.getSelectedInstances?.(containerId) || []).length > 1;
  }

  function npuBadge(ev, snap, containerId) {
    const isRem = !!(ev && (ev.is_remote || ev.node_id));
    if (!isMultiCard(snap, containerId) && !isRem) return null;
    const el = document.createElement("span");
    el.className = "vd-event-npu" + (isRem ? " is-remote" : "");
    const npuTxt = (typeof ev.npu_index === "number" && ev.npu_index >= 0)
      ? "NPU" + ev.npu_index : "NPU?";
    if (isRem) {
      const host = ev.device_name || ev.peer_ip || "远端";
      el.textContent = `${host}·${npuTxt}`;
    } else {
      el.textContent = npuTxt;
    }
    return el;
  }

  function getActiveModelPickTargetsForPage(pageEl) {
    if (!pageEl) return [];
    const targets = new Set();

    // 1. Registered single-select pickers inside this page
    for (const selId of _watchSelects.keys()) {
      const sel = document.getElementById(selId);
      if (!sel || !pageEl.contains(sel) || sel.disabled) continue;
      const val = (sel.value || "").trim();
      if (val) {
        targets.add(val);
        continue;
      }
      // 「自动」：解析当前实际生效的首个运行中目标实例（本机优先，无则首个远端）
      const realOpts = Array.from(sel.options || []).filter((o) => o.value);
      if (!realOpts.length) continue;
      // 语音生成 / 图文内容审查页同时有顶部模型下拉，按当前选定模型族优先匹配
      if (selId === "tts-infer-model-pick" || selId === "cr-infer-model-pick") {
        const topSel = pageEl.querySelector(
          selId === "tts-infer-model-pick" ? "#tts-model" : "#cr-model-select"
        );
        const topMid = (topSel && topSel.value) ? topSel.value.trim() : "";
        const matched = topMid
          ? realOpts.find((o) => o.dataset && o.dataset.modelId === topMid)
          : null;
        targets.add((matched || realOpts[0]).value);
      } else {
        targets.add(realOpts[0].value);
      }
    }

    // 2. Registered multi-select instance pickers inside this page
    for (const cid of _watchMultis.keys()) {
      const box = document.getElementById(cid);
      if (!box || !pageEl.contains(box)) continue;
      for (const item of getSelectedInstances(cid)) {
        if (item && item.target_id) targets.add(item.target_id);
      }
    }

    return Array.from(targets);
  }

  window.loadInstancePickMulti = loadInstancePickMulti;
  window.getSelectedInstances = getSelectedInstances;
  window.getActiveModelPickTargetsForPage = getActiveModelPickTargetsForPage;
  window.MultiCard = { activeChannels, selectedModels, isMultiCard, npuBadge };
})();
