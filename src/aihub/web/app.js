(() => {
  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";

  const GPU_VRAM_GIB = { T4: 15.0, L4: 22.5, G4: 24.0, A100: 40.0, H100: 80.0 };

  const GPU_BEST_MODEL = {
    T4: "qwen3.5:9b",
    L4: "qwen3.8:27b",
    G4: "qwen3.8:27b",
    A100: "qwen3-coder:30b",
    H100: "gpt-oss:120b",
  };

  const viewKey = crypto.randomUUID();
  let overview = null;
  let activeWorkspace = "";
  let allowProtectedWs = false;
  let projectFiles = [];
  let currentOpenFile = "";
  let currentThreadId = null;

  async function api(path, method = "GET", body = null) {
    const headers = { "X-Studio-View":viewKey, Accept: "application/json" };
    if (method !== "GET") {
      headers["Content-Type"] = "application/json";
      headers["X-CSRF-Token"] = csrfToken;
    }
    const resp = await fetch(path, {
      method,
      headers,
      credentials: "same-origin",
      body: body ? JSON.stringify(body) : null,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const err = new Error(data.error || data.message || data.detail || `Erro HTTP ${resp.status}`);
      err.payload = data;
      throw err;
    }
    return data;
  }

  let toastTimer = null;
  function notify(msg, isError = false) {
    const el = document.getElementById("toast-banner");
    el.textContent = msg;
    el.style.borderColor = isError ? "#ef4444" : "#38bdf8";
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), isError ? 14000 : 6000);
  }

  function escapeHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function fmtClock(sec) {
    if (sec === null || sec === undefined || sec < 0) return "—";
    const s = Math.max(0, Math.round(sec));
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return `${String(m).padStart(2, "0")}m ${String(rem).padStart(2, "0")}s`;
  }

  let progressPollTimer = null;

  function renderConnectionBannerAndProgress(sess, budget, prog) {
    const dot = document.getElementById("conn-dot");
    const sub = document.getElementById("conn-subtitle");
    const btnConn = document.getElementById("btn-connect-colab");
    const btnSwitch = document.getElementById("btn-switch-model");
    const btnDisc = document.getElementById("btn-disconnect-colab");
    const engBadge = document.getElementById("lbl-active-engine");
    const banner = document.getElementById("connection-banner");
    const bannerIcon = document.getElementById("connection-banner-icon");
    const bannerTxt = document.getElementById("connection-banner-text");
    const progCard = document.getElementById("live-progress-card");

    const pState = prog?.state || "idle";
    const confirmDrive = document.getElementById("btn-drive-confirm");
    confirmDrive.classList.toggle("hidden", !prog?.drive_pending);
    const failed = prog?.drive_failed;
    for (const id of ["btn-drive-open", "btn-drive-copy"])
      document.getElementById(id).classList.toggle("hidden", !(prog?.drive_pending && prog.drive_link_ready));
    document.getElementById("drive-help").classList.toggle("hidden", !prog?.drive_pending);
    for (const id of ["btn-drive-retry", "btn-drive-skip"]) {
      const button = document.getElementById(id);
      button.classList.toggle("hidden", !failed);
      button.dataset.attempt = failed?.attempt || "";
    }
    if (prog?.drive_pending && confirmDrive.dataset.attempt !== prog.drive_pending) {
      confirmDrive.dataset.attempt = prog.drive_pending;
      confirmDrive.disabled = false;
    }

    if (pState === "connecting" || pState === "switching_model") {
      dot.classList.remove("online");
      btnConn.disabled = true;
      btnSwitch.disabled = true;
      progCard.classList.remove("hidden");

      const view = SltShared.connection(prog), pct = view.headline;
      banner.className = "conn-banner conn-banner-connecting";
      bannerIcon.textContent = "🔵";
      bannerTxt.innerHTML = `<strong>${pState === "switching_model" ? "TROCANDO MODELO NA GPU COLAB" : "CONECTANDO À MÁQUINA DO GOOGLE COLAB"} (${pct})</strong> — ${escapeHtml(prog.detail || "Preparando ambiente...")}`;
      engBadge.textContent = `⏳ ${pct}`;
      engBadge.className = "pill pill-info";

      document.getElementById("prog-title").textContent =
        pState === "switching_model"
          ? `🔄 Carregando modelo ${prog.model_id || ""} na GPU Colab...`
          : `🔵 Conectando à GPU ${prog.detected_gpu || prog.requested_gpu || "Colab"} + ${prog.model_id || ""}`;
      document.getElementById("prog-detail").textContent = prog.detail || "";
      document.getElementById("prog-pct").textContent = pct;
      const fill = document.getElementById("prog-fill");
      fill.classList.toggle("waiting", view.percent === null);
      fill.style.width = view.percent === null ? "100%" : `${view.percent}%`;
      document.getElementById("prog-elapsed").textContent = `⏱️ Decorrido: ${fmtClock(prog.elapsed_seconds || 0)}`;
      document.getElementById("prog-eta").textContent = "⏳ " + view.eta;
      document.getElementById("prog-signal").textContent = [view.signal, view.machine].filter(Boolean).join(" · ");

      if (prog.bytes_total && prog.bytes_total > 0) {
        const gb = n => (n / (1024 ** 3)).toLocaleString("pt-BR", {minimumFractionDigits:2, maximumFractionDigits:2});
        const share = Math.min(100, 100 * (prog.bytes_done || 0) / prog.bytes_total)
          .toLocaleString("pt-BR", {minimumFractionDigits:1, maximumFractionDigits:1});
        const phase = {download:"Hugging Face", drive_restore:"Drive → VM", drive_save:"VM → Drive"}[prog.download_phase] || "Download";
        document.getElementById("prog-bytes").textContent = `📦 ${phase}: ${gb(prog.bytes_done || 0)} / ${gb(prog.bytes_total)} GB (${share}%)`;
        document.getElementById("prog-speed").textContent = `🚀 Velocidade: ${Number(prog.speed_mbps || 0).toLocaleString("pt-BR", {maximumFractionDigits:1})} MB/s`;
      } else {
        document.getElementById("prog-bytes").textContent = `📦 Etapa: ${prog.stage || "preparação"}`;
        document.getElementById("prog-speed").textContent = prog.detected_gpu ? `🖥️ GPU: ${prog.detected_gpu}` : "";
      }

      const stepsBox = document.getElementById("prog-steps");
      stepsBox.innerHTML = (prog.steps || [])
        .map(st => {
          const icon = st.status === "done" ? "✅" : (st.status === "active" ? "🔄" : (st.status === "error" ? "❌" : "⬜"));
          const cls = `pstep-${st.status || "pending"}`;
          return `<div class="${cls}">${icon} ${escapeHtml(st.label)}</div>`;
        })
        .join("");
      return;
    }

    progCard.classList.add("hidden");
    btnConn.disabled = false;
    btnSwitch.disabled = false;

    if (sess && sess.status === "active") {
      btnSwitch.disabled = !!selectedMedia() && sess.model_id === el("sel-model").value;
      dot.classList.add("online");
      const gpuName = sess.detected_gpu || sess.requested_gpu || "GPU Colab";
      const vramTxt = sess.vram_free_mib ? ` (${(sess.vram_free_mib / 1024).toFixed(1)} GiB VRAM livres)` : "";
      const rateTxt = budget?.observed_rate_ccu_per_hour ? `${Number(budget.observed_rate_ccu_per_hour).toFixed(2)} CCU/h` : "ativa";

      sub.textContent = `CONECTADO: ${gpuName} · Modelo ${sess.model_id} · ${rateTxt}`;
      btnConn.classList.add("hidden");
      btnSwitch.classList.remove("hidden");
      btnDisc.classList.remove("hidden");
      engBadge.textContent = `🟢 CONECTADO · ${sess.model_id} (${gpuName})`;
      engBadge.className = "pill pill-ok";

      banner.className = "conn-banner conn-banner-on";
      bannerIcon.textContent = "🟢";
      bannerTxt.innerHTML = `<strong>CONECTADO À MÁQUINA DO GOOGLE COLAB</strong> — Placa: <strong>${escapeHtml(gpuName)}</strong>${escapeHtml(vramTxt)} · Modelo pronto: <code>${escapeHtml(sess.model_id)}</code> · Transporte: <code>${escapeHtml(sess.transport)}</code> · Consumo: <strong>${escapeHtml(rateTxt)}</strong> (Sessão: <code>${escapeHtml(sess.session_name)}</code>)`;
    } else {
      dot.classList.remove("online");
      sub.textContent = `Desconectado · Saldo utilizável ${Number(budget?.usable_balance_ccu || 0).toFixed(2)} CCU`;
      btnConn.classList.remove("hidden");
      btnSwitch.classList.add("hidden");
      btnDisc.classList.add("hidden");
      engBadge.textContent = "⚪ Colab Desconectado";
      engBadge.className = "pill pill-neutral";

      if (pState === "failed") {
        banner.className = "conn-banner conn-banner-err";
        bannerIcon.textContent = "⚠️";
        bannerTxt.innerHTML = `<strong>SEM CONEXÃO COM O COLAB</strong> — Última tentativa falhou: ${escapeHtml(prog.detail || "verifique GPU/cota")}`;
      } else {
        banner.className = "conn-banner conn-banner-off";
        bannerIcon.textContent = "⚪";
        bannerTxt.innerHTML = `<strong>DESCONECTADO DO GOOGLE COLAB</strong> — Escolha GPU e modelo para iniciar uma sessão supervisionada.`;
      }
    }
  }

  document.getElementById("btn-drive-confirm").onclick = async e => {
    const button = e.currentTarget;
    button.disabled = true;
    try {
      await api("/api/session/drive-confirm?attempt=" + encodeURIComponent(button.dataset.attempt), "POST", {});
    } catch (err) {
      button.disabled = false;
      notify(err.message, true);
    }
  };

  document.getElementById("btn-drive-open").onclick = async () => {
    try {
      await api("/api/session/drive-open?attempt=" + encodeURIComponent(document.getElementById("btn-drive-confirm").dataset.attempt), "POST", {});
    } catch (err) { notify(err.message, true); }
  };
  document.getElementById("btn-drive-copy").onclick = async () => {
    try {
      const res = await api("/api/session/drive-link?attempt=" + encodeURIComponent(document.getElementById("btn-drive-confirm").dataset.attempt), "POST", {});
      await navigator.clipboard.writeText(res.url);
      notify("Link copiado. Cole numa janela com a conta do Colab.");
    } catch (err) { notify(err.message, true); }
  };
  for (const [id, choice] of [["btn-drive-retry", "retry"], ["btn-drive-skip", "skip"]]) {
    document.getElementById(id).onclick = async e => {
      try {
        await api("/api/session/drive-decision?attempt=" + encodeURIComponent(e.currentTarget.dataset.attempt) + "&choice=" + choice, "POST", {});
      } catch (err) { notify(err.message, true); }
    };
  }

  function startProgressPolling() {
    if (progressPollTimer) clearInterval(progressPollTimer);
    progressPollTimer = setInterval(async () => {
      try {
        const prog = await api("/api/session/progress");
        renderConnectionBannerAndProgress(overview?.active_session, overview?.budget, prog);

        if (prog.state === "connected") {
          clearInterval(progressPollTimer);
          progressPollTimer = null;
          await loadOverview();
          await loadIntegrations();
          notify(`🟢 Máquina Google Colab CONECTADA com sucesso: ${prog.detected_gpu} (${prog.model_id})!`);
        } else if (prog.state === "failed" || prog.state === "cancelled") {
          clearInterval(progressPollTimer);
          progressPollTimer = null;
          await loadOverview();
          const lastRes = prog.last_result || {};
          if (prog.state === "failed" && lastRes.suggested_alternatives && lastRes.suggested_alternatives.length > 0) {
            showFallbackModal(lastRes.error || prog.detail, lastRes.suggested_alternatives);
          } else if (prog.state === "failed") {
            notify(`Falha na conexão: ${prog.detail}`, true);
          }
        }
      } catch {}
    }, 850);
  }

  function formatDiffHtml(diffText) {
    if (!diffText) return '<span class="small-note">Nenhuma alteração pendente no Git.</span>';
    return diffText
      .split("\n")
      .map(line => {
        const esc = escapeHtml(line);
        if (line.startsWith("+") && !line.startsWith("+++")) return `<span class="diff-add">${esc}</span>`;
        if (line.startsWith("-") && !line.startsWith("---")) return `<span class="diff-del">${esc}</span>`;
        if (line.startsWith("@@") || line.startsWith("diff ")) return `<span class="diff-hdr">${esc}</span>`;
        return `${esc}\n`;
      })
      .join("");
  }

  function formatMarkdownLite(text) {
    let html = escapeHtml(text);
    html = html.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_m, _lang, code) => `<pre>${code}</pre>`);
    html = html.replace(/`([^`\n]+)`/g, "<code>$1</code>");
    html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    return html;
  }

  // --- Navegação de Abas ---
  document.querySelectorAll(".side-tab").forEach(btn => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".side-tab").forEach(b => b.classList.remove("active"));
      document.querySelectorAll(".side-pane").forEach(p => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(btn.dataset.tab).classList.add("active");
    });
  });

  document.querySelectorAll(".insp-tab").forEach(btn => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".insp-tab").forEach(b => b.classList.remove("active"));
      document.querySelectorAll(".insp-pane").forEach(p => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(btn.dataset.itab).classList.add("active");
    });
  });

  document.getElementById("btn-toggle-inspector").addEventListener("click", () => {
    document.querySelector(".studio-body").classList.toggle("no-inspector");
    document.getElementById("inspector-pane").classList.toggle("hidden");
  });

  // --- Compatibilidade GPU x Modelo & Estimativa Instantânea ---
  const useDrive = id => !!overview?.media?.some(m => m.id === id) && !!overview.model_settings?.[id]?.drive_cache;
  const selectedModel = () => selectedMedia() || overview?.models?.find(m => m.id === el("sel-model").value);
  const selectedMedia = () => overview?.media?.find(m => m.id === el("sel-model").value);
  const originalPlaceholder = document.getElementById("inp-chat").placeholder;
  function populateModelsForGpu() {
    if (!overview) return;
    const gpu = document.getElementById("sel-gpu").value;
    const vramAvail = GPU_VRAM_GIB[gpu] || 15.0;
    const selModel = document.getElementById("sel-model");
    const currentVal = selModel.value;

    // L4 só tem shape único no Colab; desabilita High-RAM desnecessário em L4
    if (gpu === "L4") {
      document.getElementById("sel-shape").value = "standard";
    }

    selModel.replaceChildren();
    for (const group of studioCatalog(overview, vramAvail)) {
      const node = document.createElement("optgroup");
      node.label = group.label;
      for (const item of group.items) node.append(new Option(item.label,item.id));
      selModel.append(node);
    }
    selModel.value = [currentVal,overview.active_session?.model_id,GPU_BEST_MODEL[gpu]]
      .find(id => Array.from(selModel.options).some(o => o.value === id)) || selModel.options[0]?.value;
    updateCompatibilityHint();
  }

  // Lista de modelos com o que cada um lê. O <select> escondido continua sendo o valor oficial.
  const modelById = id => [...(overview?.media || []), ...(overview?.models || [])].find(m => m.id === id);
  function drawModelButton() {
    const m = selectedModel(), button = el("model-button");
    button.replaceChildren();
    const name = document.createElement("span"), icons = document.createElement("span");
    name.className = "model-name";
    name.textContent = m ? m.name || m.display_name || m.id : "Escolha um modelo";
    icons.className = "model-icons";
    icons.textContent = m ? SltShared.icons(m) : "";
    button.append(name, icons);
    button.title = m ? SltShared.reads(m).list.map(r => r.icon + " " + r.text).join("\n") : "";
  }
  function drawModelInfo(m) {
    const box = el("model-info");
    box.replaceChildren();
    if (!m) return;
    const title = document.createElement("strong");
    title.textContent = m.name || m.display_name || m.id;
    box.append(title);
    for (const r of SltShared.reads(m).list) {
      const row = document.createElement("div");
      row.className = "read-row" + (r.on ? "" : " off");
      row.textContent = r.icon + " " + r.name + ": " + r.text;
      box.append(row);
    }
    const table = document.createElement("dl");
    for (const [k, v] of SltShared.details(m)) {
      const dt = document.createElement("dt"), dd = document.createElement("dd");
      dt.textContent = k;
      dd.textContent = v;
      table.append(dt, dd);
    }
    box.append(table);
    if (m.note) box.append(Object.assign(document.createElement("small"), {textContent: m.note}));
  }
  function closeModels(focus = false) {
    el("model-popup").hidden = true;
    el("model-button").setAttribute("aria-expanded", "false");
    if (focus) el("model-button").focus();
  }
  function openModels() {
    if (!overview) return;
    const list = el("model-list"), select = el("sel-model"), vram = GPU_VRAM_GIB[el("sel-gpu").value] || 15;
    list.replaceChildren();
    for (const group of select.querySelectorAll("optgroup")) {
      list.append(Object.assign(document.createElement("div"), {className: "model-group", textContent: group.label}));
      for (const option of group.children) {
        const m = modelById(option.value), row = document.createElement("button");
        if (!m) continue;
        row.type = "button";
        row.className = "model-row";
        row.dataset.id = m.id;
        row.setAttribute("role", "option");
        row.setAttribute("aria-selected", String(m.id === select.value));
        const name = document.createElement("span"), icons = document.createElement("span"), size = document.createElement("small");
        name.className = "model-name";
        name.textContent = (m.name || m.display_name || m.id) + (m.adult ? " · uncensored" : "");
        icons.className = "model-icons";
        for (const r of SltShared.reads(m).list) {
          if (r.on) icons.append(Object.assign(document.createElement("span"), {textContent: r.icon, title: r.text}));
        }
        const fits = m.min_free_vram_gib <= vram;
        size.className = fits ? "" : "warn";
        size.textContent = (fits ? "" : "⚠ ") + m.min_free_vram_gib + " GiB";
        row.append(name, icons, size);
        row.onmouseenter = row.onfocus = () => drawModelInfo(m);
        row.onclick = () => {
          closeModels(true);
          if (select.value === m.id) return;
          select.value = m.id;
          select.dispatchEvent(new Event("change"));
        };
        list.append(row);
      }
    }
    const box = el("model-button").getBoundingClientRect(), popup = el("model-popup");
    popup.hidden = false;
    popup.style.top = box.bottom + 6 + "px";
    popup.style.left = Math.max(8, Math.min(box.left, innerWidth - popup.offsetWidth - 8)) + "px";
    el("model-button").setAttribute("aria-expanded", "true");
    drawModelInfo(selectedModel());
    (list.querySelector('[aria-selected="true"]') || list.querySelector(".model-row"))?.focus();
  }
  document.getElementById("model-button").onclick = () => el("model-popup").hidden ? openModels() : closeModels();
  document.getElementById("model-list").addEventListener("keydown", e => {
    const rows = Array.from(el("model-list").querySelectorAll(".model-row")), at = rows.indexOf(document.activeElement);
    const next = {ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: rows.length - 1}[e.key];
    if (e.key === "Escape") { e.preventDefault(); closeModels(true); }
    else if (e.key === "Tab") closeModels();
    else if (next !== undefined) { e.preventDefault(); rows[Math.max(0, Math.min(rows.length - 1, next))]?.focus(); }
  });
  document.addEventListener("pointerdown", e => {
    if (!el("model-popup").hidden && !e.target.closest("#model-popup,#model-button")) closeModels();
  });
  window.addEventListener("resize", () => closeModels());

  // Ponte com o app Android: liga/desliga, código de uso único e aparelhos pareados.
  let mobileTimer = null;
  async function refreshMobile() {
    const $ = id => document.getElementById(id);
    try {
      const st = await api("/api/mobile/status");
      $("mobile-badge").textContent = st.running ? "Ligado · " + st.address : "Desligado";
      $("mobile-badge").className = "pill " + (st.running ? "pill-ok" : "pill-neutral");
      $("btn-mobile-toggle").textContent = st.running ? "Desligar ponte" : "Ligar ponte";
      $("btn-mobile-toggle").dataset.running = st.running ? "1" : "";
      $("btn-mobile-code").classList.toggle("hidden", !st.running);
      if (!st.running || !st.pairing_open) { $("mobile-pair").classList.add("hidden"); clearInterval(mobileTimer); }
      $("mobile-devices").replaceChildren(...st.devices.map(d => {
        const li = document.createElement("li"), name = document.createElement("span"), btn = document.createElement("button");
        name.textContent = "📱 " + d.name + (d.last_seen_utc ? " · visto " + new Date(d.last_seen_utc).toLocaleString("pt-BR") : "");
        btn.className = "btn btn-xs btn-danger";
        btn.textContent = "Revogar";
        btn.onclick = async () => {
          try { await api("/api/mobile/devices/" + encodeURIComponent(d.id), "DELETE"); notify("Celular desconectado deste PC."); }
          catch (err) { notify(err.message, true); }
          refreshMobile();
        };
        li.append(name, btn);
        return li;
      }));
    } catch (err) { $("mobile-desc").textContent = err.message; }
  }
  document.getElementById("btn-mobile-toggle").onclick = async e => {
    // currentTarget vira null depois do primeiro await; guarda o botão antes.
    const btn = e.currentTarget, on = !btn.dataset.running;
    btn.disabled = true;
    try {
      await api(on ? "/api/mobile/enable" : "/api/mobile/disable", "POST", {});
      if (on) notify("Ponte ligada. Se o Windows perguntar, permita o acesso apenas em redes privadas.");
    } catch (err) { notify(err.message, true); }
    finally { btn.disabled = false; refreshMobile(); }
  };
  document.getElementById("btn-mobile-code").onclick = async () => {
    const $ = id => document.getElementById(id);
    try {
      const res = await api("/api/mobile/pair-code", "POST", {});
      $("mobile-address").textContent = res.address;
      $("mobile-code").textContent = res.code;
      $("mobile-fp").textContent = res.fingerprint;
      $("mobile-pair").classList.remove("hidden");
      const until = Date.now() + res.expires_in * 1000;
      clearInterval(mobileTimer);
      mobileTimer = setInterval(() => {
        const left = Math.round((until - Date.now()) / 1000);
        $("mobile-expiry").textContent = left > 0 ? "Expira em " + left + " s · uso único" : "Código expirado.";
        if (left <= 0 || left % 5 === 0) refreshMobile();
      }, 1000);
    } catch (err) { notify(err.message, true); }
  };
  document.querySelector('[data-tab="tab-integrations"]').addEventListener("click", refreshMobile);

  // Acesso aos modelos gated: estado vem do PC, sem GPU. O token nunca volta ao navegador.
  const HF_LABELS = {ok:"Aprovado", no_auth:"Sem login", invalid_token:"Token recusado",
    license_pending:"Licença pendente", not_found:"Sem permissão", network:"Sem conexão"};
  const byId = id => document.getElementById(id);
  let hfModel = null, hfSeq = 0;
  async function refreshHfAccess(force = false) {
    const media = selectedMedia();
    const box = byId("hf-access");
    if (!media?.gated) { box.hidden = true; hfModel = null; return; }
    if (!force && hfModel === media.id) return;
    hfModel = media.id;
    const seq = ++hfSeq;
    box.hidden = false;
    byId("hf-state").textContent = "Verificando…";
    byId("hf-state").classList.remove("ok");
    try {
      const st = await api("/api/hf/status?model_id=" + encodeURIComponent(media.id));
      if (seq !== hfSeq) return;
      byId("hf-state").textContent = HF_LABELS[st.state] || st.state;
      byId("hf-state").classList.toggle("ok", st.state === "ok");
      byId("hf-message").textContent = st.message;
      byId("hf-license").textContent = "Licença: " + (st.license || "consulte a página oficial") + ". Uso conforme os termos do autor.";
      byId("hf-remove").hidden = !st.token;
      byId("hf-token").hidden = byId("hf-save").hidden = st.token && st.state !== "invalid_token";
      byId("hf-open-tokens").hidden = st.token && st.state !== "invalid_token";
    } catch (err) {
      if (seq === hfSeq) byId("hf-message").textContent = err.message;
    }
  }
  for (const [id, target] of [["hf-open-model","model"],["hf-open-tokens","tokens"]]) {
    byId(id).onclick = async () => {
      try {
        const res = await api("/api/hf/open?model_id=" + encodeURIComponent(selectedMedia().id) + "&target=" + target, "POST", {});
        if (!res.opened) notify("Abra no navegador: " + res.url);
      } catch (err) { notify(err.message, true); }
    };
  }
  byId("hf-save").onclick = async () => {
    const input = byId("hf-token");
    const token = input.value.trim();
    if (!token) return notify("Cole o token de leitura do Hugging Face.", true);
    byId("hf-save").disabled = true;
    try {
      await api("/api/hf/token", "POST", {token});
      notify("Token salvo neste PC, cifrado para o seu usuário do Windows.");
    } catch (err) { notify(err.message, true); }
    finally {
      input.value = "";
      byId("hf-save").disabled = false;
      refreshHfAccess(true);
    }
  };
  byId("hf-token").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); byId("hf-save").click(); } });
  byId("hf-check").onclick = () => refreshHfAccess(true);
  byId("hf-remove").onclick = async () => {
    try {
      await api("/api/hf/token", "DELETE");
      notify("Token removido deste PC. Revogue-o também em huggingface.co se não for usar mais.");
    } catch (err) { notify(err.message, true); }
    refreshHfAccess(true);
  };

  function updateCompatibilityHint() {
    const gpu = document.getElementById("sel-gpu").value;
    const modelId = document.getElementById("sel-model").value;
    const badge = document.getElementById("compat-badge");
    const estEl = document.getElementById("val-est-burn");

    const b = overview?.budget || {};
    const source = b.source === "manual" ? "Manual" : b.source === "colab_cli" ? "Colab" : "Sem leitura";
    const rate = b.observed_rate_ccu_per_hour;
    const fmt = n => Number(n).toLocaleString("pt-BR",{minimumFractionDigits:2, maximumFractionDigits:2});
    estEl.textContent = source + " · " + (b.freshness === "atualizado" ? (rate == null ? "taxa desconhecida" : fmt(rate)+" CCU/h") : (b.freshness || "ausente"));
    el("ccu-box").title = "Taxa agregada · Última leitura " + (b.sampled_at_local || "—") + " · " + (b.freshness || "ausente");
    el("ccu-box").classList.toggle("stale", b.freshness !== "atualizado");

    const media = selectedMedia();
    const modelObj = media || overview?.models?.find(m => m.id === modelId);
    refreshHfAccess();
    drawModelButton();
    el("sel-ctx").hidden = !!media;
    el("sel-shape").closest(".ctrl-group").querySelector("label").textContent = media ? "Memória da máquina" : "PC remoto / contexto";
    if (overview?.active_session && el("live-progress-card").classList.contains("hidden"))
      el("btn-switch-model").disabled = !!media && overview.active_session.model_id === modelId;
    el("btn-switch-model").textContent = overview?.active_session?.model_id === modelId ? (media ? "Pronto" : "Aplicar") : "Baixar e ativar";
    el("inp-chat").placeholder = media ? "Descreva " + (media.category === "Imagem" ? "a imagem" : "o vídeo") + " que deseja gerar…" : originalPlaceholder;
    const hero = document.querySelector(".welcome-hero:not(#media-intro)");
    if (hero) {
      hero.hidden = !!media;
      let preview = el("media-intro");
      if (!preview) {
        preview = document.createElement("div");
        preview.id = "media-intro";
        preview.className = "welcome-hero";
        hero.after(preview);
      }
      preview.hidden = !media;
      if (media) {
        const title = document.createElement("h2"), text = document.createElement("p");
        title.textContent = media.name;
        text.textContent = media.category + " · " + media.defaults.width + " × " + media.defaults.height +
          (media.defaults.frames ? " · " + media.defaults.frames + " quadros" : "") +
          ". Escreva uma descrição no campo abaixo. O resultado aparece nesta conversa.";
        preview.replaceChildren(title,text);
      }
    }
    syncComposer();
    if (!modelObj) return;
    const vramAvail = GPU_VRAM_GIB[gpu] || 15.0;
    if (modelObj.min_free_vram_gib <= vramAvail) {
      badge.textContent = `Estimativa · ${gpu}`;
      badge.className = "compat-ok";
    } else {
      badge.textContent = `⛔ Exige ${modelObj.min_free_vram_gib} GiB`;
      badge.className = "compat-warn";
    }
  }

  document.getElementById("sel-gpu").addEventListener("change", () => populateModelsForGpu());
  document.getElementById("sel-model").addEventListener("change", updateCompatibilityHint);

  // --- Carregamento Geral do Estado ---
  async function loadOverview() {
    overview = await api("/api/overview");
    if (overview.colab_account && colabAccount?.state !== "pending") drawColabAccount(overview.colab_account);
    const b = overview.budget || {};
    const sess = overview.active_session;

    // Saldo CCUs no topo
    document.getElementById("val-balance").textContent =
      b.observed_balance_ccu !== null && b.observed_balance_ccu !== undefined
        ? Number(b.observed_balance_ccu).toLocaleString("pt-BR",{minimumFractionDigits:2,maximumFractionDigits:2})
        : "N/D";

    // Lista de modelos filtrada/sinalizada pela GPU
    if (sess?.detected_gpu || sess?.requested_gpu) {
      const g = (sess.detected_gpu || sess.requested_gpu).toUpperCase();
      for (const k of ["T4", "L4", "G4", "A100", "H100"]) {
        if (g.includes(k)) document.getElementById("sel-gpu").value = k;
      }
    }
    populateModelsForGpu();


    // Estado da conexão Colab + Barra de Progresso
    const prog = overview.connection_progress || { state: "idle" };
    renderConnectionBannerAndProgress(sess, b, prog);
    if ((prog.state === "connecting" || prog.state === "switching_model") && !progressPollTimer) {
      startProgressPolling();
    }

    // Aba CCUs detalhada
    document.getElementById("budget-details-box").innerHTML = `
      <div><strong>Saldo (${b.source === "manual" ? "manual" : "Colab"}):</strong> ${b.observed_balance_ccu ?? "Indisponível"} CCU <span class="pill pill-info">${b.freshness}</span></div>
      <div><strong>Reserva Protegida:</strong> ${b.reserve_ccu} CCU (intocável)</div>
      <div><strong>Saldo Utilizável:</strong> ${b.usable_balance_ccu} CCU</div>
      <div><strong>Taxa Atual:</strong> ${b.observed_rate_ccu_per_hour ?? "—"} CCU/h</div>
      <div><strong>Consumo Ciclo (30d):</strong> ${Number(b.cycle_consumed_ccu || 0).toFixed(2)} / ${b.monthly_cap_ccu} CCU</div>
      <div><strong>Última Leitura:</strong> ${b.sampled_at_local}</div>
    `;

    // Mini gráfico diário
    const chart = document.getElementById("daily-chart");
    const series = b.daily_series || [];
    if (!series.length) {
      chart.innerHTML = `<span class="small-note">Sem histórico diário ainda.</span>`;
    } else {
      const maxV = Math.max(0.1, ...series.map(s => Math.max(Number(s.observed_ccu), Number(s.estimated_ccu))));
      chart.innerHTML = series.map(s => {
        const v = Math.max(Number(s.observed_ccu), Number(s.estimated_ccu));
        const h = Math.max(5, Math.round((v / maxV) * 100));
        return `<div class="bar-col" title="${s.date}: ${v.toFixed(2)} CCU"><div class="bar-fill" style="height:${h}%"></div><div class="bar-lbl">${s.date.slice(8)}</div></div>`;
      }).join("");
    }

    // Logs sanitizados
    document.getElementById("events-log").innerHTML = (overview.events || [])
      .map(e => `[${e.occurred_at_utc.slice(11, 19)}] ${e.level}: ${escapeHtml(e.message)}`)
      .join("\n") || "Sem eventos.";

    updateCompatibilityHint();
  }

  // --- Projetos Locais & Explorador de Arquivos ---
  async function loadProjectsList() {
    const data = await api("/api/studio/projects");
    const sel = document.getElementById("sel-project");
    sel.innerHTML = "";
    (data.projects || []).forEach(p => {
      const opt = document.createElement("option");
      opt.value = p.path;
      opt.dataset.protected = p.is_protected ? "1" : "0";
      opt.textContent = `${p.is_protected ? "🔒 " : ""}[${p.group}] ${p.name}`;
      sel.appendChild(opt);
    });
    if (!activeWorkspace && !currentThreadId)
      activeWorkspace = sel.options[0]?.value || "";
    sel.value = activeWorkspace;
  }

  async function openWorkspace(targetPath, isProtectedHint = false, bind=true) {
    const version = ++folderVersion, id = currentThreadId;
    let allowProt = targetPath === activeWorkspace && allowProtectedWs;
    if (isProtectedHint && !allowProt) {
      const ok = window.confirm(
        `O projeto selecionado (${targetPath}) está marcado como repositório real protegido.\n\nDeseja abri-lo em Modo Seguro (com aprovação visual obrigatória de qualquer Diff)?`
      );
      if (!ok) {
        document.getElementById("sel-project").value = activeWorkspace;
        return;
      }
      allowProt = true;
    }

    try {
      const res = await api("/api/studio/workspace/inspect", "POST", {
        workspace: targetPath,
        allow_protected: allowProt,
      });
      if (version !== folderVersion || id !== currentThreadId) return;
      if (bind && id && res.workspace !== activeWorkspace) {
        await api(threadUrl(id),"PATCH",{workspace:res.workspace,allow_protected:allowProt});
        if (version !== folderVersion || id !== currentThreadId) return;
        await loadThreads();
      }
      if (version !== folderVersion || id !== currentThreadId) return;
      if (res.workspace !== activeWorkspace) resetEditor();
      activeWorkspace = res.workspace;
      if (!Array.from(el("sel-project").options).some(o => o.value === activeWorkspace))
        el("sel-project").add(new Option(activeWorkspace,activeWorkspace));
      el("sel-project").value = activeWorkspace;
      syncComposer();
      allowProtectedWs = allowProt;
      projectFiles = res.files || [];
      document.getElementById("active-ws-path").textContent = activeWorkspace;
      document.getElementById("lbl-stage-ws").textContent = `📁 ${res.name}`;
      renderFileTree();
      renderGitInfo(res.git);
    } catch (err) {
      if (id !== currentThreadId || version !== folderVersion) return;
      el("sel-project").value = activeWorkspace;
      if (!isProtectedHint && String(err.message).includes("repositórios protegidos")) {
        return openWorkspace(targetPath, true, bind);
      }
      notify(`Erro ao abrir pasta: ${err.message}`, true);
    }
  }

  function renderFileTree() {
    const filter = (document.getElementById("inp-file-filter").value || "").toLowerCase();
    const tree = document.getElementById("file-tree");
    const filtered = projectFiles.filter(f => !filter || f.path.toLowerCase().includes(filter));
    if (!filtered.length) {
      tree.innerHTML = `<div class="small-note mt-6">Nenhum arquivo encontrado.</div>`;
      return;
    }
    tree.innerHTML = filtered
      .map(f => {
        const kb = f.size_bytes < 1024 ? `${f.size_bytes} B` : `${(f.size_bytes / 1024).toFixed(1)} KB`;
        const cls = f.path === currentOpenFile ? "file-item active" : "file-item";
        return `<div class="${cls}" data-fpath="${escapeHtml(f.path)}"><span>${escapeHtml(f.path)}</span><span class="file-size">${kb}</span></div>`;
      })
      .join("");

    tree.querySelectorAll(".file-item").forEach(el => {
      el.addEventListener("click", () => openFileInEditor(el.dataset.fpath));
    });
  }

  function renderGitInfo(git) {
    const brEl = document.getElementById("lbl-git-branch");
    const stEl = document.getElementById("git-status-box");
    const dfEl = document.getElementById("git-diff-box");
    if (!git || !git.is_git) {
      brEl.textContent = "Sem repositório Git";
      stEl.textContent = "Esta pasta não possui .git inicializado.";
      dfEl.innerHTML = "";
      return;
    }
    brEl.textContent = `🌿 ${git.branch || "HEAD"}`;
    stEl.textContent = git.status || "Working tree limpa (sem arquivos modificados).";
    dfEl.innerHTML = formatDiffHtml(git.diff);
  }

  async function openFileInEditor(relPath) {
    const version = folderVersion, id = currentThreadId;
    try {
      const res = await api("/api/studio/workspace/read-file", "POST", {
        workspace: activeWorkspace,
        path: relPath,
        allow_protected: allowProtectedWs,
      });
      if (version !== folderVersion || id !== currentThreadId) return;
      currentOpenFile = res.path;
      document.getElementById("lbl-open-file").textContent = res.path;
      document.getElementById("code-editor").value = res.full_content ?? res.content;
      el("btn-save-file").disabled = isPrivate(currentThreadId);
      document.getElementById("btn-ask-file").disabled = false;
      renderFileTree();
      // Ativa aba Código no inspector
      document.querySelector('[data-itab="itab-code"]').click();
    } catch (err) {
      notify(err.message, true);
    }
  }

  document.getElementById("inp-file-filter").addEventListener("input", renderFileTree);
  document.getElementById("sel-project").addEventListener("change", (e) => {
    const opt = e.target.selectedOptions[0];
    openWorkspace(e.target.value, opt?.dataset.protected === "1");
  });

  document.getElementById("btn-pick-folder").addEventListener("click", async () => {
    const id = currentThreadId;
    try {
      const res = await api("/api/studio/pick-folder", "POST", {});
      if (res.ok && res.path && currentThreadId === id) {
        await openWorkspace(res.path, false);
      }
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("btn-reload-files").addEventListener("click", () => openWorkspace(activeWorkspace, allowProtectedWs));
  document.getElementById("btn-refresh-git").addEventListener("click", () => openWorkspace(activeWorkspace, allowProtectedWs));

  document.getElementById("btn-save-file").addEventListener("click", async () => {
    if (!currentOpenFile || isPrivate(currentThreadId)) return;
    try {
      await api("/api/studio/workspace/save-file", "POST", {
        workspace: activeWorkspace,
        path: currentOpenFile,
        content: document.getElementById("code-editor").value,
        allow_protected: allowProtectedWs,
      });
      notify(`Arquivo ${currentOpenFile} salvo com sucesso.`);
      await openWorkspace(activeWorkspace, allowProtectedWs);
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("btn-ask-file").addEventListener("click", () => {
    if (!currentOpenFile) return;
    const inp = document.getElementById("inp-chat");
    inp.value = `Leia o arquivo \`${currentOpenFile}\` e me explique seu funcionamento ou sugira melhorias. `;
    inp.focus();
  });

  // --- Conversas e Chat Agêntico ---
  const el = id => document.getElementById(id);
  const isPrivate = id => Boolean(id?.startsWith("tmp_"));
  const drafts = new Map(), pending = new Set(), tasks = new Map();
  let selection = 0, listVersion = 0, folderVersion = 0, currentMenu = null;
  const threadUrl = id => "/api/studio/threads/" + id;
  const report = err => notify(err.message, true);
  const initialHint = el("composer-hint").textContent;

  window.addEventListener("pagehide", () => {
    fetch("/api/studio/private/close", {method:"POST", keepalive:true,
      headers:{"X-CSRF-Token":csrfToken, "X-Studio-View":viewKey}}).catch(() => {});
  });

  const attachments = new Map();
  const imageTypes = ["image/png", "image/jpeg", "image/webp"];
  const textExtensions = ".txt,.md,.csv,.json,.py,.js,.ts,.html,.css,.rs,.cs,.yaml,.yml";
  // O catálogo define quais modelos aceitam referência; não há lista paralela.
  const acceptsReference = () => !!selectedMedia()?.reference;
  const reads = () => SltShared.reads(selectedModel());
  const referenceModes = () => document.querySelectorAll('input[name="reference-mode"]');
  let readingFile = false;

  function refreshAttachment() {
    const file = attachments.get(currentThreadId);
    const preview = el("attachment-preview");
    el("attachment").hidden = !file;
    el("attachment-name").textContent = file?.name || "";
    preview.hidden = !file?.image;
    el("reference-control").hidden = !file?.image || !selectedMedia();
    if (file?.image) {
      preview.src = file.image;
      referenceModes().forEach(r => r.checked = r.value === file.mode);
    } else preview.removeAttribute("src");
    el("composer-error").textContent = "";
    syncComposer();
  }

  referenceModes().forEach(radio => radio.onchange = e => {
    const file = attachments.get(currentThreadId);
    if (file?.image && e.target.checked) file.mode = e.target.value;
    syncComposer();
  });
  el("remove-attachment").onclick = () => {
    attachments.delete(currentThreadId);
    refreshAttachment();
  };
  el("attach-file").onclick = () => {
    const can = reads();
    if (!can.any) return notify(SltShared.attachReason(selectedModel()));
    const input = el("chat-file");
    input.accept = [can.image && imageTypes.join(","), can.document && textExtensions].filter(Boolean).join(",");
    input.value = "";
    input.click();
  };

  async function attachFile(file) {
    if (!file || readingFile) return;
    const tid = currentThreadId, version = selection;
    readingFile = true;
    syncComposer();
    try {
      const item = {name:file.name}, can = reads();
      if (!can.any) throw new Error(SltShared.attachReason(selectedModel()));
      if (can.image && (!can.document || file.type.startsWith("image/"))) {
        if (!imageTypes.includes(file.type) || file.size > 16*1024**2)
          throw new Error("Use PNG, JPEG ou WebP de até 16 MB.");
        // Reexporta somente os pixels, sem nome, caminho, EXIF ou localização.
        const bitmap = await createImageBitmap(file);
        try {
          const canvas = document.createElement("canvas");
          const scale = Math.min(1, 1536 / Math.max(bitmap.width,bitmap.height));
          canvas.width = Math.max(1, Math.round(bitmap.width * scale));
          canvas.height = Math.max(1, Math.round(bitmap.height * scale));
          const ctx = canvas.getContext("2d");
          ctx.fillStyle = "#fff";
          ctx.fillRect(0,0,canvas.width,canvas.height);
          ctx.drawImage(bitmap,0,0,canvas.width,canvas.height);
          item.image = canvas.toDataURL("image/jpeg",0.9);
          if (item.image.length > 2796200) item.image = canvas.toDataURL("image/jpeg",0.78);
          if (item.image.length > 2796200 || !item.image.startsWith("data:image/jpeg;base64,"))
            throw new Error("Reduza a resolução da imagem antes de anexar.");
          item.mode = "preserve";
        } finally { bitmap.close(); }
      } else {
        if (file.size > 32768 || !textExtensions.split(",").some(ext => file.name.toLowerCase().endsWith(ext)))
          throw new Error("Use um arquivo de texto de até 32 KiB. Para imagens, escolha um modelo com o ícone 👁.");
        item.text = await file.text();
        if (!item.text.trim() || item.text.includes("\0")) throw new Error("Arquivo de texto vazio ou inválido.");
      }
      if (version === selection && currentThreadId === tid) attachments.set(tid,item);
    } catch (err) {
      report(err);
    } finally {
      readingFile = false;
      refreshAttachment();
    }
  }
  el("chat-file").onchange = e => attachFile(e.target.files[0]);
  el("inp-chat").addEventListener("paste", e => {
    if (reads().image && e.clipboardData.files.length) {
      e.preventDefault();
      attachFile(e.clipboardData.files[0]);
    }
  });

  function syncComposer() {
    const busy = pending.has(currentThreadId) || tasks.has(currentThreadId);
    const privacy = isPrivate(currentThreadId);
    el("btn-cancel-chat").classList.toggle("hidden", !tasks.has(currentThreadId));
    const media = selectedMedia();
    const file = attachments.get(currentThreadId);
    el("btn-send-chat").disabled = busy || readingFile || (!media && !activeWorkspace);
    el("attach-file").disabled = busy || readingFile;
    // Sempre visível. Cinza quando o modelo lê só a descrição; o clique explica o motivo.
    const can = reads();
    el("attach-file").classList.toggle("off", !can.any);
    el("attach-file").setAttribute("aria-disabled", String(!can.any));
    el("attach-file").title = SltShared.attachReason(selectedModel());
    if (!file) el("reference-control").hidden = true;
    else el("reference-control").hidden = !file.image || !media;
    const ready = overview?.active_session?.model_id === el("sel-model").value;
    el("btn-send-chat").textContent = busy ? "Em andamento" : media ? "Gerar " + media.category.toLowerCase() : "Enviar ↵";
    el("composer-hint").textContent = privacy
      ? "Privado · Só na memória desta janela. Inferência enviada à máquina ativa. Use /salvar antes de executar ações."
      : media ? (media.gated && !ready ? "Requer acesso no Hugging Face, conferido antes de alocar a GPU. " : "") +
          (ready ? "Só a descrição é enviada. O resultado fica nesta conversa." :
             "Selecione " + (overview?.active_session ? "Baixar e ativar" : "Conectar e baixar") + " para usar " + media.name + ".")
        : initialHint;
    if (file?.image && !media) el("composer-hint").textContent = "A imagem vai ao modelo só neste pedido.";
    else if (file) el("composer-hint").textContent = file.image
      ? (media?.reference?.first_frame
          ? "A imagem vai ao Colab e vira o primeiro quadro do vídeo. "
          : "A imagem vai ao Colab. ") +
        (file.mode === "reinterpret" ? "Nova composição: descreva a cena, a pose e o cenário." :
          "Preservar: descreva o que muda (cenário, roupa…). A semelhança não é garantida.")
      : "O conteúdo do arquivo será incluído na mensagem.";
    else if (acceptsReference() && ready) el("composer-hint").textContent = "Descreva a mídia ou anexe uma imagem de referência.";
    el("btn-save-private").classList.toggle("hidden", !privacy);
    el("btn-save-file").disabled = privacy || !currentOpenFile;
    el("btn-cancel-chat").textContent = privacy ? "Parar" : "Parar e salvar";
    el("btn-gh-repos").disabled = privacy;
    document.querySelectorAll("[data-launch-agent]").forEach(b => b.disabled = privacy);
  }

  function paintProgress(cp) {
    const stream = el("chat-messages");
    let card = el("pending-spinner");
    if (!cp?.active && !(cp?.resumable && cp.partial_note)) { card?.remove(); return; }
    const atEnd = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 80;
    if (!card) {
      card = document.createElement("div");
      card.id = "pending-spinner";
      card.className = "msg-bubble msg-assistant";
      stream.appendChild(card);
    }
    const v = SltShared.job(cp);
    const title = cp.active ? v.title : "Trecho salvo · Continue em Trabalhos";
    const bar = !cp.active ? "" : v.percent === null ? '<progress aria-label="Sem porcentagem medida"></progress>'
      : '<progress max="100" value="' + v.percent + '"></progress>';
    card.innerHTML = '<div class="run-head"><strong>' + escapeHtml(title) + '</strong>'
      + (cp.active && v.percent !== null ? '<span class="run-pct">' + v.percent + '%</span>' : '') + '</div>' + bar
      + (cp.active ? '<div class="run-meta">' + v.meta.map(t => '<span>' + escapeHtml(t) + '</span>').join("") + '</div>' : '')
      + (cp.active && v.late ? '<div class="warning-note">⚠ ' + escapeHtml(v.late) + '</div>' : '')
      + (cp.active && v.stages.length ? '<ol class="run-steps">' + v.stages.map(s => '<li class="' + (s.done ? "done" : "now") + '"><span>'
          + (s.done ? "✓ " : "● ") + escapeHtml(s.label) + '</span><small>' + escapeHtml(s.time) + '</small></li>').join("") + '</ol>' : '')
      + '<div class="tool-pills">' + (cp.tools_done || []).map(t => '<span class="tool-pill">'+escapeHtml(t)+'</span>').join("") + '</div>'
      + '<div class="msg-content">' + formatMarkdownLite(cp.partial_note) + '</div>';
    if (atEnd) stream.scrollTop = stream.scrollHeight;
  }
  // Uma imagem que termina de abrir não pode empurrar o andamento para fora da vista.
  let chatAtEnd = true;
  el("chat-messages").addEventListener("scroll", e => {
    const s = e.currentTarget;
    chatAtEnd = s.scrollHeight - s.scrollTop - s.clientHeight < 80;
  });
  for (const type of ["load", "loadedmetadata"]) {
    el("chat-messages").addEventListener(type, e => { if (chatAtEnd) e.currentTarget.scrollTop = e.currentTarget.scrollHeight; }, true);
  }

  function watch(tid, cp) {
    if (!cp.active || tasks.has(tid)) return;
    if (currentThreadId === tid) paintProgress(cp);
    const ticket = {};
    tasks.set(tid, ticket);
    const tick = async () => {
      if (tasks.get(tid) !== ticket) return;
      try {
        const p = await api("/api/studio/chat-progress?thread_id=" + tid);
        if (tasks.get(tid) !== ticket) return;
        if (p.active) {
          if (currentThreadId === tid) paintProgress(p);
        } else {
          tasks.delete(tid);
          if (currentThreadId === tid) {
            syncComposer();
            await refreshMessages(tid);
            if (p.last_error && tid === currentThreadId) report(new Error(p.last_error));
          }
          await loadThreads();
          return;
        }
      } catch (err) {
        if (!tasks.has(tid)) { report(err); return; }
        if (currentThreadId === tid) paintProgress({active:true, detail:"Reconectando ao painel…"});
      }
      setTimeout(tick, 1100);
    };
    setTimeout(tick, 800);
  }

  // Chats criados ou movimentados pelo celular aparecem aqui sem recarregar a janela.
  let threadSig = "", threadStamp = new Map();
  const signature = threads => JSON.stringify(threads.map(t => [t.id, t.title, t.updated_at_utc, !!t.active, t.job]));
  async function syncThreads() {
    if (document.hidden) return;
    const version = listVersion;
    const {threads} = await api("/api/studio/threads");
    if (version !== listVersion || signature(threads) === threadSig) return;
    const cur = threads.find(t => t.id === currentThreadId);
    const changed = cur && threadStamp.get(cur.id) !== cur.updated_at_utc;
    await loadThreads();
    if (changed) await refreshMessages(currentThreadId);
  }
  setInterval(() => syncThreads().catch(() => {}), 5000);

  // GPU conectada, trocada ou desligada pelo celular aparece aqui sem recarregar a janela.
  let sessionSig = "";
  async function syncSession() {
    if (document.hidden || progressPollTimer || !overview) return;
    const p = await api("/api/session/progress");
    const sig = JSON.stringify([p.state, p.session_name, p.model_id]);
    if (sessionSig && sig !== sessionSig) await loadOverview();
    sessionSig = sig;
  }
  setInterval(() => syncSession().catch(() => {}), 4000);

  function paintJobs(threads) {
    const panel = el("studio-jobs");
    if (!panel) return;
    const jobs = threads.filter(t => t.job);
    panel.hidden = !jobs.length;
    panel.replaceChildren();
    if (!jobs.length) return;
    const title = document.createElement("strong");
    title.textContent = "Trabalhos";
    panel.append(title);
    for (const {id, job, active, title} of jobs) {
      const row = document.createElement("div");
      row.className = "studio-job";
      const label = document.createElement("div");
      label.textContent = title + " · Tentativa " + job.attempts;
      const info = document.createElement("small");
      info.textContent = active ? SltShared.jobLine(job) : "Interrompido · " + job.model;
      const bar = document.createElement("progress");
      bar.max = 100;
      if (job.percent !== null && job.percent !== undefined) bar.value = job.percent;
      bar.hidden = !active;
      const action = document.createElement("button");
      action.className = "btn btn-xs" + (active ? " btn-danger" : "");
      action.textContent = active ? "Parar" : "Continuar de onde parou";
      action.onclick = async () => {
        action.disabled = true;
        try {
          const query = new URLSearchParams({thread_id:id, request_id:job.request_id});
          await api("/api/studio/chat-" + (active ? "cancel" : "resume") + "?" + query, "POST", {});
          await loadThreads();
          if (!active) await selectThread(id);
        } catch (err) { report(err); }
        finally { action.disabled = false; }
      };
      row.append(label, info, bar, action);
      panel.append(row);
    }
  }

  async function loadThreads() {
    const version = ++listVersion;
    const {threads} = await api("/api/studio/threads");
    if (version !== listVersion) return;
    threadSig = signature(threads);
    paintJobs(threads);
    threadStamp = new Map(threads.map(t => [t.id, t.updated_at_utc]));
    const box = el("threads-list");
    box.replaceChildren();
    if (!threads.length) box.innerHTML = '<p class="pane-section small-note">Nenhuma conversa salva.</p>';
    for (const t of threads) {
      if (t.active) watch(t.id, {active:true});
      const row = document.createElement("div");
      row.className = "thread-item" + (currentThreadId === t.id ? " active" : "") + (t.parent_id ? " child" : "");
      row.dataset.tid = t.id;
      row.innerHTML = '<button class="thread-open"><div class="thread-title"></div><div class="thread-sub"></div></button>'
        + '<button class="btn btn-xs more" aria-label="Opções da conversa" title="Opções da conversa">•••</button>';
      row.querySelector(".thread-title").textContent = (isPrivate(t.id) ? "🔒 " : "") + t.title;
      row.querySelector(".thread-sub").textContent = [t.active && "● Em andamento", t.workspace_path.split(/[\\/]/).pop(),
        !isPrivate(t.id) && "Chat " + t.id.slice(-6)].filter(Boolean).join(" · ");
      row.querySelector(".thread-open").onclick = () => selectThread(t.id).catch(report);
      row.querySelector(".more").onclick = () => {
        currentMenu = t;
        el("menu-title").textContent = t.title;
        el("menu-save").hidden = !isPrivate(t.id);
        el("menu-project").disabled = el("menu-delete").disabled = t.active;
        el("thread-menu").showModal();
      };
      box.append(row);
    }
  }

  async function refreshMessages(id) {
    const version = selection;
    const d = await api(threadUrl(id));
    if (id !== currentThreadId || version !== selection) return;
    el("lbl-thread-title").textContent = (isPrivate(id) ? "🔒 " : "") + d.thread.title;
    renderMessages(d.messages);
    watch(id, d.progress);
    paintProgress(d.progress);
    syncComposer();
  }

  function resetEditor() {
    currentOpenFile = "";
    el("code-editor").value = "";
    el("lbl-open-file").textContent = "Nenhum arquivo selecionado";
    el("btn-save-file").disabled = el("btn-ask-file").disabled = true;
    projectFiles = [];
    el("file-tree").replaceChildren();
    renderGitInfo({});
  }

  async function selectThread(tid) {
    const version = ++selection;
    const d = await api(threadUrl(tid));
    if (version !== selection) return;
    if (currentThreadId !== tid) {
      ++folderVersion;
      drafts.set(currentThreadId, el("inp-chat").value);
      el("inp-chat").value = drafts.get(tid) || "";
    }
    currentThreadId = tid;
    refreshAttachment();
    el("lbl-thread-title").textContent = (isPrivate(tid) ? "🔒 " : "") + d.thread.title;
    renderMessages(d.messages);
    watch(tid, d.progress);
    paintProgress(d.progress);
    if (isPrivate(tid) || !activeWorkspace || d.thread.workspace_path !== activeWorkspace || el("code-editor").dataset.private === "1") {
      el("code-editor").dataset.private = isPrivate(tid) ? "1" : "0";
      resetEditor();
      activeWorkspace = "";
      allowProtectedWs = false;
      el("active-ws-path").textContent = d.thread.workspace_path;
      el("lbl-stage-ws").textContent = d.thread.workspace_path ? "Projeto indisponível" : "Sem projeto";
      syncComposer();
      if (d.thread.workspace_path) await openWorkspace(d.thread.workspace_path, false, false);
      else el("sel-project").selectedIndex = -1;
    }
    syncComposer();
    await loadThreads();
  }

  async function createNewThread(privateMode=false, parent=null, path=activeWorkspace) {
    const t = await api("/api/studio/threads", "POST", {workspace:path, private:privateMode, parent_id:parent});
    document.querySelector('[data-tab="tab-threads"]').click();
    await selectThread(t.id);
    return t.id;
  }

  async function savePrivate(id) {
    const t = await api(threadUrl(id)+"/save", "POST", {});
    if (id === currentThreadId) drafts.set(t.id, el("inp-chat").value);
    if (attachments.has(id)) attachments.set(t.id, attachments.get(id));
    attachments.delete(id);
    await selectThread(t.id);
    drafts.delete(id);
    notify("Conversa salva no histórico local.");
  }

  const menuAction = (id, fn) => {
    el(id).onclick = () => {
      el("thread-menu").close();
      Promise.resolve(fn(currentMenu)).catch(report);
    };
  };
  menuAction("menu-child", t => createNewThread(isPrivate(t.id), t.id));
  menuAction("menu-save", t => savePrivate(t.id));
  menuAction("menu-rename", async t => {
    const title = prompt("Novo nome da conversa:", t.title);
    if (!title?.trim()) return;
    const saved = await api(threadUrl(t.id) + "/rename", "POST", {title: title.trim().slice(0, 100)});
    if (currentThreadId === t.id) el("lbl-thread-title").textContent = (isPrivate(t.id) ? "🔒 " : "") + saved.title;
    await loadThreads();
  });
  menuAction("menu-project", t => chooseProject(t));
  menuAction("menu-delete", async t => {
    if (!confirm("Excluir este chat e suas propostas? Os subchats mantêm suas cópias do histórico.")) return;
    await api(threadUrl(t.id), "DELETE");
    tasks.delete(t.id);
    attachments.delete(t.id);
    if (currentThreadId === t.id) {
      if (isPrivate(t.id)) {resetEditor(); activeWorkspace = ""; allowProtectedWs = false; el("active-ws-path").textContent = el("lbl-stage-ws").textContent = "Escolha um projeto";}
      ++selection;
      currentThreadId = null;
      el("lbl-thread-title").textContent = "Nova Conversa";
      el("inp-chat").value = "";
      renderMessages([]);
      refreshAttachment();
    }
    drafts.delete(t.id);
    await loadThreads();
  });
  el("btn-save-private").onclick = () => savePrivate(currentThreadId).catch(report);

  let chooser = null;
  async function chooseProject(thread=null, privacy=false) {
    const context = {thread, privacy:thread ? isPrivate(thread.id) : privacy};
    chooser = context;
    const dlg = el("project-dialog");
    el("choose-title").textContent = thread ? "Projeto da conversa" : privacy ? "Novo chat privado" : "Novo chat";
    el("project-choice").replaceChildren(...Array.from(el("sel-project").options, o => o.cloneNode(true)));
    const path = thread?.workspace_path || activeWorkspace || el("project-choice").options[0]?.value || "";
    if (path && !Array.from(el("project-choice").options).some(o => o.value === path)) {
      el("project-choice").add(new Option(path, path));
    }
    el("project-choice").value = path;
    const list = el("project-repos");
    el("repo-query").value = "";
    list.textContent = context.privacy ? "Em modo privado, selecione uma pasta já existente. Clonar grava arquivos no disco." : "Carregando repositórios…";
    dlg.showModal();
    if (context.privacy) return;
    const {repos} = await api("/api/integrations/github/repos").catch(() => ({repos:[]}));
    if (chooser !== context) return;
    const filter = () => {
      const matches = repos.filter(r => r.nameWithOwner.toLowerCase().includes(el("repo-query").value.toLowerCase()));
      list.textContent = matches.length ? "" : "Nenhum resultado. Confira sua conexão na aba Vínculos.";
      for (const r of matches) {
        const b = document.createElement("button");
        b.className = "btn repo-choice";
        b.textContent = (r.isPrivate ? "🔒 " : "") + r.nameWithOwner;
        b.onclick = async () => {
          if (!confirm("Usar " + r.nameWithOwner + "? Se necessário, será clonado na pasta de projetos.")) return;
          b.disabled = true;
          try {
            const result = await api("/api/integrations/github/clone","POST",{repo_slug:r.nameWithOwner,target_parent:""});
            if (chooser === context && dlg.open) await bindProject(result.workspace_path);
          } catch (e) { report(e); }
          finally { b.disabled = false; }
        };
        list.appendChild(b);
      }
    };
    el("repo-query").oninput = filter;
    filter();
  }

  async function bindProject(path) {
    if (!path) return;
    const {thread, privacy} = chooser;
    if (thread && path !== thread.workspace_path && !confirm("Trocar a pasta mantendo o histórico desta conversa?")) return;
    el("project-dialog").close();
    if (!thread) return createNewThread(privacy, null, path);
    if (currentThreadId !== thread.id) await selectThread(thread.id);
    if (thread.id === currentThreadId) await openWorkspace(path);
  }
  el("choose-use").onclick = () => bindProject(el("project-choice").value).catch(report);
  el("choose-folder").onclick = async () => {
    const context = chooser;
    try {
      const r = await api("/api/studio/pick-folder","POST",{});
      if (context === chooser && el("project-dialog").open && r.path) await bindProject(r.path);
    } catch (e) { report(e); }
  };
  for (const id of ["btn-new-thread","btn-new-thread-top","btn-new-private"]) {
    el(id).onclick = () => {
      const privacy = id === "btn-new-private";
      const create = selectedMedia() ? createNewThread(privacy, null, "") : chooseProject(null, privacy);
      create.catch(report);
    };
  }

  el("btn-cancel-chat").onclick = () => api("/api/studio/chat-cancel?thread_id="+currentThreadId,"POST",{}).catch(report);

  async function sendChatMessage(text) {
    const msg = text.trim();
    if (el("btn-send-chat").disabled) return;
    el("composer-error").textContent = "";
    if (!msg) {
      el("composer-error").textContent = "Escreva o que deseja fazer antes de enviar.";
      return;
    }
    const file = attachments.get(currentThreadId);
    el("btn-send-chat").disabled = true;
    let tid = currentThreadId;
    try {
      if (isPrivate(tid) && /^(\/salvar|salv[ae] (?:este |esse |o |a )?(?:chat|conversa))[.!]?$/i.test(msg)) {
        el("inp-chat").value = "";
        return await savePrivate(tid);
      }
      const media = selectedMedia();
      const modelId = el("sel-model").value;
      if (overview?.active_session?.model_id !== modelId) {
        el(overview?.active_session ? "btn-switch-model" : "btn-connect-colab").click();
        return notify("Seu texto foi mantido. Envie quando o modelo estiver pronto.");
      }
      if (file && (file.image ? !reads().image : !reads().document))
        throw new Error("Este modelo não aceita o anexo. Remova o arquivo ou troque o modelo.");
      if (!tid) {
        tid = await createNewThread(false, null, media ? "" : activeWorkspace);
        if (file) {
          attachments.delete(null);
          attachments.set(tid, file);
        }
        drafts.delete(null);
        if (currentThreadId !== tid) { drafts.set(tid,msg); return; }
        refreshAttachment();
      }
      pending.add(tid);
      syncComposer();
      const {progress} = await api("/api/studio/chat-async","POST",{
        thread_id:tid, message:file?.text ? msg + "\n\nArquivo anexado · " + file.name + "\n" + file.text : msg, workspace:activeWorkspace, allow_protected:allowProtectedWs,
        generation:media ? {} : chatSettings(modelId),
        image:!media && file?.image ? file.image.split(",")[1] : null,
        media:media ? {model_id:modelId,params:mediaSettings(modelId),
          ...(file?.image ? {reference:file.image.split(",")[1],reference_mode:file.mode} : {})} : null
      });
      drafts.delete(tid);
      attachments.delete(tid);
      if (currentThreadId === tid) {
        el("inp-chat").value = "";
        refreshAttachment();
      }
      watch(tid,progress);
      try {
        if (tid === currentThreadId) await refreshMessages(tid);
        await loadThreads();
      } catch (err) {
        // O servidor já aceitou o pedido. Uma falha de leitura não deve reenviá-lo.
        report(err);
      }
    } catch (e) {
      drafts.set(tid,msg);
      if (currentThreadId === tid) {
        el("inp-chat").value = msg;
        el("composer-error").textContent = e.message;
      }
      report(e);
    } finally {
      pending.delete(tid);
      syncComposer();
    }
  }
  const mediaUrls = new Set();
  async function showMedia(box, tid) {
    const {id,ext} = box.dataset;
    const retry = () => {
      if (!box.isConnected || currentThreadId !== tid) return;
      const button = document.createElement("button");
      button.className = "btn btn-secondary";
      button.textContent = "Carregar novamente";
      button.onclick = () => { box.textContent = "Carregando…"; showMedia(box,tid); };
      box.replaceChildren("Não foi possível abrir o arquivo da conversa.", button);
    };
    try {
      const result = await fetch(threadUrl(tid)+"/media/"+id, {cache:"no-store",headers:{"X-Studio-View":viewKey,"X-CSRF-Token":csrfToken}});
      if (!result.ok) throw new Error();
      const blob = await result.blob();
      if (!box.isConnected || currentThreadId !== tid) return;
      const url = URL.createObjectURL(blob);
      mediaUrls.add(url);
      const player = document.createElement(ext === "mp4" ? "video" : "img");
      if (ext === "mp4") player.controls = true;
      else player.alt = "Imagem gerada";
      player.onerror = retry;
      player.addEventListener(ext === "mp4" ? "loadedmetadata" : "load", () => {
        if (box.isConnected && box === el("chat-messages").querySelector(".msg-bubble:last-child .studio-media"))
          el("chat-messages").scrollTop = el("chat-messages").scrollHeight;
      });
      player.src = url;
      const link = document.createElement("a");
      link.className = "btn btn-secondary";
      link.href = url;
      link.download = "studio-" + id + "." + ext;
      link.textContent = "Salvar " + ext.toUpperCase();
      const actions = document.createElement("div");
      actions.className = "btn-wrap";
      actions.append(link);
      if (ext === "png") {
        const again = document.createElement("button");
        again.textContent = "Usar como referência";
        again.className = "btn btn-secondary";
        again.onclick = () => {
          if (!acceptsReference()) return notify("Selecione um modelo de imagem ou vídeo que aceite referência.");
          attachFile(new File([blob],link.download,{type:"image/png"}));
        };
        actions.append(again);
      }
      box.replaceChildren(player,actions);
    } catch { retry(); }
  }
  function renderMessages(messages) {
    for (const url of mediaUrls) URL.revokeObjectURL(url);
    mediaUrls.clear();
    const stream = document.getElementById("chat-messages");
    if (!messages.length) {
      stream.innerHTML = `<div class="small-note" style="text-align:center;margin-top:24px">Escreva seu pedido no campo abaixo.</div>`;
      return;
    }
    stream.innerHTML = messages
      .map((m,index) => {
        if (m.role === "user") {
          const clip = m.metrics?.attachment ? '<div class="small-note">📎 Imagem anexada</div>' : "";
          return `<div class="msg-bubble msg-user"><div class="msg-content">${escapeHtml(m.content)}</div>${clip}</div>`;
        }

        const toolsHtml = (m.tool_events || []).length
          ? `<div class="tool-pills">${m.tool_events.map(t => `<span class="tool-pill">${escapeHtml(t.label)}</span>`).join("")}</div>`
          : "";

        const reasoningHtml = m.reasoning
          ? `<details class="reasoning-box"><summary>💭 Ver raciocínio interno do modelo</summary><div class="mt-6" style="white-space:pre-wrap">${escapeHtml(m.reasoning)}</div></details>`
          : "";

        const actionsHtml = (m.actions || [])
          .map(act => {
            const isPending = act.status === "pending" && !isPrivate(currentThreadId);
            const statusBadge = `<span class="pill ${act.status === "applied" ? "pill-ok" : (isPending ? "pill-warn" : "pill-neutral")}">${act.status.toUpperCase()}</span>`;

            if (act.action_type === "file_edit") {
              return `
                <div class="action-card">
                  <div class="action-header">
                    <span>✏️ Diff Proposto: <code>${escapeHtml(act.target_path)}</code> — ${escapeHtml(act.explanation)}</span>
                    ${statusBadge}
                  </div>
                  <div class="diff-viewer">${formatDiffHtml(act.diff_preview)}</div>
                  ${isPending ? `
                    <div class="row-end mt-6">
                      <button class="btn btn-xs btn-secondary" data-act-id="${act.action_id}" data-approve="0">❌ Descartar</button>
                      <button class="btn btn-xs btn-primary" data-act-id="${act.action_id}" data-approve="1">✅ Aplicar no Arquivo</button>
                    </div>
                  ` : (act.execution_output ? `<div class="small-note mt-6">${escapeHtml(act.execution_output)}</div>` : "")}
                </div>
              `;
            }

            let argvStr = "";
            try { argvStr = JSON.parse(act.command_argv_json || "[]").join(" "); } catch {}
            return `
              <div class="action-card">
                <div class="action-header">
                  <span>⚡ Comando: <code>${escapeHtml(argvStr)}</code></span>
                  ${statusBadge}
                </div>
                <div class="small-note">${escapeHtml(act.explanation)}</div>
                ${isPending ? `
                  <div class="row-end mt-6">
                    <button class="btn btn-xs btn-secondary" data-act-id="${act.action_id}" data-approve="0">❌ Cancelar</button>
                    <button class="btn btn-xs btn-primary" data-act-id="${act.action_id}" data-approve="1">▶️ Aprovar e Executar</button>
                  </div>
                ` : ""}
                ${act.execution_output ? `<pre class="mt-6">${escapeHtml(act.execution_output)}</pre>` : ""}
              </div>
            `;
          })
          .join("");

        const met = m.metrics || {};
        const footerHtml = met.wall_seconds
          ? `<div class="msg-footer"><span>Modelo: ${escapeHtml(m.model_id)}</span><span>⚡ ${met.tokens_per_second || "?"} tok/s · ${met.wall_seconds}s · ~${met.estimated_ccu ?? "?"} CCU</span></div>`
          : "";

        return `
          <div class="msg-bubble msg-assistant">
            ${toolsHtml}
            ${reasoningHtml}
            <div class="msg-content">${formatMarkdownLite(m.content)}</div>
            ${met.media_error ? '<button class="btn btn-secondary" data-restore="'+index+'">Recuperar descrição</button>' : ""}
            ${["png","mp4"].includes(met.media) ? '<div class="studio-media" data-id="'+Number(m.id)+'" data-ext="'+met.media+'">Carregando…</div>' : ""}
            ${actionsHtml}
            ${footerHtml}
          </div>
        `;
      })
      .join("");

    stream.querySelectorAll("[data-restore]").forEach(button => {
      button.onclick = () => {
        const index = Number(button.dataset.restore);
        const request = messages[index-1];
        if (request?.role !== "user") return;
        el("inp-chat").value = request.content;
        el("inp-chat").focus();
        if (messages[index].metrics.params?.reference_mode || messages[index].metrics.params?.strength)
          notify("Anexe novamente a imagem para repetir a transformação.");
      };
    });
    stream.querySelectorAll(".studio-media").forEach(box => showMedia(box,currentThreadId));
    stream.querySelectorAll("[data-act-id]").forEach(btn => {
      btn.addEventListener("click", async () => {
        const id = currentThreadId;
        if (isPrivate(id)) return notify("Salve o chat para aplicar ou descartar propostas.");
        btn.disabled = true;
        try {
          await api(`/api/studio/actions/${btn.dataset.actId}/resolve`, "POST", {
            approve: btn.dataset.approve === "1",
          });
          if (currentThreadId !== id) return;
          await refreshMessages(id);
          await openWorkspace(activeWorkspace, allowProtectedWs);
          notify("Ação processada com sucesso.");
        } catch (err) {
          notify(err.message, true);
          btn.disabled = false;
        }
      });
    });

    stream.scrollTop = stream.scrollHeight;
  }

  document.getElementById("chat-form").addEventListener("submit", (e) => {
    e.preventDefault();
    sendChatMessage(document.getElementById("inp-chat").value);
  });

  document.getElementById("inp-chat").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendChatMessage(e.target.value);
    }
  });

  document.querySelectorAll(".prompt-chip").forEach(chip => {
    chip.addEventListener("click", () => sendChatMessage(chip.dataset.prompt));
  });

  // --- Conexão Google Colab, Hot-Swap de Modelo e Telemetria ---
  function inferProfileFromGpu(gpu) {
    if (gpu === "T4") return "economico";
    if (gpu === "L4" || gpu === "G4") return "equilibrado";
    return "potencia";
  }

  document.getElementById("btn-connect-colab").addEventListener("click", async () => {
    const gpu = document.getElementById("sel-gpu").value;
    const modelId = document.getElementById("sel-model").value;
    const shape = document.getElementById("sel-shape").value;
    const ctx = parseInt(document.getElementById("sel-ctx").value, 10);

    try {
      const plan = await api("/api/session/plan", "POST", {
        profile: inferProfileFromGpu(gpu),
        gpu,
        model_id: modelId,
        duration_minutes: 60,
        is_first_smoke: false,
      });

      if (selectedMedia() && !plan.model_compatible_estimate) return notify(plan.model_notes.join(" "),true);
      const spec = selectedMedia();
      const modelSummary = spec ? spec.category + " · ≈ " + spec.download_size_gb + " GB na VM · " + spec.license : ctx + " tokens";
      document.getElementById("modal-summary").innerHTML = `
        <div><strong>Saldo Oficial Disponível:</strong> ${plan.observed_balance_ccu ?? "Indisponível"} CCU (Reserva intocável: ${plan.reserve_ccu} CCU)</div>
        <div><strong>Placa de Vídeo (GPU):</strong> NVIDIA ${plan.gpu} (${shape === "high_mem" ? "High-RAM" : "RAM Padrão"})</div>
        <div><strong>Modelo:</strong> <code>${escapeHtml(modelId)}</code> · ${escapeHtml(modelSummary)}</div>
        <div><strong>Estimativa de Uso (60 min):</strong> ~${plan.projected_ccu} CCU (Teto da sessão: ${plan.session_cap_ccu} CCU)</div>
        ${(plan.reasons || []).concat(plan.model_notes || []).map(r => `<div class="warning-note">• ${escapeHtml(r)}</div>`).join("")}
      `;
      if (useDrive(modelId)) {
        const notice = document.createElement("div");
        notice.className = "warning-note";
        notice.textContent = "Cache de pesos ativo. A VM terá acesso ao Google Drive durante a preparação. Autorize no navegador. Para desativar, abra Ajustes.";
        el("modal-summary").append(notice);
      }
      document.getElementById("confirm-modal").classList.remove("hidden");
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("btn-modal-cancel").addEventListener("click", () => {
    document.getElementById("confirm-modal").classList.add("hidden");
  });

  async function executeStartSession({ gpu, modelId, highMem, ctx, smoke }) {
    document.getElementById("confirm-modal").classList.add("hidden");
    document.getElementById("fallback-modal").classList.add("hidden");

    try {
      const res = await api("/api/session/start-async", "POST", {
        profile: inferProfileFromGpu(gpu),
        gpu,
        model_id: modelId,
        high_mem: highMem,
        drive_cache: useDrive(modelId),
        context_length: ctx,
        is_first_smoke: smoke,
        confirmed: true,
      });
      if (res.progress) {
        renderConnectionBannerAndProgress(null, overview?.budget, res.progress);
      }
      startProgressPolling();
    } catch (err) {
      notify(`Falha ao iniciar conexão: ${err.message}`, true);
    }
  }

  document.getElementById("btn-cancel-connect").addEventListener("click", async () => {
    if (!window.confirm("Cancelar a conexão em andamento e liberar qualquer máquina já solicitada no Google Colab?")) return;
    try {
      await api("/api/session/cancel-connect", "POST", {});
      notify("Conexão cancelada e recursos liberados (0 CCU/h).");
      await loadOverview();
    } catch (err) {
      notify(err.message, true);
    }
  });

  function showFallbackModal(reasonText, alternatives) {
    document.getElementById("fallback-reason").textContent = reasonText;
    const box = document.getElementById("fallback-options");
    box.innerHTML = alternatives
      .map((alt, idx) => `
        <button class="btn ${idx === 0 ? "btn-secondary" : "btn-primary"} fallback-btn" data-alt-idx="${idx}">
          ${escapeHtml(alt.label)}
        </button>
      `)
      .join("");
    box.querySelectorAll("[data-alt-idx]").forEach(b => {
      b.addEventListener("click", () => {
        const alt = alternatives[parseInt(b.dataset.altIdx, 10)];
        document.getElementById("sel-gpu").value = alt.gpu;
        populateModelsForGpu();
        document.getElementById("sel-model").value = alt.model_id;
        document.getElementById("sel-shape").value = alt.high_mem ? "high_mem" : "standard";
        document.getElementById("sel-ctx").value = String(alt.context_length || 16384);
        updateCompatibilityHint();
        el("fallback-modal").classList.add("hidden");
        el("btn-connect-colab").click();
      });
    });
    document.getElementById("fallback-modal").classList.remove("hidden");
  }

  document.getElementById("btn-fallback-close").addEventListener("click", () => {
    document.getElementById("fallback-modal").classList.add("hidden");
  });

  document.getElementById("btn-modal-confirm").addEventListener("click", async () => {
    const gpu = document.getElementById("sel-gpu").value;
    const modelId = document.getElementById("sel-model").value;
    const highMem = document.getElementById("sel-shape").value === "high_mem";
    const ctx = parseInt(document.getElementById("sel-ctx").value, 10);
    const smoke = document.getElementById("chk-smoke").checked;
    await executeStartSession({ gpu, modelId, highMem, ctx, smoke });
  });

  document.getElementById("btn-switch-model").addEventListener("click", async () => {
    const modelId = document.getElementById("sel-model").value;
    const ctx = parseInt(document.getElementById("sel-ctx").value, 10);
    try {
      if (useDrive(modelId) && !confirm("Autorizar acesso da VM ao Google Drive durante a preparação dos pesos?")) return;
      const res = await api("/api/studio/remote/switch-model-async", "POST", {
        model_id:modelId, context_length:ctx, drive_cache:useDrive(modelId)
      });
      if (res.progress) {
        renderConnectionBannerAndProgress(overview?.active_session, overview?.budget, res.progress);
      }
      startProgressPolling();
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("btn-disconnect-colab").addEventListener("click", async () => {
    if (!window.confirm("Desconectar e liberar a máquina GPU do Google Colab agora para interromper o consumo de CCUs?")) return;
    try {
      await api("/api/session/stop", "POST", { reason: "studio_disconnect_button" });
      notify("Máquina Google Colab desconectada e liberada (0 CCU/h).");
      await loadOverview();
      await loadIntegrations();
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("btn-emergency").addEventListener("click", async () => {
    if (!window.confirm("PARADA DE EMERGÊNCIA: encerrar imediatamente todas as VMs gerenciadas pelo AI Hub?")) return;
    try {
      await api("/api/session/emergency-stop", "POST", {});
      notify("Parada de emergência executada e confirmada.");
      await loadOverview();
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("btn-refresh-ccu").addEventListener("click", async () => {
    try {
      const res = await api("/api/usage/refresh", "POST", {});
      notify(res.refresh?.ok ? `Saldo atualizado: ${res.refresh.balance_ccu} CCU` : "Aviso ao atualizar saldo.", !res.refresh?.ok);
      await loadOverview();
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("btn-probe-vm").addEventListener("click", async () => {
    const box = document.getElementById("vm-telemetry-box");
    box.innerHTML = `<span class="small-note">Consultando nvidia-smi e ollama ps na VM...</span>`;
    try {
      const t = await api("/api/studio/remote/telemetry", "POST", {});
      if (!t.connected) {
        box.innerHTML = `<p class="small-note">Nenhuma máquina Colab conectada no momento.</p>`;
        return;
      }
      const g = t.gpu || {};
      const vramPct = g.vram_total_mib ? Math.round((g.vram_used_mib / g.vram_total_mib) * 100) : 0;
      const ramPct = t.ram_total_mib ? Math.round((t.ram_used_mib / t.ram_total_mib) * 100) : 0;
      box.innerHTML = `
        <div class="gauge-row">
          <div class="row-between"><strong>${escapeHtml(g.name || "GPU")} (${g.temp_c ?? "?"}°C · ${g.gpu_util_pct ?? 0}%)</strong><span>${g.vram_used_mib ?? 0} / ${g.vram_total_mib ?? 0} MiB</span></div>
          <div class="gauge-bar"><div class="gauge-fill" style="width:${vramPct}%"></div></div>
        </div>
        <div class="gauge-row">
          <div class="row-between"><span>RAM da Máquina Remota</span><span>${t.ram_used_mib ?? 0} / ${t.ram_total_mib ?? 0} MiB</span></div>
          <div class="gauge-bar"><div class="gauge-fill" style="width:${ramPct}%"></div></div>
        </div>
        <div class="small-note">Disco /content: ${t.disk_used_gib ?? 0} / ${t.disk_total_gib ?? 0} GiB usados</div>
        <pre class="mt-6" style="font-size:10.5px;overflow-x:auto">${escapeHtml(t.ollama_ps || "")}</pre>
      `;
    } catch (err) {
      box.innerHTML = `<span class="warning-note">${escapeHtml(err.message)}</span>`;
    }
  });

  // --- Simulador & Entrada Manual ---
  document.getElementById("btn-simulate").addEventListener("click", async () => {
    const gpu = document.getElementById("sel-gpu").value;
    const modelId = document.getElementById("sel-model").value;
    const mins = parseInt(document.getElementById("inp-sim-min").value || "45", 10);
    try {
      const p = await api("/api/session/plan", "POST", {
        profile: inferProfileFromGpu(gpu),
        gpu,
        model_id: modelId,
        duration_minutes: mins,
      });
      document.getElementById("plan-output").innerHTML =
        `${p.viable ? "✅ Viável" : "⛔ Bloqueado"} · ${mins} min em ${p.gpu} ≈ <strong>${p.projected_ccu} CCU</strong> (máx ${p.max_allowed_minutes} min)`;
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("btn-manual-save").addEventListener("click", async () => {
    const v = parseFloat(document.getElementById("inp-manual-bal").value);
    if (Number.isNaN(v)) return;
    await api("/api/usage/manual", "POST", { balance_ccu: v });
    notify("Saldo manual registrado.");
    await loadOverview();
  });

  // --- Integrações (GitHub, Google Drive, Cloudflare, Colab e Agentes Externos) ---
  async function loadIntegrations() {
    try {
      const st = await api("/api/integrations/status");

      const cb = document.getElementById("int-colab-badge");
      cb.textContent = st.colab?.connected ? `${Number(st.colab.balance_ccu).toFixed(1)} CCU` : "Login Pendente";
      cb.className = `pill ${st.colab?.connected ? "pill-ok" : "pill-warn"}`;

      const gh = document.getElementById("int-gh-badge");
      gh.textContent = st.github?.connected ? `@${st.github.account || "conectado"}` : "Desconectado";
      gh.className = `pill ${st.github?.connected ? "pill-ok" : "pill-warn"}`;

      const gd = document.getElementById("int-gd-badge");
      gd.textContent = st.google_drive?.local_sync_available ? "Pasta local OK" : "Remoto";
      gd.className = `pill ${st.google_drive?.local_sync_available ? "pill-ok" : "pill-info"}`;

      const cf = document.getElementById("int-cf-badge");
      cf.textContent = st.cloudflare?.connected ? "Conectado" : (st.cloudflare?.installed ? "Pronto p/ Login" : "Ausente");
      cf.className = `pill ${st.cloudflare?.connected ? "pill-ok" : "pill-info"}`;

      const fb = document.getElementById("int-fb-badge");
      fb.textContent = st.firebase?.installed ? `v${st.firebase.version}` : "Ausente";
      fb.className = `pill ${st.firebase?.installed ? "pill-ok" : "pill-neutral"}`;
    } catch {}
  }

  document.querySelectorAll("[data-auth-provider]").forEach(btn => {
    btn.addEventListener("click", async () => {
      try {
        const res = await api("/api/integrations/auth", "POST", { provider: btn.dataset.authProvider });
        notify(res.message);
      } catch (err) {
        notify(err.message, true);
      }
    });
  });

  document.getElementById("btn-open-colab-web").addEventListener("click", async () => {
    try {
      const res = await api("/api/session/colab-url", "POST", {});
      if (res.url) window.open(res.url, "_blank", "noopener,noreferrer");
    } catch {
      window.open("https://colab.research.google.com/", "_blank", "noopener,noreferrer");
    }
  });

  document.getElementById("btn-gh-repos").addEventListener("click", async () => {
    const box = document.getElementById("gh-repos-box");
    box.classList.remove("hidden");
    box.innerHTML = `<span class="small-note">Carregando repositórios do GitHub...</span>`;
    try {
      const data = await api("/api/integrations/github/repos");
      const repos = data.repos || [];
      if (!repos.length) {
        box.innerHTML = `<span class="small-note">Nenhum repositório retornado.</span>`;
        return;
      }
      box.innerHTML = repos
        .map(r => `
          <div class="repo-row">
            <span title="${escapeHtml(r.description || "")}">${r.isPrivate ? "🔒" : "🌐"} ${escapeHtml(r.nameWithOwner)}</span>
            <button class="btn btn-xs btn-primary" data-clone-repo="${escapeHtml(r.nameWithOwner)}">Clonar em D:</button>
          </div>
        `)
        .join("");

      box.querySelectorAll("[data-clone-repo]").forEach(b => {
        b.addEventListener("click", async () => {
          if (isPrivate(currentThreadId)) return;
          b.disabled = true;
          const id = currentThreadId;
          b.textContent = "Clonando...";
          try {
            const res = await api("/api/integrations/github/clone", "POST", {
              repo_slug: b.dataset.cloneRepo,
              target_parent: "",
            });
            notify(`Repositório pronto em ${res.workspace_path}`);
            if (currentThreadId === id) await openWorkspace(res.workspace_path, false);
          } catch (err) {
            notify(err.message, true);
          } finally {
            b.disabled = false;
            b.textContent = "Abrir";
          }
        });
      });
    } catch (err) {
      box.innerHTML = `<span class="warning-note">${escapeHtml(err.message)}</span>`;
    }
  });

  document.querySelectorAll("[data-launch-agent]").forEach(btn => {
    btn.addEventListener("click", async () => {
      try {
        const res = await api("/api/integrations/launch-agent", "POST", {
          agent: btn.dataset.launchAgent,
          workspace: activeWorkspace,
          allow_protected: allowProtectedWs,
        });
        notify(res.message);
      } catch (err) {
        notify(err.message, true);
      }
    });
  });

  // Preferências numéricas por modelo. Nunca armazenar mensagens, caminhos ou fluxos.
  // Ficam no PC, para valerem também no celular.
  const preferences = id => overview?.model_settings?.[id] || {};
  const mediaSettings = id => Object.fromEntries(Object.entries(preferences(id)).filter(([k]) => k !== "drive_cache"));
  async function saveSettings(id, values) {
    overview.model_settings = (await api("/api/preferences/models", "POST", {model_id: id, values})).model_settings;
  }
  // Até a versão 1.4 os ajustes ficavam só nesta janela. Leva uma vez para o PC.
  async function migrateSettings() {
    const old = Object.keys(localStorage).filter(k => k.startsWith("studio-model-v1/") || k.startsWith("studio-drive-cache:"));
    for (const id of new Set(old.map(k => k.replace(/^studio-(model-v1\/|drive-cache:)/, "")))) {
      try {
        const values = JSON.parse(localStorage.getItem("studio-model-v1/" + id) || "{}");
        if (localStorage.getItem("studio-drive-cache:" + id) === "1") values.drive_cache = 1;
        if (modelById(id) && !overview.model_settings?.[id] && Object.keys(values).length) await saveSettings(id, values);
        localStorage.removeItem("studio-model-v1/" + id);
        localStorage.removeItem("studio-drive-cache:" + id);
      } catch { /* Tenta de novo na próxima abertura. */ }
    }
  }
  function chatSettings(id) {
    const {temperature, top_p, max_tokens} = preferences(id);
    return {temperature, top_p, max_tokens};
  }
  const fields = {
    temperature:["Temperatura",0,2,0.05], top_p:["Top P",0.01,1,0.01], max_tokens:["Saída máxima (tokens)",64,32768,1],
    steps:["Passos",1,150,1], cfg:["Escala CFG",0,30,0.1], width:["Largura",256,2048,16],
    height:["Altura",256,2048,16], seed:["Semente",0,4294967295,1],
    frames:["Quadros",9,161,4], fps:["Quadros/s",1,60,1]
  };
  let candidate;
  function drawSettings(reset=false) {
    el("catalog-status").textContent = "";
    const isChat = el("category").value === "Chat";
    candidate = [...overview.models, ...overview.media].find(m => m.id === el("catalog-model").value);
    el("model-form").hidden = !candidate;
    el("drive-options").hidden = isChat || !candidate;
    el("drive-cache").checked = !reset && !!candidate && useDrive(candidate.id);
    const box = el("model-card");
    box.replaceChildren();
    if (!candidate) { box.textContent = "Nenhum modelo nesta faixa. Desmarque o filtro de VRAM para ver todos."; return; }
    const m = candidate;
    const gpu = el("machine").value;
    const fit = m.min_free_vram_gib <= GPU_VRAM_GIB[gpu];
    box.textContent = (fit ? "Candidato para " : "Acima da VRAM de ") + gpu + " · " + m.min_free_vram_gib +
      " GiB livres estimados · " + m.quantization + "\n" + m.license + " · " + (m.tested_state === "untested" ? "Não testado" : m.tested_state) +
      "\nPesos de referência ≈ " + m.download_size_gb + " GB · " + (isChat ? "Ollama" : "Diffusers no Colab") +
      "\n" + (m.note || "") + (isChat ? " O supervisor limita a saída conforme a sessão." : " Ajustes opcionais. Os pesos ficam na máquina temporária.") + "\n";
    const ref = document.createElement("a");
    ref.href = m.official_source;
    ref.target = "_blank";
    ref.rel = "noopener noreferrer";
    ref.textContent = m.id + " · " + (m.revision_digest === "verify-on-pull" ? "Conferir ao baixar" : m.revision_digest.slice(0,12)) + " ↗";
    box.append(ref);
    const defaults = isChat ? {temperature:0.1,top_p:0.95,max_tokens:4096} : m.defaults;
    const saved = reset ? {} : preferences(m.id);
    el("params").replaceChildren();
    for (const [name,value] of Object.entries(defaults)) {
      const [caption,min,max,step] = fields[name];
      const label = document.createElement("label");
      label.textContent = caption;
      const input = document.createElement("input");
      Object.assign(input,{type:"number", name, min, max, step, required:true, value:saved[name] ?? value});
      label.append(input);
      el("params").append(label);
    }
    if (isChat) {
      const label = document.createElement("label");
      label.textContent = "Contexto ao conectar";
      const ctx = el("sel-ctx").cloneNode(true);
      ctx.removeAttribute("id");
      ctx.name = "context";
      ctx.value = String(saved.context || el("sel-ctx").value);
      label.append(ctx);
      el("params").append(label);
    }
  }
  function filterCatalog(preferred="") {
    const gpu = el("machine").value, type = el("category").value;
    const select = el("catalog-model");
    select.replaceChildren();
    const options = type === "Chat" ? overview.models : overview.media.filter(m => m.category === type);
    for (const m of options) {
      const fit = m.min_free_vram_gib <= GPU_VRAM_GIB[gpu];
      if (!fit && el("fits").checked) continue;
      select.add(new Option((fit ? "" : "⚠ ") + (m.name || m.id) + " · " + m.min_free_vram_gib + " GiB", m.id));
    }
    if (Array.from(select.options).some(o => o.value === preferred)) select.value = preferred;
    drawSettings();
  }
  el("open-models").onclick = () => {
    if (!overview) return;
    if (isPrivate(currentThreadId)) return notify("Ajustes persistentes disponíveis fora do chat privado.");
    el("machine").replaceChildren(...Array.from(el("sel-gpu").options, o => o.cloneNode(true)));
    el("machine").value = el("sel-gpu").value;
    el("category").value = selectedMedia()?.category || "Chat";
    el("fits").checked = false;
    el("adult-toggle").checked = overview.adult_enabled === true;
    filterCatalog(el("sel-model").value);
    el("catalog").showModal();
  };
  // Cadastro local: nome e data de nascimento, guardados só neste PC (cifrados no Windows).
  function askProfile() {
    return new Promise(resolve => {
      const dlg = el("profile-dialog");
      el("profile-error").textContent = "";
      el("profile-save").onclick = async ev => {
        ev.preventDefault();
        try {
          await api("/api/profile", "POST", { name: el("profile-name").value, birth_date: el("profile-birth").value });
          dlg.close(); resolve(true);
        } catch (err) { el("profile-error").textContent = err.message; }
      };
      dlg.onclose = () => resolve(false);
      dlg.showModal();
    });
  }
  async function enableAdult() {
    if (!overview?.adult?.profile_adult) {
      if (!await askProfile()) throw new Error("Cadastro não preenchido.");
    }
    return api("/api/preferences/adult", "POST", { enabled: true });
  }
  el("adult-toggle").onchange = async e => {
    const enabled = e.target.checked;
    try {
      if (enabled) await enableAdult();
      else await api("/api/preferences/adult", "POST", { enabled: false });
      await loadOverview();
      filterCatalog(el("catalog-model").value);
      notify(enabled ? "Modelos uncensored liberados neste PC." : "Modelos uncensored ocultos.");
    } catch (err) { e.target.checked = !enabled; notify(err.message, true); }
  };
  el("adult-password").onclick = async () => {
    const hasPw = overview?.adult?.password_set;
    const current = hasPw ? prompt("Senha atual dos modelos uncensored:") : "";
    if (hasPw && current === null) return;
    const next = prompt(hasPw ? "Nova senha (deixe vazio para remover a senha):" : "Crie uma senha para abrir os modelos uncensored (mínimo 4 caracteres):");
    if (next === null) return;
    try {
      await api("/api/preferences/adult/password", "POST", { new: next, current: current || "" });
      await loadOverview();
      notify(next ? "Senha dos modelos uncensored salva." : "Senha dos modelos uncensored removida.");
    } catch (err) { notify(err.message, true); }
  };
  async function ensureAdultUnlocked(modelId) {
    const all = [...(overview?.models || []), ...(overview?.media || [])];
    const m = all.find(x => x.id === modelId);
    if (!m?.adult || !overview?.adult?.password_set || overview.adult.unlocked) return true;
    const pw = prompt("Este modelo é uncensored e está protegido por senha. Digite a senha:");
    if (pw === null) return false;
    try { await api("/api/preferences/adult/unlock", "POST", { password: pw }); await loadOverview(); return true; }
    catch (err) { notify(err.message, true); return false; }
  }
  let lastModelChoice = "";
  el("sel-model").addEventListener("change", async () => {
    const chosen = el("sel-model").value;
    if (await ensureAdultUnlocked(chosen)) lastModelChoice = chosen;
    else if (lastModelChoice) { el("sel-model").value = lastModelChoice; updateCompatibilityHint(); }
  });
  for (const id of ["machine","category","fits"]) el(id).onchange = () => filterCatalog(el("catalog-model").value);
  el("catalog-model").onchange = () => drawSettings();
  el("reset-model").onclick = () => drawSettings(true);
  const formValues = () => Object.fromEntries(Array.from(new FormData(el("model-form")), ([k,v]) => [k,Number(v)]));
  el("model-form").onsubmit = async e => {
    e.preventDefault();
    const values = formValues();
    if (candidate.category && el("drive-cache").checked) values.drive_cache = 1;
    try { await saveSettings(candidate.id, values); }
    catch (err) { el("catalog-status").textContent = err.message; return; }
    if (!overview.active_session) el("sel-gpu").value = el("machine").value;
    el("sel-model").value = candidate.id;
    if (!candidate.category) el("sel-ctx").value = values.context;
    populateModelsForGpu();
    el("catalog").close();
    notify("Ajustes salvos para " + (candidate.name || candidate.id) + ".");
  };
  function restoreContext() {
    const ctx = preferences(el("sel-model").value).context;
    if (ctx) el("sel-ctx").value = ctx;
  }
  el("sel-model").addEventListener("change",restoreContext);
  el("sel-gpu").addEventListener("change",restoreContext);
  window.addEventListener("pywebviewready", () => {
    const win = window.pywebview.api;
    el("window-buttons").classList.remove("hidden");
    document.querySelectorAll("[data-win]").forEach(b => b.onclick = () => win.control(b.dataset.win));
    function drag(node,side) {
      node.onpointerdown = e => {
        if (e.button !== 0) return;
        node.setPointerCapture(e.pointerId);
        const x = window.screenX, y = window.screenY, w = innerWidth, h = innerHeight;
        let next, updating = false;
        async function flush() {
          if (updating) return;
          updating = true;
          try {
            while (next) {
              const args = next;
              next = null;
              await win.adjust(...args);
            }
          } finally { updating = false; }
        }
        node.onpointermove = m => {
          if (!node.hasPointerCapture(m.pointerId)) return;
          const dx = m.screenX - e.screenX, dy = m.screenY - e.screenY;
          const width = w + (side.includes("w") ? -dx : side.includes("e") ? dx : 0);
          const height = h + (side.includes("n") ? -dy : side.includes("s") ? dy : 0);
          next = [side,x+dx,y+dy,width,height];
          flush();
        };
        node.onlostpointercapture = () => { node.onpointermove = null; };
      };
    }
    for (const zone of document.querySelectorAll(".drag-area,.brand-cluster")) {
      zone.ondblclick = () => win.control("toggle");
      drag(zone,"move");
    }
    for (const side of ["w","e","n","nw","ne","s","sw","se"]) {
      const edge = document.createElement("div");
      edge.className = "resize-edge " + side;
      drag(edge,side);
      document.body.append(edge);
    }
  });


  // --- Conta do Google Colab (login oficial do CLI por botão) ---
  let colabAccount = null;
  function drawColabAccount(acc) {
    colabAccount = acc || colabAccount || { state: "unknown" };
    const a = colabAccount;
    const btn = el("btn-colab-account");
    const signedIn = a.state === "signed_in";
    btn.textContent = signedIn ? (a.email_masked || "Conta conectada") : (a.state === "pending" ? "Login em andamento…" : "Entrar no Colab");
    btn.classList.toggle("btn-primary", !signedIn);
    btn.classList.toggle("btn-secondary", signedIn);
    el("colab-signed-in").hidden = !signedIn;
    el("colab-signed-out").hidden = signedIn;
    el("colab-email").textContent = a.email_masked || "conta sem e-mail informado";
    const pending = a.state === "pending";
    el("colab-code").disabled = !pending;
    el("colab-confirm").disabled = !pending;
    el("colab-cancel").disabled = !pending;
    el("colab-link-row").hidden = !(pending && a.login_url);
    el("colab-status").textContent = a.message || "";
  }
  const fmtCcu = v => v === null || v === undefined ? "—" :
    Number(v).toLocaleString("pt-BR", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  async function drawColabStats() {
    const box = el("colab-stats");
    if (colabAccount?.state !== "signed_in") { box.innerHTML = ""; return; }
    try {
      const st = await api("/api/colab/account/stats?hours=48");
      const hours = st.hourly || [];
      const peak = Math.max(0.0001, ...hours.map(h => Math.max(Number(h.estimated_ccu), Number(h.observed_ccu))));
      const bars = hours.map(h => {
        const v = Math.max(Number(h.estimated_ccu), Number(h.observed_ccu));
        const when = new Date(h.hour_utc).toLocaleString("pt-BR", { day: "2-digit", hour: "2-digit" });
        return `<div class="hour-bar" title="${escapeHtml(when)} · ${fmtCcu(v)} CCU · até ${fmtCcu(h.max_rate_ccu_per_hour)} CCU/h"
          style="height:${Math.max(2, Math.round(40 * v / peak))}px"></div>`;
      }).join("");
      box.innerHTML = `
        <div class="stats-grid">
          <div><strong>Acesso ao Colab</strong><br>${st.colab_access ? "Sim" : "Ainda sem leitura de saldo"}</div>
          <div><strong>Plano</strong><br>${st.has_paid_ccus ? "Com CCUs pagos" : "Sem CCUs pagos"}</div>
          <div><strong>Saldo</strong><br>${fmtCcu(st.balance_ccu)} CCU</div>
          <div><strong>Gasto agora</strong><br>${fmtCcu(st.rate_ccu_per_hour)} CCU/h · ${st.active_machines ?? 0} máquina(s)</div>
          <div><strong>Últimos 30 dias</strong><br>${fmtCcu(st.cycle_consumed_ccu)} CCU</div>
          <div><strong>Lido em</strong><br>${st.sampled_at_utc ? new Date(st.sampled_at_utc).toLocaleString("pt-BR") : "—"}</div>
        </div>
        <div class="hour-chart" aria-label="Consumo por hora nas últimas 48 horas">${bars || "<em>Sem uso registrado nas últimas 48 horas.</em>"}</div>
        <p class="small-note">${escapeHtml(st.plan_note)} O gráfico mostra o consumo registrado pelo Studio.</p>
        ${(st.hourly || []).filter(h => Number(h.unattributed_ccu) > 0).map(h =>
          `<p class="small-note">O saldo caiu ${fmtCcu(h.unattributed_ccu)} CCUs entre leituras sem sessão identificada. Essa diferença ficou fora do consumo do projeto. O Google não informou a causa.</p>`
        ).join("")}`;
    } catch (err) { box.textContent = err.message; }
  }
  async function checkColabAccount() {
    try { drawColabAccount(await api("/api/colab/account/check", "POST", {})); }
    catch (err) { drawColabAccount({ state: "unknown", message: err.message }); }
  }
  el("btn-colab-account").onclick = async () => {
    el("colab-login").showModal();
    drawColabAccount(await api("/api/colab/account").catch(() => colabAccount));
    drawColabStats();
  };
  el("colab-start").onclick = async () => {
    el("colab-status").textContent = "Abrindo o login do Google…";
    try {
      const a = await api("/api/colab/login/start", "POST", {});
      drawColabAccount(a);
      if (a.state === "signed_in") { notify("Conta do Colab conectada."); await loadOverview(); }
      else el("colab-code").focus();
    } catch (err) { el("colab-status").textContent = err.message; }
  };
  el("colab-open-link").onclick = e => {
    e.preventDefault();
    const url = colabAccount?.login_url || "";
    if (url.startsWith("https://accounts.google.com/o/oauth2/auth?")) window.open(url, "_blank", "noopener");
  };
  el("colab-confirm").onclick = async () => {
    const code = el("colab-code").value.trim();
    if (!code) return;
    el("colab-confirm").disabled = true;
    el("colab-status").textContent = "Confirmando com o Google…";
    try {
      const a = await api("/api/colab/login/code", "POST", { code });
      el("colab-code").value = "";
      drawColabAccount(a);
      if (a.state === "signed_in") { notify("Conta do Colab conectada: " + (a.email_masked || "ok")); await loadOverview(); drawColabStats(); }
    } catch (err) {
      el("colab-status").textContent = err.message;
      drawColabAccount(await api("/api/colab/account").catch(() => colabAccount));
    }
  };
  el("colab-cancel").onclick = async () => drawColabAccount(await api("/api/colab/login/cancel", "POST", {}));
  el("colab-recheck").onclick = checkColabAccount;
  el("colab-logout").onclick = async () => {
    if (!confirm("Sair da conta do Colab neste PC? Para usar de novo, será preciso entrar com uma conta do Google.")) return;
    try {
      drawColabAccount(await api("/api/colab/logout", "POST", {}));
      notify("Você saiu da conta do Colab neste PC.");
      await loadOverview();
    } catch (err) { el("colab-status").textContent = err.message; notify(err.message, true); }
  };


  // --- Onde o modelo roda (Colab é o padrão) ---
  let engineInfo = null;
  const engineTarget = () => document.querySelector('input[name="engine-target"]:checked')?.value || "colab";
  function drawEngine() {
    const e = engineInfo.engine || { target: "colab" };
    document.querySelectorAll('input[name="engine-target"]').forEach(r => { r.checked = r.value === e.target; });
    const prov = el("engine-provider");
    prov.replaceChildren(...(engineInfo.providers || []).map(p =>
      new Option(p.name + (p.saved ? " · chave …" + p.last4 : " · sem chave"), p.id)));
    if (e.provider) prov.value = e.provider;
    el("engine-model").value = e.model || "";
    el("engine-ssh-user").value = e.ssh?.user || "";
    el("engine-ssh-host").value = e.ssh?.host || "";
    el("engine-ssh-port").value = e.ssh?.port || 22;
    el("engine-ssh-key").value = e.ssh?.key || "";
    const gpus = engineInfo.local_gpus || [];
    const fits = (engineInfo.local_fit || []).filter(f => f.mode !== "nao_cabe");
    el("engine-local-info").textContent = gpus.length
      ? "Placa detectada: " + gpus.map(g => `${g.name} (${g.vram_free_gib} GiB livres)`).join(", ") +
        ". Cabem: " + (fits.map(f => f.id + (f.mode === "cpu_lento" ? " (lento)" : "")).join(", ") || "nenhum")
      : "Sem placa NVIDIA: só modelos pequenos, devagar, pelo processador. " +
        "Cabem: " + (fits.map(f => f.id).join(", ") || "nenhum");
  }
  async function loadEngines() { engineInfo = await api("/api/engines"); drawEngine(); }
  // ---------- Sobre e atualização ----------
  let aboutTimer = null;
  function drawAbout(a, available) {
    el("about-version").textContent = a.version;
    const rel = a.release, st = a.state || {};
    const show = (id, on) => el(id).classList.toggle("hidden", !on);
    el("about-notes").hidden = !(rel && available && rel.notes);
    if (rel && rel.notes) el("about-notes").textContent = rel.notes;
    show("about-download", !!(available && a.installed && st.phase !== "downloading" && st.phase !== "ready"));
    show("about-install", st.phase === "ready");
    let msg = "As atualizações vêm do portal de apps da Smells Like Tech, com SHA-256 conferido antes de instalar.";
    if (rel && !available) msg = "Você está na versão mais recente (" + rel.version + ").";
    if (rel && available) msg = "Versão " + rel.version + " disponível (" + (rel.size / 1048576).toFixed(0) + " MB)." +
      (a.installed ? "" : " Este Studio roda de um checkout do Git: atualize com git pull.");
    if (st.phase === "downloading") msg = "Baixando… " + Math.floor(100 * st.done / Math.max(1, st.total)) + "%";
    if (st.phase === "ready") msg = "Atualização baixada e conferida. O Studio fecha, instala e abre de novo.";
    if (st.phase === "error") msg = st.error;
    el("about-status").textContent = msg;
    clearTimeout(aboutTimer);
    if (st.phase === "downloading") aboutTimer = setTimeout(async () => drawAbout(await api("/api/about"), true), 1000);
  }
  el("open-about").onclick = async () => {
    el("about-dialog").showModal();
    try { drawAbout(await api("/api/about"), false); } catch (err) { report(err); }
  };
  el("about-portal").onclick = () => api("/api/about/portal", "POST", {}).catch(report);
  el("about-check").onclick = async () => {
    el("about-status").textContent = "Consultando o portal…";
    try { const a = await api("/api/update/check", "POST", {}); drawAbout(a, a.available); }
    catch (err) { el("about-status").textContent = err.message; }
  };
  el("about-download").onclick = async () => {
    try { drawAbout(await api("/api/update/download", "POST", {}), true); } catch (err) { report(err); }
  };
  el("about-install").onclick = async () => {
    if (!confirm("O Studio vai fechar, instalar a atualização e abrir de novo. Continuar?")) return;
    try {
      await api("/api/update/install", "POST", {});
      el("about-status").textContent = "Instalando… o Studio abre de novo sozinho em instantes.";
    } catch (err) { report(err); }
  };

  el("open-engines").onclick = async () => {
    el("engine-status").textContent = "";
    el("engine-dialog").showModal();
    try { await loadEngines(); } catch (err) { el("engine-status").textContent = err.message; }
  };
  el("engine-keys-page").onclick = () => api("/api/engines/keys-page?provider=" + encodeURIComponent(el("engine-provider").value), "POST", {}).catch(report);
  el("engine-key-save").onclick = async () => {
    const key = el("engine-key").value.trim();
    if (!key) return;
    try {
      await api("/api/engines/api-key", "POST", { provider: el("engine-provider").value, key });
      el("engine-key").value = "";
      await loadEngines();
      el("engine-status").textContent = "Chave salva neste PC, cifrada no Windows.";
    } catch (err) { el("engine-status").textContent = err.message; }
  };
  el("engine-key-delete").onclick = async () => {
    if (!confirm("Apagar a chave deste provedor deste PC?")) return;
    try {
      await api("/api/engines/api-key?provider=" + encodeURIComponent(el("engine-provider").value), "DELETE");
      await loadEngines();
      el("engine-status").textContent = "Chave apagada.";
    } catch (err) { el("engine-status").textContent = err.message; }
  };
  el("engine-list-models").onclick = async () => {
    el("engine-status").textContent = "Consultando os modelos que a chave enxerga…";
    try {
      const r = await api("/api/engines/provider-models?provider=" + encodeURIComponent(el("engine-provider").value));
      el("engine-model-list").replaceChildren(...r.models.map(m => new Option(m, m)));
      el("engine-status").textContent = r.models.length + " modelos disponíveis. Comece a digitar para escolher.";
    } catch (err) { el("engine-status").textContent = err.message; }
  };
  el("engine-save").onclick = async () => {
    const target = engineTarget();
    if (target !== "colab" && !await ensureAdultUnlocked(el("engine-model").value.trim())) return;
    if (target === "api" && !confirm("O uso pela API é cobrado na conta do provedor, à parte dos CCUs. Usar esta opção?")) return;
    if (target === "ssh" && !confirm("O servidor por SSH é cobrado pelo provedor dele, à parte dos CCUs. O Studio não liga nem desliga o servidor. Usar esta opção?")) return;
    try {
      await api("/api/engines/select", "POST", {
        target, model: el("engine-model").value.trim(), provider: el("engine-provider").value,
        ssh_host: el("engine-ssh-host").value.trim(), ssh_user: el("engine-ssh-user").value.trim(),
        ssh_port: Number(el("engine-ssh-port").value) || 22, ssh_key: el("engine-ssh-key").value.trim(),
      });
      await loadEngines();
      el("engine-status").textContent = target === "colab" ? "Usando o Google Colab com CCUs." : "Opção salva. Ela vale quando não há máquina do Colab conectada.";
    } catch (err) { el("engine-status").textContent = err.message; }
  };


  // --- ai-memory ---
  async function drawMemory() {
    try {
      const st = await api("/api/memory/status");
      const badge = el("memory-badge");
      badge.textContent = !st.installed ? "Não instalado" : (st.server_running ? "Servidor ligado" : "Instalado");
      el("btn-memory-install").classList.toggle("hidden", st.installed);
      el("btn-memory-setup").disabled = !st.installed;
      el("memory-enabled").disabled = !st.installed;
      el("memory-enabled").checked = !!st.enabled;
    } catch (err) { el("memory-badge").textContent = "Erro"; }
  }
  el("btn-memory-install").onclick = async () => {
    if (!confirm("Baixar a versão oficial do ai-memory para Windows (GitHub do Fábio Akita), conferir o SHA-256 e instalar na sua pasta de programas do usuário? Não precisa de administrador.")) return;
    try { await api("/api/memory/install", "POST", { confirmed: true }); notify("ai-memory instalado. Agora clique em Configurar agentes."); }
    catch (err) { notify(err.message, true); }
    drawMemory();
  };
  el("btn-memory-setup").onclick = () => api("/api/memory/setup", "POST", {})
    .then(() => notify("Janela do ai-memory setup aberta. Siga as perguntas dela.")).catch(report);
  el("memory-enabled").onchange = async e => {
    try { await api("/api/memory/enable", "POST", { enabled: e.target.checked }); notify(e.target.checked ? "Memória ligada nos agentes e no chat." : "Memória desligada."); }
    catch (err) { e.target.checked = !e.target.checked; notify(err.message, true); }
  };
  el("btn-int-colab-account").onclick = () => el("btn-colab-account").click();


  // --- PC e celular juntos (Google Drive, pasta oculta do app) ---
  async function drawSync() {
    try {
      const st = await api("/api/sync/status");
      const g = st.google || {};
      el("btn-google-login").classList.toggle("hidden", !!g.signed_in);
      el("btn-google-login").disabled = !g.configured || !el("google-code").classList.contains("hidden");
      el("btn-google-logout").classList.toggle("hidden", !g.signed_in);
      el("sync-enabled").checked = !!st.enabled;
      el("sync-enabled").disabled = el("sync-mirror").disabled = !g.signed_in;
      el("sync-mirror").checked = !!st.mirror_chats;
      if (st.phone?.last_error) {
        el("sync-badge").textContent = st.running ? "Sem conexão" : "Pausado";
        el("sync-phone").textContent = st.phone.last_error;
        return;
      }
      el("sync-badge").textContent = !g.configured ? "Não configurado" : !g.signed_in ? "Sem conta" :
        (st.running ? (st.phone.online ? "Celular ligado" : "Celular desligado") : "Pausado");
      const ph = st.phone?.state || {};
      const jobs = (ph.jobs || []).filter(j => j.active);
      el("sync-phone").textContent = g.signed_in ? ("Conta " + (g.email_masked || "") + ". " +
        (st.running ? (st.phone.online ? ("No celular: " + (jobs.length ? jobs.map(j => j.detail || j.thread_id).join("; ") : "nenhum trabalho em andamento") + ".")
          : "Celular desligado ou sem o app aberto.") : "")) : (g.configured ? "" : "Este build não tem o cliente OAuth do Google configurado.");
    } catch (err) { el("sync-badge").textContent = "Erro"; }
  }
  el("btn-google-login").onclick = async () => {
    el("btn-google-login").disabled = true;
    try {
      const r = await api("/api/google/login", "POST", {});
      const box = el("google-code");
      box.classList.remove("hidden");
      box.textContent = "Conclua o login no navegador do Windows e volte ao Studio.";
      const until = Date.now() + (r.expires_in || 300) * 1000;
      while (Date.now() < until) {
        await new Promise(res => setTimeout(res, 5000));
        const p = await api("/api/google/login/poll", "POST", {});
        if (p.state === "signed_in") { box.classList.add("hidden"); notify("Conta Google conectada ao Studio."); drawSync(); return; }
      }
      throw new Error("O login expirou. Clique em Entrar de novo.");
    } catch (err) { notify(err.message, true); el("google-code").classList.add("hidden"); }
    drawSync();
  };
  el("btn-google-logout").onclick = async () => {
    if (!confirm("Sair da conta Google do Studio? A sincronização com o celular para.")) return;
    await api("/api/google/logout", "POST", {}).catch(report);
    drawSync();
  };
  el("sync-enabled").onchange = async e => {
    try { await api("/api/sync/enable", "POST", { enabled: e.target.checked }); }
    catch (err) { e.target.checked = !e.target.checked; notify(err.message, true); }
    drawSync();
  };
  el("sync-mirror").onchange = async e => {
    try { await api("/api/sync/mirror", "POST", { enabled: e.target.checked }); }
    catch (err) { e.target.checked = !e.target.checked; notify(err.message, true); }
  };
  setInterval(() => { if (!document.hidden) drawSync(); }, 20000);

  // Inicialização
  (async () => {
    await loadOverview().catch(report);
    checkColabAccount();
    await migrateSettings();
    restoreContext();
    const compact = matchMedia("(max-width: 1150px)");
    const collapse = () => {
      if (compact.matches && !el("inspector-pane").classList.contains("hidden")) el("btn-toggle-inspector").click();
    };
    collapse();
    compact.addEventListener("change", collapse);
    syncComposer();
    const threadsReady = loadThreads().catch(report);
    await loadProjectsList().catch(report);
    if (activeWorkspace && !currentThreadId) await openWorkspace(activeWorkspace, false);
    await threadsReady;
    await loadIntegrations();
    drawMemory();
    drawSync();
  })();
})();
