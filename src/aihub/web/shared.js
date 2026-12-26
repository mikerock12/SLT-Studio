"use strict";
// Regras de tela usadas pelo painel do PC e pelo app do celular. O APK copia este arquivo.
// Nada aqui inventa número: sem medida, a porcentagem e o tempo restante vêm como null.
const SltShared = (() => {
  const nf = (n, d = 1) => Number(n).toLocaleString("pt-BR", {minimumFractionDigits: 0, maximumFractionDigits: d});
  const clock = s => {
    s = Math.max(0, Math.round(Number(s) || 0));
    const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), r = s % 60;
    return (h ? h + " h " : "") + (h || m ? m + " min " : "") + (h ? "" : r + " s");
  };
  const num = v => v === null || v === undefined || v === "" || !Number.isFinite(Number(v)) ? null : Number(v);

  function machine(m) {
    if (!m) return "";
    const parts = [];
    if (num(m.gpu) !== null) parts.push("GPU " + nf(m.gpu, 0) + "%");
    if (num(m.vram_total)) parts.push("VRAM " + nf(m.vram_used / 1024) + " de " + nf(m.vram_total / 1024) + " GiB");
    if (num(m.ram_total)) parts.push("RAM " + nf(m.ram_used / 1024) + " de " + nf(m.ram_total / 1024) + " GiB");
    return parts.join(" · ");
  }

  // Sinal da VM: o worker avisa a cada 3 s. O silêncio vira aviso, nunca some.
  function signal(p) {
    const age = num(p.signal_age_seconds);
    if (age === null) return {text: "", late: false};
    const late = age > 20;
    return {late, text: late ? "Sem resposta do Colab há " + clock(age) + ". O trabalho pode continuar lá."
      : "Colab respondeu há " + clock(age)};
  }

  function eta(p) {
    const left = num(p.eta_seconds);
    if (left === null) return "Sem previsão ainda";
    if (left < 1) return "Além do tempo previsto";
    return "Faltam cerca de " + clock(left) + (p.eta_scope === "etapa" ? " nesta etapa" : "");
  }

  // Gasto da geração. A decisão é da pessoa: o Studio não interrompe sozinho.
  function cost(p) {
    const spent = num(p.ccu_spent), total = num(p.ccu_total);
    if (total !== null) return "Gasto estimado: cerca de " + nf(total, 2) + " CCUs (" + nf(spent, 2) + " até agora)";
    return spent === null ? "" : "Gasto até agora: cerca de " + nf(spent, 2) + " CCUs";
  }

  // Andamento de um pedido do chat (texto, imagem ou vídeo).
  function job(p) {
    p = p || {};
    const percent = num(p.percent);
    const sig = p.media ? signal(p) : {text: "", late: false};
    const meta = ["Tempo: " + clock(p.elapsed_seconds)];
    if (p.media && !p.cancelled) meta.push(eta(p));
    if (p.media && cost(p)) meta.push(cost(p));
    if (num(p.seconds_per_step) && p.phase === "generate") meta.push(nf(p.seconds_per_step, 2) + " s por passo");
    if (Number(p.attempts) > 1) meta.push("Tentativa " + p.attempts);
    if (p.media && machine(p.machine)) meta.push(machine(p.machine));
    if (sig.text && !sig.late) meta.push(sig.text);
    const stages = (p.stages || []).map(s => ({label: s.label, done: s.status === "done",
      time: s.status === "done" ? clock(s.seconds) : clock(p.phase_seconds)}));
    return {title: p.detail || p.phase_label || "Preparando o pedido…", percent, meta, stages,
      late: [sig.late ? sig.text : "", p.ccu_short ? "O saldo de CCUs pode não bastar até o fim. Se ele acabar, o Colab desliga a máquina e a geração se perde." : ""].filter(Boolean).join(" ")};
  }

  // Conexão e preparo. A porcentagem é a do download medido; nas outras etapas só há a posição na lista.
  function connection(p) {
    const steps = p.steps || [], active = steps.findIndex(s => s.status === "active");
    const measured = p.bytes_total > 0 && ["pulling_model", "installing_ollama"].includes(p.stage);
    const percent = measured ? Math.min(100, 100 * (p.bytes_done || 0) / p.bytes_total) : null;
    const age = num(p.signal_age_seconds);
    return {percent, headline: percent !== null ? nf(percent) + "%" : active >= 0 ? (active + 1) + " de " + steps.length : "…",
      eta: num(p.eta_seconds) ? "Faltam cerca de " + clock(p.eta_seconds) + (measured ? " neste download" : "") : "Sem previsão nesta etapa",
      signal: age === null ? "" : (age > 20 ? "Sem resposta do Colab há " : "Colab respondeu há ") + clock(age),
      machine: machine(p.machine)};
  }

  // Resumo de uma linha para listas.
  function jobLine(j) {
    const parts = [j.detail || j.phase_label || "Em andamento"];
    if (num(j.percent) !== null && !/%/.test(parts[0])) parts.push(j.percent + "%");
    if (j.media && num(j.eta_seconds) !== null) parts.push(eta(j).replace("Faltam cerca de", "faltam"));
    return parts.join(" · ");
  }

  // O que cada modelo lê. `image` vem do catálogo: referência na mídia, visão no chat.
  function reads(m) {
    const media = !!m && (m.category === "Imagem" || m.category === "Vídeo");
    const image = !!m && !m.adult && (media ? !!m.reference : !!m.vision);
    const first = media && (m.first_frame || m.reference?.first_frame);
    return {
      image, document: !!m && !media, video: false, any: !!m && (image || !media), media,
      list: [
        {id: "image", icon: "👁", on: image, name: "Imagens",
         text: !image ? "Não lê imagens" : first ? "Imagem como primeiro quadro do vídeo"
           : media ? "Imagem de referência para criar outra" : "Entende o conteúdo de fotos e prints"},
        {id: "document", icon: "📄", on: !!m && !media, name: "Documentos",
         text: media || !m ? "Não lê documentos" : "Texto e código de até 32 KiB (TXT, MD, CSV, JSON…). PDF e Word não"},
        {id: "video", icon: "🎬", on: false, name: "Vídeos", text: "Não lê vídeos"}
      ]
    };
  }
  const icons = m => reads(m).list.filter(x => x.on).map(x => x.icon).join(" ");

  function attachReason(m) {
    if (!m) return "Escolha um modelo para ver o que ele lê.";
    const r = reads(m);
    if (r.image && r.document) return "Anexar imagem ou arquivo de texto";
    if (r.image) return r.list[0].text + " · PNG, JPEG ou WebP";
    if (r.document) return "Anexar arquivo de texto. Este modelo não lê imagens";
    return (m.name || m.id) + " não aceita arquivos: lê só a descrição em texto";
  }

  // VRAM e RAM típicas, em GiB, de cada máquina do Colab. `high` é a RAM com a opção High-RAM.
  // `single`: o Colab só oferece essa GPU com memória alta, sem opção para escolher.
  // `ccu` é o gasto por hora observado ou indicativo, e `ccuHigh`, o da máquina com High-RAM.
  const MACHINES = {T4: {vram: 15, ram: 12.7, high: 51, ccu: 1.32, ccuHigh: 2.17}, L4: {vram: 22.5, ram: 53, single: true, ccu: 2.73},
    G4: {vram: 95, ram: 176, ccu: 5.2}, A100: {vram: 40, ram: 83.5, high: 167, ccu: 13.08}, H100: {vram: 80, ram: 234, ccu: 26.5}};

  // GPU que vale para o modelo: a da máquina conectada com ele ou a escolhida na tela.
  function gpuFor(m, session, chosen) {
    if (!m || !session || session.model_id !== m.id) return chosen;
    return Object.keys(MACHINES).find(g => String(session.gpu || "").includes(g)) || chosen;
  }

  // Opções de memória da GPU escolhida. `values` são os valores da opção padrão e da High-RAM.
  // Só redesenha quando a GPU muda, e guarda a escolha para quando a GPU voltar a ter opção.
  function memoryOptions(select, gpu, values) {
    if (select.dataset.gpu === gpu) return;
    if (!select.disabled) select.dataset.choice = select.value;
    const spec = MACHINES[gpu] || MACHINES.T4, single = !!spec.single;
    const option = (value, name, gib) => Object.assign(document.createElement("option"),
      {value, textContent: name + (gib ? " · " + nf(gib) + " GiB" : "")});
    select.replaceChildren(...(single ? [option(values[0], "High-RAM", spec.ram)] :
      [option(values[0], "RAM padrão", spec.ram), option(values[1], "High-RAM", spec.high)]));
    select.value = single ? values[0] : select.dataset.choice || values[0];
    select.disabled = single;
    select.title = single ? "A " + gpu + " já vem com High-RAM. O Colab não oferece outra opção de memória para ela." : "Memória RAM da máquina";
    select.dataset.gpu = gpu;
  }

  // Diz se o modelo cabe e, quando não cabe, o que falta. `live` traz a máquina já conectada, em GiB.
  function fit(m, gpu, high = false, live = null) {
    const spec = MACHINES[gpu] || MACHINES.T4;
    const vram = live?.vram || spec.vram, ram = live?.ram || (high && spec.high) || spec.ram;
    if (m.min_free_vram_gib > vram) return {ok: false, text: "Exige " + nf(m.min_free_vram_gib) + " GiB de VRAM"};
    if ((m.min_ram_gib || 0) > ram) {
      const enough = !live && !high && spec.high >= m.min_ram_gib;
      return {ok: false, text: enough ? "Ligue High-RAM" : "Exige " + nf(m.min_ram_gib) + " GiB de RAM"};
    }
    return {ok: true, text: nf(m.min_free_vram_gib) + " GiB"};
  }

  // Tempos medidos em testes reais, por GPU. Sem medida, diz isso em vez de estimar.
  function benchmarks(m) {
    if (m.category !== "Imagem" && m.category !== "Vídeo") return [];
    const time = s => s < 60 ? nf(Math.round(s)) + " s" : Math.floor(Math.round(s) / 60) + " min" + (Math.round(s) % 60 ? " " + Math.round(s) % 60 + " s" : "");
    const list = (m.benchmarks || []).map(b => ["Tempo na " + b.gpu, b.failed ? "Não funcionou: " + b.failed :
      time(b.seconds) + (b.clip_seconds ? " para " + nf(b.clip_seconds) + " s de vídeo" : " por imagem") + " · " + b.width + " × " + b.height +
      " · " + b.steps + " passos" + (b.ccu ? " · ≈ " + nf(b.ccu, 2) + " CCU" : "") + " · " + (b.runs > 1 ? "média de " + b.runs + " testes" : "1 teste") + (b.generation_only ? " · sem contar o carregamento" : "")]);
    for (const b of (m.local_benchmarks || []).slice(0, 3))
      list.push(["Neste PC · " + b.gpu, time(b.seconds) + (b.clip_seconds ? " para " + nf(b.clip_seconds) + " s de vídeo" : " por imagem") +
        " · " + b.width + " × " + b.height + " · " + (b.runs > 1 ? "média de " + b.runs + " gerações" : "1 geração") +
        (b.ratings ? " · nota " + nf(b.score) + " de 10" + (b.ratings > 1 ? " (" + b.ratings + " notas)" : "") : " · sem nota")]);
    return list.length ? list : [["Tempo medido", "Ainda não medido"]];
  }

  // Tempo de geração na GPU, só com medidas do mesmo tamanho e passos. O carregamento é fixo,
  // então em vídeo duas medidas valem mais que uma proporção.
  function estimated(m, gpu, p) {
    const like = b => (!b.width || Math.abs(b.width * b.height / (p.width * p.height) - 1) < 0.05) && (b.steps || m.defaults.steps) === p.steps;
    const measured = [...(m.local_benchmarks || []), ...(m.benchmarks || [])].filter(b => b.gpu === gpu && b.seconds && like(b));
    if (!m.defaults.frames) return measured[0]?.seconds ?? null;
    // O custo segue os quadros. As medidas usam a taxa padrão do modelo.
    const seconds = p.frames / m.defaults.fps, seen = new Set();
    const [near, other] = measured.filter(b => b.clip_seconds && !seen.has(Math.round(b.clip_seconds)) && seen.add(Math.round(b.clip_seconds)))
      .sort((a, b) => Math.abs(a.clip_seconds - seconds) - Math.abs(b.clip_seconds - seconds));
    if (!near) return null;
    if (Math.abs(near.clip_seconds - seconds) < 0.5) return near.seconds;
    if (!other) return near.seconds * seconds / near.clip_seconds;
    const slope = Math.max(0, (other.seconds - near.seconds) / (other.clip_seconds - near.clip_seconds));
    return Math.max(near.seconds / 4, near.seconds + slope * (seconds - near.clip_seconds));
  }

  // Ajustes que valem agora: os salvos por cima do padrão do modelo.
  const current = (m, values = {}) => Object.fromEntries(Object.entries(m.defaults).map(([k, v]) => [k, values[k] ?? v]));

  function timeNote(m, p, gpu) {
    const failed = (m.benchmarks || []).find(b => b.gpu === gpu && b.failed);
    if (failed) return "Na " + gpu + ": " + failed.failed + ".";
    const about = estimated(m, gpu, p);
    if (about) {
      const min = Math.max(1, Math.round(about / 60)), spec = MACHINES[gpu];
      const rate = spec && ((m.min_ram_gib || 0) > spec.ram && spec.ccuHigh || spec.ccu);
      return "Estimativa na " + gpu + ": cerca de " + [min >= 60 && Math.floor(min / 60) + " h", (min < 60 || min % 60) && min % 60 + " min"].filter(Boolean).join(" ")
        + (rate ? " e " + nf(rate * about / 3600, 2) + " CCUs" : "") + ", conforme os testes.";
    }
    return gpu ? "Esta combinação ainda não foi medida na " + gpu + ". Se faltar memória, o Studio reduz e avisa." : "";
  }

  // Durações que o modelo gera, com os quadros válidos para a taxa em uso.
  function durations(m, values = {}, gpu = "") {
    if (!m?.durations?.length || !m.defaults?.frames) return null;
    const p = current(m, values), {fps, frames} = p, stride = (m.pipeline || m.id).includes("LTX") ? 8 : 4;
    const longest = m.durations[m.durations.length - 1];
    const max = Math.max(1, Math.round(longest * m.defaults.fps / stride)) * stride + 1;
    const options = m.durations.map(s => ({seconds: s, frames: Math.max(1, Math.round(s * fps / stride)) * stride + 1}))
      .filter(o => o.frames <= max).map(o => ({...o, chosen: o.frames === frames}));
    if (!options.some(o => o.chosen)) options.push({seconds: Math.round(frames / fps * 10) / 10, frames, chosen: true, custom: true});
    return {options, note: [timeNote(m, p, gpu), m.segment_frames && options.find(o => o.chosen).frames > m.segment_frames
      ? "Passa do limite de uma geração: sai em trechos emendados. O rosto do personagem pode mudar entre trechos, e a imagem perde qualidade nos vídeos mais longos." : ""].filter(Boolean).join(" "),
      longest: "Este modelo gera até " + nf(longest) + " segundos por vídeo."};
  }

  const FORMATS = [[1, "Quadrado", "1:1", "Feed e capa"], [16 / 9, "Horizontal", "16:9", "YouTube e TV"], [9 / 16, "Vertical", "9:16", "Shorts, Reels e Stories"],
    [4 / 3, "Clássico", "4:3", "Foto deitada"], [3 / 4, "Retrato", "3:4", "Foto em pé"], [3 / 2, "Câmera", "3:2", "Paisagem"], [2 / 3, "Pôster", "2:3", "Capa e cartaz"]];
  const format = (w, h) => FORMATS.reduce((a, b) => Math.abs(Math.log(b[0] * h / w)) < Math.abs(Math.log(a[0] * h / w)) ? b : a);
  const QUALITY = {rapida: ["Rápida", "Para testar ideias"], padrao: ["Padrão", "Recomendada para o modelo"], alta: ["Alta", "Mais detalhes, demora mais"]};
  const SIZES = {menor: "Menor, sai mais rápido", padrao: "Tamanho padrão do modelo", maior: "Maior, demora mais e usa mais memória"};
  const RATES = {24: "Visual de cinema", 25: "Padrão europeu de TV", 30: "Mais fluido, comum em redes sociais"};

  // Escolhas prontas do chat. Cada opção traz só os ajustes que muda (`patch`); o resto fica como está.
  // Controle com uma opção só não vira botão: entra em `fixed`.
  function quick(m, values = {}, gpu = "") {
    if (!m?.quick || !m.defaults) return null;
    const p = current(m, values), q = m.quick, tiers = Object.keys(q.sizes), area = ([w, h]) => w * h;
    const px = ([w, h]) => w + " × " + h, sized = ([width, height]) => ({width, height});
    // Tamanho digitado no ajuste fino: os botões partem do formato e do tamanho mais próximos.
    let tier = tiers.find(t => q.sizes[t].some(s => px(s) === px([p.width, p.height]))), exact = !!tier;
    tier ||= tiers.reduce((a, b) => Math.abs(area(q.sizes[b][0]) - p.width * p.height) < Math.abs(area(q.sizes[a][0]) - p.width * p.height) ? b : a);
    const shape = format(p.width, p.height), found = q.sizes[tier].findIndex(s => format(...s) === shape), at = Math.max(0, found);
    const controls = [], fixed = [];
    const add = (key, label, value, options, only) => {
      if (options.length > 1 || (options.length && !options.some(o => o.chosen))) controls.push({key, label, value, options});
      else if (options.length) fixed.push(only || value);
    };
    const length = durations(m, values, gpu);
    if (length) {
      const now = length.options.find(o => o.chosen);
      add("duration", "Duração", nf(now.seconds) + " s", length.options.map(o => ({title: nf(o.seconds) + " segundos", chosen: o.chosen, patch: {frames: o.frames},
        detail: o.custom ? "Do ajuste fino" : m.segment_frames && o.frames > m.segment_frames ? "Em trechos emendados" : ""})), nf(now.seconds) + " s de vídeo");
    }
    add("format", "Formato", shape[1] + " " + shape[2], q.sizes[tier].map((s, i) => {
      const f = format(...s);
      return {title: f[1] + " " + f[2], detail: f[3] + " · " + px(s), shape: s, chosen: exact && i === at, patch: sized(s)};
    }), px([p.width, p.height]));
    const quality = Object.entries(q.quality || {}).map(([k, [steps, t]]) => {
      const s = q.sizes[t][at];
      return {name: QUALITY[k][0], title: QUALITY[k][0], detail: QUALITY[k][1] + " · " + px(s) + " · " + steps + " passos",
        chosen: exact && t === tier && steps === p.steps, patch: {steps, ...sized(s)}};
    });
    add("quality", "Qualidade", quality.find(o => o.chosen)?.name || "Personalizada", quality);
    if (tiers.length > 1) add("size", "Resolução", px([p.width, p.height]), tiers.map(t => {
      const s = q.sizes[t][at];
      return {title: px(s), detail: SIZES[t], shape: s, scale: Math.sqrt(area(s) / Math.max(...tiers.map(x => area(q.sizes[x][at])))), chosen: exact && t === tier, patch: sized(s)};
    }));
    if (q.fps) add("fps", "Taxa de quadros", p.fps + " fps", q.fps.map(fps => {
      // A duração se mantém ao trocar a taxa. Se passar do limite do modelo, vale a maior que couber.
      const now = p.frames / p.fps, fit = durations(m, {...values, fps, frames: 0}, gpu).options.filter(o => !o.custom);
      const best = fit.reduce((a, b) => Math.abs(b.seconds - now) < Math.abs(a.seconds - now) ? b : a), top = fit[fit.length - 1].seconds;
      return {title: fps + " quadros por segundo", chosen: fps === p.fps, patch: {fps, frames: best.frames},
        detail: [RATES[fps], top < m.durations[m.durations.length - 1] ? "até " + nf(top) + " s de vídeo" : ""].filter(Boolean).join(" · ")};
    }), p.fps + " quadros por segundo");
    add("steps", "Passos", String(p.steps), q.steps.map(steps => ({title: steps + " passos", chosen: steps === p.steps, patch: {steps},
      detail: steps === m.defaults.steps ? "Recomendado" : steps < m.defaults.steps ? "Mais rápido, menos detalhes" : "Mais lento, pode refinar detalhes"})), p.steps + " passos");
    const keys = ["steps", "width", "height", "frames", "fps"].filter(k => k in m.defaults);
    return {controls, changed: keys.some(k => p[k] !== m.defaults[k]), reset: Object.fromEntries(keys.map(k => [k, m.defaults[k]])),
      note: [length ? length.note : timeNote(m, p, gpu), length?.longest, fixed.length ? "Fixo neste modelo: " + fixed.join(", ") + "." : ""].filter(Boolean).join(" ")};
  }

  // Por quanto tempo insistir quando o Colab não entrega a GPU. A escolha vale até fechar o app.
  let waitChoice = null;
  function waitOptions(standard) {
    const name = m => [m >= 60 && Math.floor(m / 60) + " h", m % 60 && m % 60 + " min"].filter(Boolean).join(" ");
    const current = waitChoice ?? standard;
    return [...new Set([0, 30, 60, 120, 240, standard])].sort((a, b) => a - b)
      .map(value => ({value, label: value ? "tentar por até " + name(value) : "não esperar", selected: value === current}));
  }
  const setWait = value => { waitChoice = value; };
  const waitMinutes = () => waitChoice;
  function waitBox(standard) {
    const make = (tag, props, ...kids) => { const n = Object.assign(document.createElement(tag), props); n.append(...kids); return n; };
    const select = make("select", {}, ...waitOptions(standard).map(o => make("option", {value: o.value, textContent: o.label, selected: o.selected})));
    select.onchange = () => setWait(Number(select.value));
    return make("div", {className: "wait-box"}, make("label", {}, "Se não houver vaga: ", select),
      make("div", {className: "small muted", textContent: "A espera não gasta CCUs, e você pode cancelar. O PC precisa ficar ligado, com o Studio aberto."}));
  }

  // Botões com lista no chat. `send` recebe os ajustes da opção e grava nos ajustes do modelo.
  function quickBox(view, send) {
    const make = (tag, props, ...kids) => { const n = Object.assign(document.createElement(tag), props); n.append(...kids); return n; };
    const row = make("div", {className: "quick-row"}), note = make("div", {className: "rating-note", textContent: view.note});
    const menu = make("div", {className: "quick-menu", hidden: true}), box = make("div", {className: "quick"}, menu, row, note);
    let opened = null;
    const close = () => { menu.hidden = true; opened?.setAttribute("aria-expanded", "false"); opened = null; };
    const pick = async patch => {
      for (const b of box.querySelectorAll("button")) b.disabled = true;
      try { await send(patch); }
      catch { note.textContent = "Não foi possível salvar a escolha. Tente de novo."; }
      for (const b of box.querySelectorAll("button")) b.disabled = false;
      close();
    };
    const drawing = o => {
      const [w, h] = o.shape, unit = 30 * (o.scale || 1) / Math.max(w, h), icon = make("span", {className: "quick-shape"}, make("i", {}));
      Object.assign(icon.firstChild.style, {width: Math.round(w * unit) + "px", height: Math.round(h * unit) + "px"});
      icon.setAttribute("aria-hidden", "true");
      return icon;
    };
    menu.setAttribute("role", "group");
    for (const c of view.controls) {
      const now = c.options.find(o => o.chosen);
      const b = make("button", {type: "button", className: "quick-button"}, ...(c.key === "format" && now?.shape ? [drawing(now)] : []),
        make("span", {}, make("small", {textContent: c.label}), make("b", {textContent: c.value})));
      b.setAttribute("aria-expanded", "false");
      b.onclick = () => {
        const same = opened === b;
        close();
        if (same) return;
        menu.setAttribute("aria-label", c.label);
        menu.replaceChildren(...c.options.map(o => {
          const item = make("button", {type: "button", className: "quick-option" + (o.chosen ? " chosen" : "")}, ...(o.shape ? [drawing(o)] : []),
            make("span", {}, make("b", {textContent: o.title}), ...(o.detail ? [make("small", {textContent: o.detail})] : [])));
          item.setAttribute("aria-pressed", String(o.chosen));
          item.onclick = () => o.chosen ? close() : pick(o.patch);
          return item;
        }));
        menu.hidden = false;
        opened = b;
        b.setAttribute("aria-expanded", "true");
      };
      row.append(b);
    }
    if (view.changed) {
      const b = make("button", {type: "button", className: "rating-change", textContent: "Voltar ao padrão"});
      b.onclick = () => pick(view.reset);
      row.append(b);
    }
    box.onkeydown = e => { if (e.key === "Escape" && opened) { e.stopPropagation(); const b = opened; close(); b.focus(); } };
    // Um clique fora fecha a lista. O ouvinte sai sozinho quando a caixa é trocada.
    const outside = e => { if (!box.isConnected) document.removeEventListener("pointerdown", outside); else if (!box.contains(e.target)) close(); };
    document.addEventListener("pointerdown", outside);
    return box;
  }

  // Pergunta mostrada depois de cada imagem ou vídeo. `send` grava a nota e devolve uma Promise.
  function ratingBox(bench, send) {
    const make = (tag, props, ...kids) => { const n = Object.assign(document.createElement(tag), props); n.append(...kids); return n; };
    const box = make("div", {className: "rating"}), took = "Levou " + clock(bench.seconds) + (bench.gpu ? " na " + bench.gpu : "");
    const ask = () => {
      const row = make("div", {className: "rating-row"}), status = make("div", {className: "rating-note",
        textContent: took + ". A nota fica só no PC, sem o pedido nem o arquivo."});
      row.setAttribute("role", "group");
      row.setAttribute("aria-label", "Nota de 1 a 10");
      for (let n = 1; n <= 10; n++) {
        const b = make("button", {type: "button", className: "rating-button" + (n === bench.score ? " chosen" : ""), textContent: n});
        b.setAttribute("aria-label", "Nota " + n + " de 10");
        b.onclick = async () => {
          for (const x of row.children) x.disabled = true;
          try { await send(n); bench = {...bench, score: n}; done(); }
          catch { for (const x of row.children) x.disabled = false; status.textContent = "Não foi possível gravar a nota. Tente de novo."; }
        };
        row.append(b);
      }
      box.replaceChildren(make("div", {className: "rating-title", textContent: "De 1 a 10, quanto o resultado seguiu o seu pedido?"}), row, status);
    };
    const done = () => {
      const change = make("button", {type: "button", className: "rating-change", textContent: "Mudar nota"});
      change.onclick = ask;
      box.replaceChildren(make("div", {className: "rating-note", textContent: "Sua nota: " + bench.score + " de 10 · " + took + " "}, change));
    };
    if (bench.score) done(); else ask();
    return box;
  }

  const USE_NOTICE = "Os vídeos são para uso não comercial e servem de base para criação de conteúdo. " +
    "Usar fora da licença do modelo, inclusive em canal monetizado, é por conta e risco de quem usa.";

  function details(m) {
    const media = m.category === "Imagem" || m.category === "Vídeo";
    const rows = [["Faz", media ? "Gera " + m.category.toLowerCase() : "Conversa e código, em texto"],
      ["VRAM livre", nf(m.min_free_vram_gib) + " GiB (estimativa)"]];
    if (m.min_ram_gib) rows.push(["RAM da máquina", nf(m.min_ram_gib) + " GiB ou mais"]);
    if (m.download_size_gb) rows.push(["Download", nf(m.download_size_gb) + " GB na máquina do Colab"]);
    if (m.quantization) rows.push(["Precisão", m.quantization]);
    if (media && m.defaults) rows.push(["Padrão", m.defaults.width + " × " + m.defaults.height +
      (m.defaults.frames ? " · " + m.defaults.frames + " quadros" : "") + " · " + m.defaults.steps + " passos"]);
    if (m.category === "Vídeo") rows.push(["Som", m.audio ? "Gera junto com o vídeo" : "Vídeo sem som"]);
    if (m.durations?.length) rows.push(["Duração", m.durations.map(s => nf(s) + " s").join(", ") + (m.segment_frames ? " (as maiores saem em trechos)" : "")]);
    for (const [k, v] of benchmarks(m)) rows.push([k, v]);
    if (m.license) rows.push(["Licença", m.license]);
    if (m.commercial_use) rows.push(["Uso comercial", m.commercial_use]);
    if (m.category === "Vídeo") rows.push(["Aviso de uso", USE_NOTICE]);
    if (m.gated) rows.push(["Acesso", "Exige aceite no Hugging Face"]);
    return rows;
  }
  return {clock, machine, signal, eta, job, connection, jobLine, reads, icons, attachReason, details, benchmarks, ratingBox, durations, quick, quickBox, waitOptions, setWait, waitMinutes, waitBox, fit, gpuFor, memoryOptions, MACHINES};
})();
if (typeof module !== "undefined") module.exports = SltShared;
