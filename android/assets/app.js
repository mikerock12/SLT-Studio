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
    }
    window.scrollTo(0, 0);
  }
  document.querySelectorAll("#tabs button").forEach(b => b.onclick = () => show(b.dataset.screen));
  window.hubBack = () => {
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
  let models = [], status = null, planId = null;
  const media = () => models.find(m => m.id === $("sel-model").value);

  async function loadModels() {
    const res = await call("GET", "/m/models");
    models = res.models;
    const sel = $("sel-model");
    sel.replaceChildren();
    for (const cat of ["Imagem", "Vídeo", "Chat"]) {
      const group = document.createElement("optgroup");
      group.label = cat === "Chat" ? "Código e chat" : cat;
      for (const m of models.filter(x => x.category === cat)) {
        const o = document.createElement("option");
        o.value = m.id;
        o.textContent = m.name + " · " + m.min_free_vram_gib + " GiB" + (m.reference ? " · Ref." : "") + (m.gated ? " · HF" : "");
        group.append(o);
      }
      sel.append(group);
    }
    $("sel-gpu").replaceChildren(...res.gpus.map(g => Object.assign(document.createElement("option"), {value: g, textContent: g})));
    syncModel();
  }

  function syncModel() {
    const m = media();
    planId = null;
    $("plan").hidden = $("btn-start").hidden = true;
    const notes = [];
    if (m?.gated) notes.push("Requer acesso no Hugging Face (configure no Studio do PC).");
    if (m?.reference) notes.push(m.first_frame ? "Aceita imagem de referência como primeiro quadro." : "Aceita imagem de referência.");
    if (m?.license) notes.push("Licença: " + m.license);
    $("model-note").textContent = notes.join(" ");
    const active = status?.session;
    $("btn-switch").hidden = !active || active.model_id === m?.id;
    $("btn-plan").hidden = $("gpu-label").hidden = !!active;
  }
  $("sel-model").onchange = syncModel;
  $("sel-gpu").onchange = () => { planId = null; $("btn-start").hidden = $("plan").hidden = true; };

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
    if (busy) {
      $("p-detail").textContent = p.detail || "";
      $("p-fill").style.width = Math.max(2, Number(p.percent || 0)) + "%";
      $("p-pct").textContent = nf(p.percent || 0, 1) + "%";
      $("p-eta").textContent = p.eta_seconds != null ? "Faltam ~" + clock(p.eta_seconds) : "Calculando tempo…";
      const has = p.bytes_total > 0;
      $("p-bytes").textContent = has ? `${gb(p.bytes_done)} / ${gb(p.bytes_total)} GB` : (p.stage || "");
      $("p-speed").textContent = has ? nf(p.speed_mbps || 0, 1) + " MB/s" : "";
      $("p-drive").hidden = !p.drive_pending;
    }
    const conn = $("conn");
    conn.textContent = busy ? "Conectando " + nf(p.percent || 0, 0) + "%" : s ? s.gpu + " ativa" : "Sem GPU";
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

  $("btn-refresh").onclick = async () => {
    try {
      const r = await call("POST", "/m/usage/refresh", {});
      toast(r.ok ? "Saldo atualizado pelo Colab." : (r.error || "Não foi possível ler o saldo."), !r.ok);
      refresh();
    } catch (err) { fail(err); }
  };

  $("btn-plan").onclick = async () => {
    const m = media();
    if (!m) return;
    try {
      const plan = await call("POST", "/m/session/plan", {gpu: $("sel-gpu").value, model_id: m.id, duration_minutes: 60});
      planId = plan.plan_id;
      const box = $("plan");
      const lines = [
        ["Saldo", plan.observed_balance_ccu != null ? nf(plan.observed_balance_ccu) + " CCU" : "desconhecido"],
        ["Taxa usada", nf(plan.rate_used_ccu_per_hour) + " CCU/h (" + plan.rate_source + ")"],
        ["Custo estimado (60 min)", nf(plan.projected_ccu) + " CCU"],
        ["Teto da sessão", nf(plan.session_cap_ccu) + " CCU · até " + plan.max_allowed_minutes + " min"],
        ["Reserva protegida", nf(plan.reserve_ccu) + " CCU"],
      ];
      box.replaceChildren(...lines.map(([k, v]) => {
        const row = document.createElement("div");
        row.className = "row";
        row.append(Object.assign(document.createElement("span"), {className: "label", textContent: k}),
                   Object.assign(document.createElement("b"), {textContent: v}));
        return row;
      }));
      for (const note of [...(plan.reasons || []), ...(plan.model_notes || []), ...(plan.warnings || [])]) {
        box.append(Object.assign(document.createElement("div"), {className: plan.viable ? "muted small" : "bad small", textContent: note}));
      }
      box.hidden = false;
      $("btn-start").hidden = !plan.viable;
      $("btn-start").textContent = `Confirmar e conectar ${$("sel-gpu").value}`;
    } catch (err) { fail(err); }
  };

  $("btn-start").onclick = async () => {
    if (!planId) return;
    try {
      await call("POST", "/m/session/start", {plan_id: planId, confirmed: true});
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
        title.textContent = (t.private ? "🔒 " : t.workspace ? "💻 " : "") + (t.title || "Conversa");
        const sub = document.createElement("div");
        sub.className = "s";
        if (t.active) sub.append(Object.assign(document.createElement("span"), {className: "live", textContent: "● Em andamento · "}));
        sub.append((t.private ? "Privado · " : "") + when(t.updated_at_utc));
        b.append(title, sub);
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
    $("chat-progress").hidden = true;
    $("btn-cancel-chat").hidden = true;
    $("btn-send").disabled = false;
    setReference(null);
    paintHead(title || (priv ? "Novo chat privado" : "Novo chat"));
    show("chat");
    if (id) loadMessages();
  }
  function paintHead(title) {
    $("chat-title").textContent = (threadPrivate ? "🔒 " : "") + title;
    $("private-note").hidden = !threadPrivate;
    $("btn-save-private").hidden = $("btn-discard-private").hidden = !threadPrivate || !threadId;
  }
  $("btn-new-thread").onclick = () => openThread(null, false);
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
      const box = $("messages");
      box.replaceChildren(...res.messages.map(m => {
        const div = document.createElement("div");
        div.className = "msg " + (m.role === "user" ? "user" : "") + (m.error ? " err" : "");
        div.textContent = m.content;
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
  function setReference(url) {
    reference = url;
    $("ref-box").hidden = !url;
    $("ref-preview").src = url || "";
    syncComposer();
  }
  $("ref-file").onchange = async e => {
    const file = e.target.files[0];
    e.target.value = "";
    if (!file) return;
    try { setReference(await encodeImage(file)); } catch (err) { toast(err.message, true); }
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
  function syncComposer() {
    const m = activeMedia();
    $("ref-pick").hidden = !m?.reference;
    if (!m?.reference && reference) setReference(null);
    const mode = document.querySelector('input[name="ref-mode"]:checked')?.value;
    $("btn-send").textContent = m ? (m.category === "Vídeo" ? "Gerar vídeo" : "Gerar imagem") : "Enviar";
    $("chat-hint").textContent = !status?.session ? "Conecte uma GPU na aba Início."
      : reference ? (m?.first_frame ? "A foto vira o primeiro quadro do vídeo. " : "") +
        (mode === "reinterpret" ? "Nova composição: descreva cena, pose e cenário." :
          "Preservar: descreva o que muda (cenário, roupa…). A semelhança não é garantida.")
      : m ? "Ativo: " + m.name : "Modelo de chat ativo.";
  }
  document.querySelectorAll('input[name="ref-mode"]').forEach(r => r.onchange = syncComposer);

  $("composer").onsubmit = async e => {
    e.preventDefault();
    const text = $("prompt").value.trim();
    if (!text) return toast("Escreva uma descrição.", true);
    try {
      if (!threadId) {
        threadId = (await call("POST", "/m/threads", {title: text.slice(0, 50), private: threadPrivate})).id;
        paintHead(text.slice(0, 50));
      }
      const body = {thread_id: threadId, message: text};
      if (reference) {
        body.reference = reference.split(",")[1];
        body.reference_mode = document.querySelector('input[name="ref-mode"]:checked').value;
      }
      $("btn-send").disabled = true;
      await call("POST", "/m/chat", body);
      $("prompt").value = "";
      setReference(null);
      watchChat();
    } catch (err) { fail(err); $("btn-send").disabled = false; }
  };

  function watchChat() {
    clearInterval(chatTimer);
    const tid = threadId;
    $("btn-send").disabled = true;
    $("btn-cancel-chat").hidden = false;
    chatTimer = setInterval(async () => {
      try {
        const p = await call("GET", "/m/chat/progress?thread_id=" + encodeURIComponent(tid));
        const active = p.active ?? p.progress?.active;
        $("chat-progress").hidden = !active;
        $("chat-progress").textContent = (p.detail || p.progress?.detail || "Gerando…");
        if (!active) {
          clearInterval(chatTimer);
          chatTimer = null;
          $("btn-send").disabled = false;
          $("btn-cancel-chat").hidden = true;
          if (threadId === tid) loadMessages();
        }
      } catch { /* PC pode estar ocupado; tenta de novo */ }
    }, 2000);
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
    for (const id of ["btn-pc-refresh", "btn-pc-stop-session", "btn-pc-switch", "btn-pc-send"]) $(id).disabled = !on;
    if (!pc) { fill($("pc-model"), [], String); fill($("pc-thread"), [], String); $("pc-session").textContent = $("pc-bal").textContent = $("pc-last").textContent = "—"; $("pc-colab").textContent = "—"; $("pc-jobs").textContent = "O PC ainda não ligou a sincronização."; return; }
    const colab = pc.colab || {};
    $("pc-colab").textContent = (colab.account && colab.account.email_masked) || "não conectada";
    $("pc-bal").textContent = colab.balance_ccu == null ? "—" : nf(colab.balance_ccu) + " CCU";
    $("pc-session").textContent = colab.session ? (colab.session.gpu || "GPU") + " · " + (colab.session.model || "sem modelo") : "Nenhuma";
    fill($("pc-model"), pc.models || [], m => m.name);
    fill($("pc-thread"), pc.threads || [], t => t.title || t.id);
    const box = $("pc-jobs");
    box.innerHTML = "";
    const titles = Object.fromEntries((pc.threads || []).map(t => [t.id, t.title]));
    const jobs = (pc.jobs || []).filter(j => j.active || j.resumable);
    if (!jobs.length) box.textContent = on ? "Nada rodando agora." : "Atualizado " + ago(pc.updated_at) + ".";
    for (const j of jobs) {
      const row = document.createElement("div");
      row.className = "job";
      const t = document.createElement("span");
      t.textContent = (titles[j.thread_id] || "Chat") + (j.detail ? " · " + j.detail : "") + (Number.isFinite(j.percent) ? " · " + j.percent + "%" : "");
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
