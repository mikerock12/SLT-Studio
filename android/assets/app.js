"use strict";
// Interface local do SLT Studio. Toda chamada ao PC passa pela ponte Java (Hub),
// que fixa o certificado do PC e anexa o token guardado no Android Keystore.
(() => {
  const $ = id => document.getElementById(id);
  const waiting = new Map();
  let seq = 0;

  window.hubDone = (id, status, body) => {
    const cb = waiting.get(id);
    if (!cb) return;
    waiting.delete(id);
    let data = {};
    try { data = body ? JSON.parse(body) : {}; } catch { data = {error: body}; }
    cb(status, data);
  };

  function call(method, path, body) {
    return new Promise((resolve, reject) => {
      const id = "r" + (++seq);
      waiting.set(id, (status, data) => {
        if (status >= 200 && status < 300) return resolve(data);
        const msg = typeof data.detail === "string" ? data.detail : data.error || data.message ||
          (status === 401 ? "Este celular não está mais pareado." : "Erro " + status);
        const err = new Error(msg);
        err.status = status;
        reject(err);
      });
      Hub.request(id, method, path, body ? JSON.stringify(body) : null);
    });
  }

  // Mesmas rotas do painel do PC, limitadas pela lista de liberação da ponte.
  const pc = (method, path, body) => call(method, "/m/pc/" + path, body);
  const make = (tag, props = {}, ...kids) => {
    const node = Object.assign(document.createElement(tag), props);
    node.append(...kids);
    return node;
  };
  const S = SltShared;
  function sheet(title, ...nodes) {
    $("sheet-title").textContent = title;
    $("sheet-body").replaceChildren(...nodes);
    if (!$("sheet").open) $("sheet").showModal();
  }
  $("sheet-close").onclick = () => $("sheet").close();

  let toastTimer;
  function toast(msg, bad = false) {
    const t = $("toast");
    t.textContent = msg;
    t.className = "toast" + (bad ? " err" : "");
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.hidden = true, bad ? 7000 : 3500);
  }
  const fail = err => {
    toast(err.message, true);
    if (err.status === 401) { Hub.unpair(); show("pair"); }
  };

  const nf = (n, d = 2) => Number(n).toLocaleString("pt-BR", {minimumFractionDigits: d, maximumFractionDigits: d});
  const gb = n => nf(n / 1024 ** 3);
  const clock = s => {
    s = Math.max(0, Math.round(s));
    const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), r = s % 60;
    return (h ? h + "h " : "") + (h || m ? m + "m " : "") + r + "s";
  };

  // ---------- navegação ----------
  let screen = "";
  function show(name) {
    screen = name;
    for (const s of ["pair", "home", "chats", "chat", "settings", "sync"]) $("screen-" + s).hidden = s !== name;
    const paired = JSON.parse(Hub.info()).paired;
    $("tabs").hidden = name === "pair" || (name === "sync" && !paired);
    $("btn-sync-back").hidden = paired;
    const tab = name === "chat" ? "chats" : name;
    document.querySelectorAll("#tabs button").forEach(b => b.classList.toggle("active", b.dataset.screen === tab));
    if (name === "chats") loadThreads();
    if (name === "sync") syncOpen();
    if (name === "settings") {
      const info = JSON.parse(Hub.info());
      $("paired-to").textContent = info.host + ":" + info.port;
      $("new-host").value = info.host;
      $("about-version").textContent = JSON.parse(Hub.aboutInfo()).version;
      loadPcSettings();
    }
    window.scrollTo(0, 0);
  }
  document.querySelectorAll("#tabs button").forEach(b => b.onclick = () => show(b.dataset.screen));
  window.hubBack = () => {
    if ($("sheet").open) { $("sheet").close(); return true; }
    if (screen === "chat") { show("chats"); return true; }
    if (screen === "sync" && !JSON.parse(Hub.info()).paired) { show("pair"); return true; }
    if (screen && screen !== "home" && screen !== "pair") { show("home"); return true; }
    return false;
  };

  // ---------- pareamento ----------
  $("pair-code").addEventListener("input", e => {
    const raw = e.target.value.toUpperCase().replace(/[^0-9A-Z]/g, "").slice(0, 10);
    e.target.value = raw.length > 5 ? raw.slice(0, 5) + "-" + raw.slice(5) : raw;
  });
  $("btn-pair").onclick = () => {
    const host = $("pair-host").value.trim(), port = Number($("pair-port").value) || 8766;
    const code = $("pair-code").value.trim();
    if (!/^\d{1,3}(\.\d{1,3}){3}$/.test(host)) return toast("Digite o endereço IPv4 mostrado no PC.", true);
    if (code.replace("-", "").length !== 10) return toast("O código tem 10 caracteres.", true);
    const btn = $("btn-pair");
    btn.disabled = true;
    btn.textContent = "Pareando…";
    const id = "p" + (++seq);
    waiting.set(id, (status, data) => {
      btn.disabled = false;
      btn.textContent = "Parear";
      if (status === 200) {
        $("pair-code").value = "";
        toast("Pareado com o PC.");
        start();
      } else toast(data.detail || data.error || "Falha no pareamento.", true);
    });
    Hub.pair(id, host, port, code, JSON.parse(Hub.info()).device);
  };

  // ---------- início ----------
  let models = [], settings = {}, status = null, planId = null;
  const media = () => models.find(m => m.id === $("sel-model").value);

  async function loadModels() {
    const res = await call("GET", "/m/models");
    models = res.models;
    settings = res.settings || {};
    const sel = $("sel-model");
    sel.replaceChildren();
    for (const cat of ["Imagem", "Vídeo", "Chat"]) {
      const group = document.createElement("optgroup");
      group.label = cat === "Chat" ? "Código e chat" : cat;
      for (const m of models.filter(x => x.category === cat)) {
        const o = document.createElement("option");
        o.value = m.id;
        o.textContent = m.name;
        group.append(o);
      }
      sel.append(group);
    }
    $("sel-gpu").replaceChildren(...res.gpus.map(g => Object.assign(document.createElement("option"), {value: g, textContent: g})));
    drawMemory();
    syncModel();
  }

  // Na primeira abertura mostra o modelo que já está ativo na GPU.
  let shownActive = false;
  function syncModel() {
    if (!shownActive && status?.session && models.length) {
      shownActive = true;
      if (models.some(x => x.id === status.session.model_id)) $("sel-model").value = status.session.model_id;
    }
    const m = media();
    planId = null;
    $("plan").hidden = $("btn-start").hidden = true;
    drawModel(m);
    const active = status?.session;
    $("btn-switch").hidden = !active || active.model_id === m?.id;
    $("btn-plan").hidden = $("gpu-label").hidden = !!active;
  }
  function modelLabel(button, m, prefix = "") {
    button.replaceChildren(make("span", {className: "model-name", textContent: prefix + (m ? m.name : "Escolha um modelo")}),
      make("span", {className: "model-icons", textContent: m ? S.icons(m) : ""}));
  }
  function modelDetails(m) {
    const rows = S.reads(m).list.map(r => make("div", {className: "read-row" + (r.on ? "" : " off"), textContent: r.icon + " " + r.name + ": " + r.text}));
    const list = make("dl");
    for (const [k, v] of S.details(m)) list.append(make("dt", {textContent: k}), make("dd", {textContent: v}));
    return [...rows, list, ...(m.gated ? [make("small", {className: "muted", textContent: "O acesso no Hugging Face é configurado no Studio do PC."})] : []),
      ...(m.note ? [make("small", {className: "muted", textContent: m.note})] : [])];
  }
  let drawnModel = "";
  function drawModel(m, force = false) {
    if (!m || (drawnModel === m.id && !force)) return;
    drawnModel = m.id;
    modelLabel($("model-button"), m);
    $("model-info").replaceChildren(...modelDetails(m));
    drawSettings(m);
  }
  function pickModel(onPick) {
    const s = status?.session;
    const live = s?.vram_total_mib ? {vram: s.vram_total_mib / 1024, ram: s.ram_total_mib ? s.ram_total_mib / 1024 : 0} : null;
    const nodes = [];
    for (const cat of ["Chat", "Imagem", "Vídeo"]) {
      nodes.push(make("h3", {textContent: cat === "Chat" ? "Código e chat" : cat}));
      for (const m of models.filter(x => x.category === cat)) {
        const fit = S.fit(m, $("sel-gpu").value, !!$("sel-ram").value, live);
        const row = make("button", {type: "button", className: "model-row"},
          make("span", {className: "model-name", textContent: m.name}),
          make("span", {className: "model-icons", textContent: S.icons(m)}),
          make("small", {className: fit.ok ? "muted" : "warn", textContent: (fit.ok ? "" : "⚠ ") + fit.text}));
        row.onclick = () => { $("sheet").close(); onPick(m); };
        nodes.push(row);
      }
    }
    sheet("Modelos", make("p", {className: "muted small", textContent: "👁 lê imagens · 📄 lê documentos de texto. Nenhum modelo do catálogo lê vídeos."}), ...nodes);
  }
  $("model-button").onclick = () => pickModel(m => { $("sel-model").value = m.id; syncModel(); });
  $("chat-model").onclick = () => pickModel(m => {
    $("sel-model").value = m.id;
    syncModel();
    show("home");
    if (status?.session && status.session.model_id !== m.id) toast("Toque em Ativar na GPU atual para trocar.");
  });

  // Os ajustes ficam no PC e valem nos dois aparelhos.
  const FIELDS = {temperature: "Temperatura", top_p: "Top P", max_tokens: "Saída máxima (tokens)", context: "Contexto (tokens)",
    steps: "Passos", cfg: "Escala CFG", width: "Largura", height: "Altura", seed: "Semente", frames: "Quadros", fps: "Quadros/s"};
  function drawSettings(m, values = settings[m.id] || {}) {
    $("settings-form").replaceChildren(...Object.entries(m.defaults || {}).filter(([k]) => FIELDS[k]).map(([k, v]) =>
      make("label", {textContent: FIELDS[k]}, make("input", {name: k, type: "number", step: "any", inputMode: "decimal", value: values[k] ?? v}))));
  }
  async function saveModelSettings(values) {
    const m = media();
    try {
      settings = (await pc("POST", "preferences/models", {model_id: m.id, values})).model_settings;
      drawSettings(m);
      toast(Object.keys(values).length ? "Ajustes salvos no PC." : "Ajustes de volta ao padrão.");
    } catch (err) { fail(err); }
  }
  $("btn-settings-save").onclick = () => {
    const values = Object.fromEntries([...$("settings-form").querySelectorAll("input")].map(i => [i.name, Number(i.value)]));
    if ([...$("settings-form").querySelectorAll("input")].some(i => i.value === "" || !Number.isFinite(Number(i.value)))) return toast("Preencha todos os ajustes com números.", true);
    saveModelSettings(values);
  };
  $("btn-settings-reset").onclick = () => saveModelSettings({});
  $("settings-form").onsubmit = e => { e.preventDefault(); $("btn-settings-save").click(); };

  $("sel-model").onchange = syncModel;
  const drawMemory = () => S.memoryOptions($("sel-ram"), $("sel-gpu").value, ["", "1"]);
  $("sel-gpu").onchange = $("sel-ram").onchange = () => { drawMemory(); planId = null; $("btn-start").hidden = $("plan").hidden = true; };

  function paintStatus(st) {
    status = st;
    const b = st.budget || {};
    $("bal").textContent = b.observed_balance_ccu != null ? nf(b.observed_balance_ccu) + " CCU" : "—";
    $("rate").textContent = b.observed_rate_ccu_per_hour != null ? nf(b.observed_rate_ccu_per_hour) + " CCU/h" : "desconhecida";
    $("fresh").textContent = (b.freshness || "sem leitura") + (b.sampled_at_local ? " · " + b.sampled_at_local : "");
    const p = st.progress || {};
    const busy = ["connecting", "switching_model"].includes(p.state);
    const s = st.session;
    $("session-text").textContent = s ? `${s.gpu || "GPU"} · ${s.model_id}` : busy ? "Conectando…" : "Nenhuma GPU conectada.";
    $("session-actions").hidden = !s || busy;
    $("progress").hidden = !busy;
    const cv = S.connection(p);
    if (busy) {
      $("p-detail").textContent = p.detail || "";
      $("p-fill").style.width = cv.percent === null ? "100%" : cv.percent + "%";
      $("p-fill").className = cv.percent === null ? "waiting" : "";
      $("p-pct").textContent = cv.percent === null ? "Etapa " + cv.headline : cv.headline + " do download";
      $("p-eta").textContent = cv.eta;
      $("p-signal").textContent = ["Tempo: " + S.clock(p.elapsed_seconds), cv.signal, cv.machine].filter(Boolean).join(" · ");
      $("p-steps").replaceChildren(...(p.steps || []).map(x => make("li", {className: x.status === "done" ? "done" : x.status === "active" ? "now" : ""},
        make("span", {textContent: (x.status === "done" ? "✓ " : x.status === "active" ? "● " : x.status === "error" ? "✕ " : "○ ") + x.label}))));
      const has = p.bytes_total > 0;
      $("p-bytes").textContent = has ? `${gb(p.bytes_done)} / ${gb(p.bytes_total)} GB` : (p.stage || "");
      $("p-speed").textContent = has ? nf(p.speed_mbps || 0, 1) + " MB/s" : "";
    }
    const conn = $("conn");
    conn.textContent = busy ? (p.state === "switching_model" ? "Trocando " : "Conectando ") + cv.headline : s ? s.gpu + " ativa" : "Sem GPU";
    conn.className = "pill " + (busy ? "busy" : s ? "ok" : "");
    if (p.state === "failed" && p.detail && lastFailure !== p.detail) { lastFailure = p.detail; toast(p.detail, true); }
    syncModel();
    syncComposer();
  }
  let lastFailure = "";

  async function refresh() {
    try { paintStatus(await call("GET", "/m/status")); }
    catch (err) {
      $("conn").textContent = "PC offline";
      $("conn").className = "pill bad";
      if (err.status === 401) fail(err);
    }
  }

  $("btn-probe").onclick = async () => {
    const box = $("vm-box");
    box.hidden = false;
    box.textContent = "Consultando a máquina… Durante uma geração a resposta só vem no fim.";
    try {
      const t = await pc("POST", "studio/remote/telemetry", {}), g = t.gpu || {};
      box.textContent = t.connected ? [S.machine({gpu: g.gpu_util_pct, vram_used: g.vram_used_mib, vram_total: g.vram_total_mib,
        ram_used: t.ram_used_mib, ram_total: t.ram_total_mib}), g.temp_c != null ? g.temp_c + " °C" : "",
        t.disk_total_gib ? "Disco " + t.disk_used_gib + " de " + t.disk_total_gib + " GiB" : ""].filter(Boolean).join(" · ") || "A máquina não informou o uso agora." : "Nenhuma máquina conectada.";
    } catch (err) { box.textContent = err.message; }
  };

  $("btn-refresh").onclick = async () => {
    try {
      const r = await call("POST", "/m/usage/refresh", {});
      toast(r.ok ? "Saldo atualizado pelo Colab." : (r.error || "Não foi possível ler o saldo."), !r.ok);
      refresh();
    } catch (err) { fail(err); }
  };

  function paintPlan(box, plan) {
    const lines = [
      ["Saldo", plan.observed_balance_ccu != null ? nf(plan.observed_balance_ccu) + " CCU" : "desconhecido"],
      ["Taxa usada", nf(plan.rate_used_ccu_per_hour) + " CCU/h (" + plan.rate_source + ")"],
      ["Custo estimado (60 min)", nf(plan.projected_ccu) + " CCU"],
      ["Teto da sessão", nf(plan.session_cap_ccu) + " CCU · até " + plan.max_allowed_minutes + " min"],
      ["Reserva protegida", nf(plan.reserve_ccu) + " CCU"],
    ];
    box.replaceChildren(...lines.map(([k, v]) => make("div", {className: "row"},
      make("span", {className: "label", textContent: k}), make("b", {textContent: v}))));
    for (const note of [...(plan.reasons || []), ...(plan.model_notes || []), ...(plan.warnings || [])]) {
      box.append(make("div", {className: plan.viable ? "muted small" : "bad small", textContent: note}));
    }
    if (plan.viable && plan.gpu_wait_minutes != null) box.append(SltShared.waitBox(plan.gpu_wait_minutes));
    box.hidden = false;
  }
  $("btn-plan").onclick = async () => {
    const m = media();
    if (!m) return;
    try {
      const plan = await call("POST", "/m/session/plan", {gpu: $("sel-gpu").value, model_id: m.id, duration_minutes: 60, high_mem: !!$("sel-ram").value});
      planId = plan.plan_id;
      paintPlan($("plan"), plan);
      $("btn-start").hidden = !plan.viable;
      $("btn-start").textContent = `Confirmar e conectar ${$("sel-gpu").value}`;
    } catch (err) { fail(err); }
  };

  $("btn-start").onclick = async () => {
    if (!planId) return;
    try {
      await call("POST", "/m/session/start", {plan_id: planId, confirmed: true, wait_minutes: SltShared.waitMinutes()});
      planId = null;
      $("btn-start").hidden = $("plan").hidden = true;
      toast("Conexão iniciada. Acompanhe o download aqui.");
      refresh();
    } catch (err) { fail(err); }
  };

  $("btn-switch").onclick = async () => {
    try {
      await call("POST", "/m/session/switch", {model_id: media().id});
      toast("Preparando o modelo na GPU atual…");
      refresh();
    } catch (err) { fail(err); }
  };

  const confirmStop = (text, path) => async () => {
    if (!confirm(text)) return;
    try { await call("POST", path, {}); toast("GPU liberada."); refresh(); } catch (err) { fail(err); }
  };
  $("btn-stop").onclick = confirmStop("Desconectar e liberar a GPU agora?", "/m/session/stop");
  $("btn-cancel-connect").onclick = confirmStop("Cancelar a conexão e liberar a GPU?", "/m/session/cancel");
  $("btn-emergency").onclick = confirmStop("Parar imediatamente todas as VMs do AI Hub?", "/m/session/emergency");

  // ---------- chats ----------
  // Mesma lista do Studio do PC. Privados (tmp_) só voltam para o aparelho que os criou.
  let threadId = null, threadPrivate = false, reference = null, chatTimer = null;
  let threads = [], seenStamp = "";

  const when = iso => {
    if (!iso) return "";
    const d = new Date(iso), now = new Date();
    return d.toDateString() === now.toDateString()
      ? d.toLocaleTimeString("pt-BR", {hour: "2-digit", minute: "2-digit"})
      : d.toLocaleDateString("pt-BR", {day: "2-digit", month: "2-digit"});
  };
  // Sem porcentagem medida a barra fica em movimento, nunca em 0%.
  function bar(percent) {
    const fill = make("div");
    const known = percent !== null && percent !== undefined;
    fill.className = known ? "" : "waiting";
    fill.style.width = known ? percent + "%" : "100%";
    return make("div", {className: "bar"}, fill);
  }
  async function fetchThreads() {
    threads = (await call("GET", "/m/threads")).threads;
    return threads;
  }
  async function loadThreads(quiet = false) {
    try {
      await fetchThreads();
      $("threads-empty").hidden = threads.length > 0;
      $("thread-list").replaceChildren(...threads.map(t => {
        const b = document.createElement("button");
        b.className = "thread" + (t.private ? " private" : "");
        const title = document.createElement("div");
        title.className = "t";
        title.textContent = (t.private ? "🔒 " : t.parent_id ? "↳ " : t.workspace ? "💻 " : "") + (t.title || "Conversa");
        const sub = document.createElement("div");
        sub.className = "s";
        if (t.active) sub.append(Object.assign(document.createElement("span"), {className: "live", textContent: "● Em andamento · "}));
        sub.append((t.private ? "Privado · " : "") + (t.project ? t.project + " · " : "") + when(t.updated_at_utc));
        b.append(title, sub);
        if (t.job) {
          b.append(make("div", {className: "s", textContent: t.active ? S.jobLine(t.job) : "Interrompido · abra para continuar"}));
          if (t.active) b.append(bar(t.job.percent));
        }
        b.onclick = () => openThread(t.id, t.private, t.title);
        return b;
      }));
    } catch (err) { if (!quiet) fail(err); }
  }
  function openThread(id, priv = false, title = "") {
    clearInterval(chatTimer);
    chatTimer = null;
    threadId = id;
    threadPrivate = priv;
    seenStamp = "";
    $("messages").replaceChildren();
    draftWorkspace = "";
    draftProtected = false;
    $("chat-progress").hidden = true;
    $("btn-cancel-chat").hidden = true;
    $("btn-send").disabled = false;
    setReference(null);
    paintHead(title || (priv ? "Novo chat privado" : "Novo chat"));
    show("chat");
    if (id) loadMessages();
    syncComposer();
  }
  function paintHead(title) {
    $("chat-title").textContent = (threadPrivate ? "🔒 " : "") + title;
    $("private-note").hidden = !threadPrivate;
    $("btn-save-private").hidden = $("btn-discard-private").hidden = !threadPrivate || !threadId;
    $("btn-thread-menu").hidden = threadPrivate || !threadId || api < 3;
  }
  let draftWorkspace = "", draftProtected = false, protectedOk = new Set();
  const isMedia = () => !!activeMedia();
  async function chooseProject(onPick) {
    try {
      const {projects} = await pc("GET", "studio/projects");
      const rows = (projects || []).map(p => {
        const row = make("button", {type: "button", className: "model-row"}, make("span", {className: "model-name", textContent: (p.is_protected ? "🔒 " : "") + p.name}),
          make("small", {className: "muted", textContent: p.group || ""}));
        row.onclick = () => {
          if (p.is_protected && !confirm("Este é um projeto real protegido. Abrir com aprovação obrigatória de qualquer alteração?")) return;
          $("sheet").close();
          onPick(p.path, !!p.is_protected);
        };
        return row;
      });
      sheet("Projeto no PC", ...(rows.length ? rows : [make("p", {className: "muted", textContent: "Nenhum projeto encontrado no PC."})]));
    } catch (err) { fail(err); }
  }
  $("btn-new-thread").onclick = () => {
    draftWorkspace = "";
    draftProtected = false;
    // Chat de código trabalha numa pasta do PC, como no painel. Mídia não precisa de projeto.
    if (api < 3 || isMedia() || !status?.session) return openThread(null, false);
    chooseProject((path, prot) => { openThread(null, false); draftWorkspace = path; draftProtected = prot; paintHead("Novo chat · " + path.split(/[\\/]/).pop()); });
  };
  $("btn-thread-menu").onclick = () => {
    const tid = threadId, item = (text, cls, fn) => {
      const b = make("button", {type: "button", className: "btn wide " + cls, textContent: text});
      b.onclick = async () => { $("sheet").close(); try { await fn(); } catch (err) { fail(err); } };
      return b;
    };
    sheet($("chat-title").textContent,
      item("Renomear", "", async () => {
        const title = prompt("Novo nome do chat:", $("chat-title").textContent);
        if (!title?.trim()) return;
        paintHead((await pc("POST", `studio/threads/${tid}/rename`, {title: title.trim().slice(0, 100)})).title);
      }),
      item("Trocar a pasta do projeto", "", () => chooseProject(async (path, prot) => {
        try {
          await pc("PATCH", "studio/threads/" + tid, {workspace: path, allow_protected: prot});
          if (prot) protectedOk.add(tid);
          toast("Projeto do chat alterado.");
          loadMessages();
        } catch (err) { fail(err); }
      })),
      item("Criar subchat com este contexto", "", async () => {
        const t = await call("POST", "/m/threads", {parent_id: tid});
        openThread(t.id, false, t.title);
      }),
      item("Excluir chat", "danger", async () => {
        if (!confirm("Excluir este chat? Ele some também do PC.")) return;
        await call("DELETE", "/m/threads/" + encodeURIComponent(tid));
        threadId = null;
        toast("Chat excluído.");
        show("chats");
      }));
  };
  let api = 0;
  $("btn-new-private").onclick = () => api >= 2 ? openThread(null, true)
    : toast("Atualize o Studio do PC para a versão 1.3.1 para usar chat privado.", true);
  $("btn-back").onclick = () => show("chats");
  $("btn-save-private").onclick = async () => {
    try {
      const t = await call("POST", `/m/threads/${encodeURIComponent(threadId)}/save`, {});
      threadId = t.id;
      threadPrivate = false;
      paintHead($("chat-title").textContent.replace(/^🔒 /, ""));
      toast("Chat salvo. Agora ele aparece no Studio do PC.");
      loadMessages();
    } catch (err) { fail(err); }
  };
  $("btn-discard-private").onclick = async () => {
    if (!confirm("Descartar este chat privado? As mensagens e imagens dele somem do PC.")) return;
    try {
      await call("DELETE", "/m/threads/" + encodeURIComponent(threadId));
      threadId = null;
      toast("Chat privado descartado.");
      show("chats");
    } catch (err) { fail(err); }
  };

  // Mantém a conversa aberta igual à do PC: recarrega quando o chat muda lá.
  async function syncOpenThread() {
    if (!threadId) return;
    await fetchThreads();
    const t = threads.find(x => x.id === threadId);
    if (!t) { toast("Este chat foi apagado ou salvo no PC.", true); threadId = null; show("chats"); return; }
    if (t.active && !chatTimer) watchChat();
    const stamp = t.updated_at_utc + (t.active ? "*" : "");
    if (stamp !== seenStamp && !t.active) loadMessages();
  }

  // Negrito e código, sempre como texto: nenhum HTML do modelo é interpretado.
  function rich(text) {
    return text.split(/(```[\s\S]*?```|\*\*[^*\n]+\*\*|`[^`\n]+`)/).filter(Boolean).map(part => {
      if (part.length > 6 && part.startsWith("```") && part.endsWith("```")) return make("pre", {textContent: part.slice(3, -3).replace(/^[\w+#.-]*\n/, "")});
      if (part.length > 4 && part.startsWith("**") && part.endsWith("**")) return make("b", {textContent: part.slice(2, -2)});
      if (part.length > 2 && part.startsWith("`") && part.endsWith("`")) return make("code", {textContent: part.slice(1, -1)});
      return document.createTextNode(part);
    });
  }

  // Raciocínio, ferramentas e propostas, como no PC. Aprovar aplica a alteração no PC.
  function extras(div, m) {
    if (m.attachment) div.append(make("div", {className: "muted small", textContent: "📎 Imagem anexada"}));
    if (m.tools?.length) div.prepend(make("div", {className: "tools"}, ...m.tools.map(t => make("span", {textContent: t}))));
    if (m.reasoning) div.append(make("details", {}, make("summary", {textContent: "Ver raciocínio do modelo"}), make("div", {className: "muted small", textContent: m.reasoning})));
    for (const a of m.actions || []) {
      let command = "";
      try { command = JSON.parse(a.command_argv_json || "[]").join(" "); } catch { /* mostra só a explicação */ }
      const edit = a.action_type === "file_edit";
      const card = make("div", {className: "action"},
        make("b", {textContent: edit ? "Alteração em " + a.target_path : "Comando: " + command}),
        make("div", {className: "muted small", textContent: a.explanation || ""}));
      if (edit && a.diff_preview) card.append(make("pre", {textContent: a.diff_preview}));
      if (a.execution_output) card.append(make("pre", {textContent: a.execution_output}));
      if (a.status === "pending" && !threadPrivate) {
        const resolve = approve => async e => {
          if (approve && !confirm(edit ? "Aplicar esta alteração no arquivo do PC?" : "Executar este comando no PC?")) return;
          e.target.disabled = true;
          try { await pc("POST", `studio/actions/${a.action_id}/resolve`, {approve}); loadMessages(); }
          catch (err) { e.target.disabled = false; fail(err); }
        };
        const no = make("button", {className: "btn small", textContent: "Descartar"}), yes = make("button", {className: "btn small primary", textContent: edit ? "Aplicar" : "Aprovar e executar"});
        no.onclick = resolve(false);
        yes.onclick = resolve(true);
        card.append(make("div", {className: "actions"}, no, yes));
      } else card.append(make("div", {className: "muted small", textContent: {applied: "Aplicada", rejected: "Descartada", failed: "Falhou", pending: "Pendente"}[a.status] || a.status}));
      div.append(card);
    }
    const x = m.metrics || {};
    if (x.wall_seconds) div.append(make("div", {className: "muted small", textContent: [m.model_id, x.tokens_per_second ? nf(x.tokens_per_second, 1) + " tokens/s" : "", S.clock(x.wall_seconds)].filter(Boolean).join(" · ")}));
  }

  const toEnd = () => requestAnimationFrame(() => window.scrollTo(0, document.documentElement.scrollHeight));
  async function loadMessages() {
    if (!threadId) return;
    try {
      const tid = threadId;
      const res = await call("GET", "/m/threads/" + encodeURIComponent(tid));
      if (tid !== threadId) return;
      seenStamp = (res.thread.updated_at_utc || "") + (res.thread.active ? "*" : "");
      paintHead(res.thread.title || "Conversa");
      if (res.thread.active && !chatTimer) watchChat();
      if (!res.thread.active) paintRun(res.progress);
      const box = $("messages");
      box.replaceChildren(...res.messages.map(m => {
        const div = document.createElement("div");
        div.className = "msg " + (m.role === "user" ? "user" : "") + (m.error ? " err" : "");
        div.append(...rich(m.content || ""));
        extras(div, m);
        if (m.media) {
          const path = `/m/threads/${threadId}/media/${m.id}`;
          if (m.media === "png") {
            const img = document.createElement("img");
            img.crossOrigin = "anonymous";
            img.onload = toEnd;
            img.alt = "Imagem gerada";
            img.src = "https://slt.media" + path;
            div.append(img);
          }
          const row = document.createElement("div");
          row.className = "actions";
          const save = Object.assign(document.createElement("button"), {className: "btn small",
            textContent: m.media === "mp4" ? "▶ Abrir vídeo" : "💾 Salvar na galeria"});
          save.onclick = () => saveMedia(m.id, m.media === "mp4");
          row.append(save);
          if (m.media === "png") {
            const again = Object.assign(document.createElement("button"), {className: "btn small", textContent: "Usar como referência"});
            again.onclick = () => useAsReference("https://slt.media" + path);
            row.append(again);
          }
          div.append(row);
          if (m.metrics?.benchmark) div.append(S.ratingBox(m.metrics.benchmark,
            score => pc("POST", `studio/threads/${tid}/media/${m.id}/rating`, {score})));
        }
        return div;
      }));
      toEnd();
    } catch (err) { fail(err); }
  }

  function saveMedia(mid, open) {
    const id = "s" + (++seq);
    waiting.set(id, status => toast(status === 200 ? (open ? "Vídeo salvo em Filmes/SLT Studio." : "Imagem salva em Imagens/SLT Studio.") : "Não foi possível salvar.", status !== 200));
    Hub.saveMedia(id, threadId, String(mid), open);
  }

  // Reexporta somente os pixels, sem EXIF/localização, como no Studio do PC.
  async function encodeImage(blob) {
    const bitmap = await createImageBitmap(blob);
    try {
      const scale = Math.min(1, 1536 / Math.max(bitmap.width, bitmap.height));
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(bitmap.width * scale));
      canvas.height = Math.max(1, Math.round(bitmap.height * scale));
      const ctx = canvas.getContext("2d");
      ctx.fillStyle = "#fff";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      let url = canvas.toDataURL("image/jpeg", 0.9);
      if (url.length > 2796200) url = canvas.toDataURL("image/jpeg", 0.78);
      if (url.length > 2796200) throw new Error("Imagem grande demais. Use uma foto menor.");
      return url;
    } finally { bitmap.close(); }
  }
  const IMAGE_TYPES = ["image/png", "image/jpeg", "image/webp"];
  const TEXT_EXT = [".txt", ".md", ".csv", ".json", ".py", ".js", ".ts", ".html", ".css", ".rs", ".cs", ".yaml", ".yml"];
  let textFile = null;
  function setReference(url, text = null) {
    reference = url;
    textFile = text;
    $("ref-box").hidden = !url && !text;
    $("ref-preview").hidden = !url;
    $("ref-preview").src = url || "";
    $("ref-name").textContent = text ? "📄 " + text.name : "";
    syncComposer();
  }
  $("ref-pick").onclick = () => {
    const can = S.reads(activeModel());
    if (!status?.session) return toast("Conecte uma GPU na aba Início para anexar arquivos.");
    if (!can.any) return toast(S.attachReason(activeModel()));
    $("ref-file").accept = [can.image && IMAGE_TYPES.join(","), can.document && TEXT_EXT.join(",")].filter(Boolean).join(",");
    $("ref-file").click();
  };
  $("ref-file").onchange = async e => {
    const file = e.target.files[0];
    e.target.value = "";
    if (!file) return;
    const can = S.reads(activeModel());
    try {
      if (can.image && file.type.startsWith("image/")) return setReference(await encodeImage(file));
      if (!can.document) throw new Error("Este modelo só recebe imagens PNG, JPEG ou WebP.");
      if (file.type.startsWith("image/")) throw new Error("Este modelo não lê imagens. Escolha um com o ícone 👁.");
      if (file.size > 32768 || !TEXT_EXT.some(x => file.name.toLowerCase().endsWith(x))) throw new Error("Use um arquivo de texto de até 32 KiB. PDF e Word não são lidos.");
      const text = await file.text();
      if (!text.trim() || text.includes("\0")) throw new Error("Arquivo de texto vazio ou inválido.");
      setReference(null, {name: file.name, text});
    } catch (err) { toast(err.message, true); }
  };
  async function useAsReference(src) {
    try {
      const img = new Image();
      img.crossOrigin = "anonymous";
      img.src = src;
      await img.decode();
      const canvas = document.createElement("canvas");
      canvas.width = img.naturalWidth;
      canvas.height = img.naturalHeight;
      canvas.getContext("2d").drawImage(img, 0, 0);
      const blob = await new Promise(r => canvas.toBlob(r, "image/png"));
      setReference(await encodeImage(blob));
      toast("Imagem anexada como referência.");
    } catch { toast("Não foi possível usar esta imagem.", true); }
  }
  $("btn-ref-remove").onclick = () => setReference(null);

  function activeMedia() {
    const id = status?.session?.model_id;
    return models.find(m => m.id === id && m.category !== "Chat");
  }
  const activeModel = () => models.find(m => m.id === status?.session?.model_id);
  let drawnQuick = "";
  function syncQuick(m) {
    const gpu = ["T4", "L4", "A100", "H100", "G4"].find(g => String(status?.session?.gpu || "").includes(g)) || "";
    const view = m && S.quick(m, settings[m.id] || {}, gpu), key = view ? m.id + JSON.stringify(view) : "";
    $("quick-box").hidden = !view;
    if (key === drawnQuick) return;
    drawnQuick = key;
    $("quick-box").replaceChildren(...(view ? [S.quickBox(view, async patch => {
      settings = (await pc("POST", "preferences/models", {model_id: m.id, values: {...settings[m.id], ...patch}})).model_settings;
      if (media()?.id === m.id) drawSettings(m);
      syncQuick(m);
    })] : []));
  }
  function syncComposer() {
    const m = activeMedia(), model = activeModel(), can = S.reads(model);
    syncQuick(m);
    // Sempre visível. Cinza quando o modelo lê só texto; o toque explica o motivo.
    $("ref-pick").classList.toggle("off", !can.any);
    $("ref-pick").setAttribute("aria-disabled", String(!can.any));
    modelLabel($("chat-model"), model, status?.session ? "" : "Sem GPU · ");
    $("ref-modes").hidden = !m || !reference;
    if (status && ((reference && !can.image) || (textFile && !can.document))) { setReference(null); return toast("Anexo removido: o modelo ativo não lê este arquivo."); }
    const mode = document.querySelector('input[name="ref-mode"]:checked')?.value;
    $("btn-send").textContent = m ? (m.category === "Vídeo" ? "Gerar vídeo" : "Gerar imagem") : "Enviar";
    $("chat-hint").textContent = !status?.session ? "Conecte uma GPU na aba Início."
      : textFile ? "O texto do arquivo vai junto com o pedido."
      : reference && !m ? "A imagem vai ao modelo só neste pedido."
      : reference ? (m?.first_frame ? "A foto vira o primeiro quadro do vídeo. " : "") +
        (mode === "reinterpret" ? "Nova composição: descreva cena, pose e cenário." :
          "Preservar: descreva o que muda (cenário, roupa…). A semelhança não é garantida.")
      : can.any ? "" : "Este modelo lê só a descrição em texto.";
  }
  document.querySelectorAll('input[name="ref-mode"]').forEach(r => r.onchange = syncComposer);

  $("composer").onsubmit = async e => {
    e.preventDefault();
    const text = $("prompt").value.trim();
    if (!text) return toast("Escreva uma descrição.", true);
    try {
      if (!threadId) {
        const created = await call("POST", "/m/threads", {title: text.slice(0, 50), private: threadPrivate, workspace: draftWorkspace});
        threadId = created.id;
        if (draftProtected) protectedOk.add(threadId);
        paintHead(text.slice(0, 50));
      }
      const body = {thread_id: threadId, message: textFile ? text + "\n\nArquivo anexado · " + textFile.name + "\n" + textFile.text : text,
        allow_protected: protectedOk.has(threadId)};
      if (reference) {
        body.reference = reference.split(",")[1];
        body.reference_mode = document.querySelector('input[name="ref-mode"]:checked').value;
      }
      $("btn-send").disabled = true;
      await call("POST", "/m/chat", body);
      $("prompt").value = "";
      setReference(null);
      await loadMessages();
      watchChat();
    } catch (err) {
      $("btn-send").disabled = false;
      if (threadId && /proteg/i.test(err.message) && !protectedOk.has(threadId) && confirm("O projeto deste chat é protegido. Liberar com aprovação obrigatória de cada alteração?")) {
        protectedOk.add(threadId);
        return $("composer").requestSubmit();
      }
      fail(err);
    }
  };

  function paintRun(p) {
    const box = $("chat-progress");
    const resumable = !p?.active && p?.resumable;
    box.hidden = !p?.active && !resumable;
    if (box.hidden) return;
    if (resumable) {
      const go = make("button", {type: "button", className: "btn small primary", textContent: "Continuar de onde parou"});
      go.onclick = async () => {
        go.disabled = true;
        try { await pc("POST", "studio/chat-resume?" + new URLSearchParams({thread_id: threadId, request_id: p.request_id})); watchChat(); }
        catch (err) { go.disabled = false; fail(err); }
      };
      return box.replaceChildren(make("b", {textContent: "Pedido interrompido"}), make("div", {className: "muted small", textContent: p.last_error || p.model || ""}),
        ...(p.partial_note ? [make("div", {textContent: p.partial_note})] : []), make("div", {className: "actions"}, go));
    }
    const v = S.job(p);
    box.replaceChildren(
      make("div", {className: "run-head"}, make("b", {textContent: v.title}), ...(v.percent === null ? [] : [make("span", {className: "run-pct", textContent: v.percent + "%"})])),
      bar(v.percent),
      make("div", {className: "run-meta"}, ...v.meta.map(t => make("span", {textContent: t}))),
      ...(v.late ? [make("div", {className: "warn small", textContent: "⚠ " + v.late})] : []),
      make("ol", {className: "run-steps"}, ...v.stages.map(s => make("li", {className: s.done ? "done" : "now"},
        make("span", {textContent: (s.done ? "✓ " : "● ") + s.label}), make("small", {textContent: s.time})))),
      ...(p.partial_note ? [make("div", {className: "partial", textContent: p.partial_note})] : []));
  }

  function watchChat() {
    clearInterval(chatTimer);
    const tid = threadId;
    $("btn-send").disabled = true;
    $("btn-cancel-chat").hidden = false;
    const tick = async () => {
      try {
        const p = await call("GET", "/m/chat/progress?thread_id=" + encodeURIComponent(tid));
        if (threadId !== tid) return;
        const atEnd = window.innerHeight + window.scrollY > document.documentElement.scrollHeight - 160;
        paintRun(p);
        if (p.active && atEnd) toEnd();
        if (!p.active) {
          clearInterval(chatTimer);
          chatTimer = null;
          $("btn-send").disabled = false;
          $("btn-cancel-chat").hidden = true;
          loadMessages();
        }
      } catch { /* PC pode estar ocupado; tenta de novo */ }
    };
    chatTimer = setInterval(tick, 1500);
    tick();
  }
  $("btn-cancel-chat").onclick = async () => {
    try { await call("POST", "/m/chat/cancel?thread_id=" + encodeURIComponent(threadId), {}); toast("Parando…"); }
    catch (err) { fail(err); }
  };

  // ---------- ajustes ----------
  $("btn-save-host").onclick = () => {
    const host = $("new-host").value.trim();
    if (!/^\d{1,3}(\.\d{1,3}){3}$/.test(host)) return toast("IP inválido.", true);
    Hub.setHost(host, JSON.parse(Hub.info()).port);
    toast("Endereço salvo. O certificado continua fixado.");
    refresh();
  };
  async function loadPcSettings() {
    $("pc-settings").hidden = api < 3;
    if (api < 3) return;
    try {
      const [prefs, mem, sync] = await Promise.all([pc("GET", "preferences"), pc("GET", "memory/status"), pc("GET", "sync/status")]);
      $("set-engine").value = prefs.engine?.target || "colab";
      $("set-engine-model").value = prefs.engine?.model || "";
      $("set-memory").checked = !!mem.enabled;
      $("set-memory").disabled = !mem.installed;
      $("set-sync").checked = !!sync.enabled;
      $("set-mirror").checked = !!sync.mirror_chats;
      $("set-sync").disabled = $("set-mirror").disabled = !sync.google?.signed_in;
      $("pc-sync-note").hidden = !!sync.google?.signed_in;
    } catch (err) { fail(err); }
  }
  $("btn-engine-save").onclick = async () => {
    const target = $("set-engine").value;
    if (["api", "ssh"].includes(target) && !confirm("Esta opção é cobrada pelo provedor, à parte dos CCUs. Usar?")) return;
    try {
      const e = (await pc("GET", "preferences")).engine || {}, ssh = e.ssh || {};
      await pc("POST", "engines/select", {target, model: $("set-engine-model").value.trim(), provider: e.provider || "",
        ssh_host: ssh.host || "", ssh_user: ssh.user || "", ssh_port: ssh.port || 22, ssh_key: ssh.key || ""});
      toast(target === "colab" ? "Usando o Google Colab." : "Vale quando não há máquina do Colab conectada.");
    } catch (err) { fail(err); loadPcSettings(); }
  };
  for (const [id, path] of [["set-memory", "memory/enable"], ["set-sync", "sync/enable"], ["set-mirror", "sync/mirror"]]) {
    $(id).onchange = async e => {
      if (id === "set-mirror" && e.target.checked && !confirm("Enviar títulos e textos dos chats salvos à pasta oculta do Studio no seu Google Drive?")) { e.target.checked = false; return; }
      try { await pc("POST", path, {enabled: e.target.checked}); toast("Ajuste salvo no PC."); }
      catch (err) { fail(err); loadPcSettings(); }
    };
  }
  $("btn-balance-save").onclick = async () => {
    const value = Number($("set-balance").value);
    if ($("set-balance").value === "" || !(value >= 0)) return toast("Digite o saldo em CCU.", true);
    try { await pc("POST", "usage/manual", {balance_ccu: value}); toast("Saldo manual registrado."); refresh(); } catch (err) { fail(err); }
  };
  $("btn-unpair").onclick = () => {
    if (!confirm("Desparear este celular? Será preciso um novo código do PC.")) return;
    call("POST", "/m/unpair", {}).catch(() => {}).finally(() => Hub.unpair());
    show("pair");
  };

  // ---------- PC e celular juntos (pasta oculta do app no Google Drive) ----------
  function bridge(fn, ...args) {
    return new Promise((resolve, reject) => {
      const id = "s" + (++seq);
      waiting.set(id, (status, data) => status === 200 ? resolve(data) : reject(new Error(data.error || "Falha.")));
      Hub[fn](id, ...args);
    });
  }
  let syncTimer = null, syncBusy = false, pcState = null;
  const pending = new Map(); // id do pedido → descrição
  let pcPlan = null, pcChats = [];
  function paintPcChat() {
    const chat = pcChats.find(c => c.id === $("pc-thread").value);
    $("pc-messages").replaceChildren(...(chat?.messages || []).map(m => make("div", {className: "msg" + (m.role === "user" ? " user" : ""),
      textContent: m.content + (m.media ? "\n[" + (m.media === "mp4" ? "Vídeo" : "Imagem") + " disponível no PC ou na mesma rede]" : "")})));
  }
  const ago = iso => {
    const s = (Date.now() - Date.parse(iso)) / 1000;
    return isFinite(s) ? (s < 60 ? "agora" : clock(s) + " atrás") : "—";
  };
  function paintAccount() {
    const info = JSON.parse(Hub.syncInfo());
    $("sync-account").textContent = !info.configured ? "Este build do app não tem o login Google configurado."
      : info.signed_in ? "Conectado: " + info.email_masked : "Não conectado.";
    $("btn-sync-login").hidden = info.signed_in || !info.configured;
    $("btn-sync-logout").hidden = !info.signed_in;
    $("pc-card").hidden = !info.signed_in;
    return info;
  }
  function fill(sel, items, label) {
    const cur = sel.value;
    sel.innerHTML = "";
    for (const it of items) {
      const o = document.createElement("option");
      o.value = it.id; o.textContent = label(it);
      sel.appendChild(o);
    }
    if ([...sel.options].some(o => o.value === cur)) sel.value = cur;
  }
  function paintPc(pc) {
    pcState = pc;
    const fresh = pc && pc.updated_at && (Date.now() - Date.parse(pc.updated_at)) / 1000 <= 90;
    const on = !!(pc && pc.online !== false && fresh);
    const pill = $("pc-state");
    pill.textContent = on ? "PC ligado" : "PC desligado";
    pill.className = "pill " + (on ? "ok" : "bad");
    for (const id of ["btn-pc-refresh", "btn-pc-stop-session", "btn-pc-switch", "btn-pc-send", "btn-pc-new", "btn-pc-rename", "btn-pc-delete", "btn-pc-plan", "btn-pc-start", "btn-pc-cancel"]) $(id).disabled = !on;
    if (!pc) { fill($("pc-model"), [], String); fill($("pc-thread"), [], String); $("pc-session").textContent = $("pc-bal").textContent = $("pc-last").textContent = "—"; $("pc-colab").textContent = "—"; $("pc-jobs").textContent = "O PC ainda não ligou a sincronização."; return; }
    const colab = pc.colab || {};
    $("pc-colab").textContent = (colab.account && colab.account.email_masked) || "não conectada";
    $("pc-bal").textContent = colab.balance_ccu == null ? "—" : nf(colab.balance_ccu) + " CCU";
    $("pc-session").textContent = colab.session ? (colab.session.gpu || "GPU") + " · " + (colab.session.model || "sem modelo") : "Nenhuma";
    fill($("pc-model"), pc.models || [], m => m.name);
    fill($("pc-thread"), pc.threads || [], t => t.title || t.id);
    $("pc-mirror-off").hidden = !!pc.mirror_chats;
    const link = pc.connection || {}, linking = ["connecting", "switching_model"].includes(link.state), cv = S.connection(link);
    $("pc-connection").hidden = !linking && link.state !== "failed";
    $("pc-connection").textContent = linking ? cv.headline + " · " + (link.detail || "") + " · " + cv.eta : link.detail || "";
    $("btn-pc-cancel").hidden = !linking;
    const box = $("pc-jobs");
    box.innerHTML = "";
    const titles = Object.fromEntries((pc.threads || []).map(t => [t.id, t.title]));
    const jobs = (pc.jobs || []).filter(j => j.active || j.resumable);
    if (!jobs.length) box.textContent = on ? "Nada rodando agora." : "Atualizado " + ago(pc.updated_at) + ".";
    for (const j of jobs) {
      const row = document.createElement("div");
      row.className = "job";
      const t = document.createElement("span");
      t.textContent = (titles[j.thread_id] || "Chat") + " · " + S.jobLine({...j, media: true});
      const b = document.createElement("button");
      t.textContent += " · Tentativa " + (j.attempts || 1);
      b.className = j.active ? "btn small danger" : "btn small";
      b.textContent = j.active ? "Parar" : "Continuar"; b.disabled = !on;
      b.onclick = () => command(j.active ? "stop_job" : "resume_job",
        {thread_id: j.thread_id, request_id: String(j.request_id || "")}, b.textContent + " trabalho");
      row.append(t, b);
      box.appendChild(row);
    }
    const results = pc.results || {};
    for (const [id, what] of [...pending]) {
      if (!results[id]) continue;
      pending.delete(id);
      const r = results[id];
      if (r.ok && r.data?.plan_id) {
        pcPlan = r.data.plan_id;
        paintPlan($("pc-plan"), r.data);
        $("btn-pc-start").hidden = !r.data.viable;
      }
      toast(what + (r.ok ? ": feito no PC." : ": o PC recusou. " + r.error), !r.ok);
    }
    $("pc-last").textContent = pending.size ? "Esperando o PC ler " + pending.size + " pedido(s)…" : "";
  }
  async function syncTick() {
    if (syncBusy || document.hidden || !JSON.parse(Hub.syncInfo()).signed_in) return;
    syncBusy = true;
    const st = status || {};
    try {
      paintPc(await bridge("syncTick", JSON.stringify({online: true, screen, paired: JSON.parse(Hub.info()).paired,
        session: st.session ? {gpu: st.session.gpu || null} : null})));
      pcChats = pcState?.mirror_chats ? (await bridge("syncChats")).chats || [] : [];
      paintPcChat();
    } catch (err) { paintPc(null); $("pc-last").textContent = err.message; }
    finally { syncBusy = false; }
  }
  function syncOpen() {
    if (paintAccount().signed_in) syncTick();
  }
  async function command(action, args, what) {
    try {
      const r = await bridge("syncCommand", action, JSON.stringify(args));
      pending.set(r.id, what);
      $("pc-last").textContent = "Pedido enviado. O PC lê a cada 20 segundos.";
    } catch (err) { toast(err.message, true); }
  }
  $("btn-go-sync").onclick = () => show("sync");
  $("btn-sync-back").onclick = () => show("pair");
  $("btn-sync-login").onclick = async () => {
    try {
      $("btn-sync-login").disabled = true;
      await bridge("syncLogin");
      toast("Conta Google conectada.");
      syncOpen();
    } catch (err) { toast(err.message, true); }
    finally { $("btn-sync-login").disabled = false; }
  };
  $("btn-sync-logout").onclick = async () => {
    await bridge("syncLogout");
    pending.clear();
    paintPc(null);
    paintAccount();
  };
  $("btn-pc-refresh").onclick = () => command("refresh_usage", {}, "Atualizar saldo");
  $("btn-pc-stop-session").onclick = () => {
    if (confirm("Desconectar a máquina do Colab que o PC está usando?")) command("stop_session", {}, "Desconectar máquina");
  };
  $("btn-pc-switch").onclick = () => $("pc-model").value && command("switch_model", {model_id: $("pc-model").value}, "Trocar modelo");
  $("btn-pc-send").onclick = () => {
    const msg = $("pc-msg").value.trim(), tid = $("pc-thread").value;
    if (!msg || !tid) return toast("Escolha o chat e escreva a mensagem.", true);
    command("send_message", {thread_id: tid, message: msg}, "Mensagem ao PC");
    $("pc-msg").value = "";
  };
  $("pc-thread").onchange = paintPcChat;
  $("btn-pc-new").onclick = () => {
    const title = prompt("Nome do novo chat. Ele usa o mesmo projeto do chat escolhido:");
    if (title?.trim()) command("new_chat", {thread_id: $("pc-thread").value, message: title.trim().slice(0, 100)}, "Criar chat");
  };
  $("btn-pc-rename").onclick = () => {
    const title = $("pc-thread").value && prompt("Novo nome do chat:");
    if (title?.trim()) command("rename_chat", {thread_id: $("pc-thread").value, message: title.trim().slice(0, 100)}, "Renomear chat");
  };
  $("btn-pc-delete").onclick = () => {
    if ($("pc-thread").value && confirm("Excluir este chat no PC?")) command("delete_chat", {thread_id: $("pc-thread").value}, "Excluir chat");
  };
  $("btn-pc-plan").onclick = () => {
    $("pc-plan").hidden = $("btn-pc-start").hidden = true;
    if ($("pc-model").value) command("plan_session", {gpu: $("pc-gpu").value, model_id: $("pc-model").value}, "Simular custo");
  };
  $("pc-gpu").onchange = $("pc-model").onchange = () => { pcPlan = null; $("pc-plan").hidden = $("btn-pc-start").hidden = true; };
  $("btn-pc-start").onclick = () => {
    if (!pcPlan) return;
    const wait = SltShared.waitMinutes();
    command("start_session", {plan_id: pcPlan, ...(wait == null ? {} : {wait_minutes: String(wait)})}, "Conectar GPU");
    pcPlan = null;
    $("pc-plan").hidden = $("btn-pc-start").hidden = true;
  };
  $("btn-pc-cancel").onclick = () => { if (confirm("Cancelar a conexão e liberar a GPU?")) command("cancel_connect", {}, "Cancelar conexão"); };
  $("btn-colab-notebook").onclick = () => { if (!Hub.openColabNotebook()) toast("Este build não tem o endereço do caderno.", true); };
  clearInterval(syncTimer);
  syncTimer = setInterval(syncTick, 20000);
  setTimeout(syncTick, 1500);

  // ---------- Sobre ----------
  $("btn-check-update").onclick = async () => {
    $("about-status").textContent = "Consultando o portal…";
    try {
      const r = await bridge("checkUpdate");
      $("btn-open-update").hidden = !r.available;
      $("about-status").textContent = r.available
        ? "Versão " + r.latest + " disponível. Toque em Baixar no portal e instale o APK por cima deste."
        : "Você está na versão mais recente (" + r.latest + ").";
    } catch (err) { $("about-status").textContent = err.message; }
  };
  $("btn-open-update").onclick = () => Hub.openUpdatePage();

  // ---------- início ----------
  let timer;
  async function start() {
    show("home");
    try { await loadModels(); } catch (err) { fail(err); }
    // Chats privados valem só enquanto o app está aberto: descarta os da execução anterior.
    call("GET", "/m/hello").then(h => {
      api = Number(h.api) || 1;
      if (api < 3) toast("Atualize o Studio do PC para a versão 1.5.0 para usar todos os recursos.", true);
      $("btn-new-private").classList.toggle("off", api < 2);
      if (api >= 2) call("POST", "/m/private/close", {}).catch(() => {});
    }).catch(() => {});
    refresh();
    clearInterval(timer);
    timer = setInterval(() => {
      if (document.hidden) return;
      refresh();
      if (screen === "chats") loadThreads(true);
      if (screen === "chat") syncOpenThread().catch(() => {});
    }, 3000);
  }
  if (JSON.parse(Hub.info()).paired) start(); else show("pair");
})();
