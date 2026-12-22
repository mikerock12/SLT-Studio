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

  // Andamento de um pedido do chat (texto, imagem ou vídeo).
  function job(p) {
    p = p || {};
    const percent = num(p.percent);
    const sig = p.media ? signal(p) : {text: "", late: false};
    const meta = ["Tempo: " + clock(p.elapsed_seconds)];
    if (p.media && !p.cancelled) meta.push(eta(p));
    if (num(p.seconds_per_step) && p.phase === "generate") meta.push(nf(p.seconds_per_step, 2) + " s por passo");
    if (Number(p.attempts) > 1) meta.push("Tentativa " + p.attempts);
    if (p.media && machine(p.machine)) meta.push(machine(p.machine));
    if (sig.text && !sig.late) meta.push(sig.text);
    const stages = (p.stages || []).map(s => ({label: s.label, done: s.status === "done",
      time: s.status === "done" ? clock(s.seconds) : clock(p.phase_seconds)}));
    return {title: p.detail || p.phase_label || "Preparando o pedido…", percent, meta, stages, late: sig.late ? sig.text : ""};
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

  function details(m) {
    const media = m.category === "Imagem" || m.category === "Vídeo";
    const rows = [["Faz", media ? "Gera " + m.category.toLowerCase() : "Conversa e código, em texto"],
      ["VRAM livre", nf(m.min_free_vram_gib) + " GiB (estimativa)"]];
    if (m.download_size_gb) rows.push(["Download", nf(m.download_size_gb) + " GB na máquina do Colab"]);
    if (m.quantization) rows.push(["Precisão", m.quantization]);
    if (media && m.defaults) rows.push(["Padrão", m.defaults.width + " × " + m.defaults.height +
      (m.defaults.frames ? " · " + m.defaults.frames + " quadros" : "") + " · " + m.defaults.steps + " passos"]);
    if (m.license) rows.push(["Licença", m.license]);
    if (m.gated) rows.push(["Acesso", "Exige aceite no Hugging Face"]);
    return rows;
  }
  return {clock, machine, signal, eta, job, connection, jobLine, reads, icons, attachReason, details};
})();
if (typeof module !== "undefined") module.exports = SltShared;
