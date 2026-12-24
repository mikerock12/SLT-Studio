const test = require("node:test"), assert = require("node:assert/strict");
const S = require("../src/aihub/web/shared.js");

test("andamento sem medida nunca vira 0%", () => {
  const v = S.job({active: true, media: "png", percent: null, eta_seconds: null, elapsed_seconds: 500, signal_age_seconds: 4,
    detail: "Carregando", stages: [{label: "Fila", status: "done", seconds: 3}, {label: "Carregando", status: "active"}], phase_seconds: 61});
  assert.equal(v.percent, null);
  assert.ok(v.meta.includes("Sem previsão ainda") && v.meta.includes("Tempo: 8 min 20 s"));
  assert.equal(v.late, "");
  assert.deepEqual(v.stages.map(s => s.time), ["3 s", "1 min 1 s"]);
  assert.equal(S.jobLine({detail: "Carregando", percent: null}), "Carregando");
});

test("silêncio do Colab vira aviso e o tempo diz o que cobre", () => {
  const v = S.job({active: true, media: "png", percent: 40, eta_seconds: 30, eta_scope: "etapa", signal_age_seconds: 45});
  assert.match(v.late, /Sem resposta do Colab há 45 s/);
  assert.ok(v.meta.includes("Faltam cerca de 30 s nesta etapa"));
  assert.equal(S.job({percent: 0, media: "png"}).percent, 0);
  assert.equal(S.eta({eta_seconds: 0}), "Além do tempo previsto");
});

test("conexão mostra a porcentagem só do download", () => {
  const steps = [{status: "done"}, {status: "active"}, {status: "pending"}];
  assert.deepEqual([S.connection({stage: "allocating", percent: 25, steps}).percent, S.connection({stage: "allocating", steps}).headline], [null, "2 de 3"]);
  assert.equal(S.connection({stage: "pulling_model", bytes_done: 5, bytes_total: 20, percent: 53, steps}).headline, "25%");
});

test("anexos por modelo", () => {
  const image = {name: "A", category: "Imagem", reference: true}, plain = {name: "B", category: "Imagem", reference: null};
  const video = {name: "C", category: "Vídeo", reference: {first_frame: true}}, seen = {id: "d", vision: true}, text = {id: "e", vision: false};
  assert.deepEqual([image, plain, video, seen, text].map(S.icons), ["👁", "", "👁", "👁 📄", "📄"]);
  assert.equal(S.reads(plain).any, false);
  assert.match(S.attachReason(plain), /não aceita arquivos/);
  assert.match(S.reads(video).list[0].text, /primeiro quadro/);
  assert.equal(S.reads({...image, adult: true}).any, false);
  assert.ok([image, plain, video, seen, text].every(m => !S.reads(m).video));
});

test("tempos medidos aparecem por GPU e a falta de medida é dita", () => {
  const video = {category: "Vídeo", benchmarks: [
    {gpu: "L4", seconds: 206, clip_seconds: 5.1, width: 832, height: 480, steps: 4, ccu: 0.156, runs: 4},
    {gpu: "T4", failed: "faltou memória"}]};
  assert.deepEqual(S.benchmarks(video), [
    ["Tempo na L4", "3 min 26 s para 5,1 s de vídeo · 832 × 480 · 4 passos · ≈ 0,16 CCU · média de 4 testes"],
    ["Tempo na T4", "Não funcionou: faltou memória"]]);
  assert.deepEqual(S.benchmarks({category: "Imagem"}), [["Tempo medido", "Ainda não medido"]]);
  assert.match(S.benchmarks({category: "Imagem", benchmarks: [{gpu: "L4", seconds: 9.4, width: 1024, height: 1024, steps: 9, runs: 1}]})[0][1], /^9 s por imagem · 1024 × 1024 · 9 passos · 1 teste$/);
  assert.deepEqual(S.benchmarks({category: "Chat"}), []);
  assert.deepEqual(S.benchmarks({category: "Vídeo", local_benchmarks: [
    {gpu: "L4", seconds: 220, clip_seconds: 5.1, width: 832, height: 480, runs: 3, score: 8.5, ratings: 2},
    {gpu: "T4", seconds: 90, clip_seconds: 2, width: 832, height: 480, runs: 1, score: null, ratings: 0}]}), [
    ["Neste PC · L4", "3 min 40 s para 5,1 s de vídeo · 832 × 480 · média de 3 gerações · nota 8,5 de 10 (2 notas)"],
    ["Neste PC · T4", "1 min 30 s para 2 s de vídeo · 832 × 480 · 1 geração · sem nota"]]);
});

test("vídeo traz o aviso de uso e todo modelo de mídia diz se permite uso comercial", () => {
  const media = require("../config/media.json");
  for (const m of media) {
    const rows = new Map(S.details(m));
    assert.ok(rows.get("Uso comercial"), m.id);
    assert.equal(/não comercial.*conta e risco/.test(rows.get("Aviso de uso") || ""), m.category === "Vídeo", m.id);
  }
});

test("duração: opções do modelo, escolha atual e tempo estimado pela GPU", () => {
  const media = require("../config/media.json"), ltx = media.find(m => m.id.includes("13B")), rapid = media.find(m => m.id.includes("Rapid"));
  const d = S.durations(ltx, {frames: 361}, "T4");
  assert.deepEqual(d.options.map(o => o.seconds), ltx.durations);
  assert.equal(d.options.find(o => o.chosen).seconds, 15);
  assert.match(d.note, /Estimativa na T4.*trechos/);
  assert.match(S.durations(rapid, {}, "T4").note, /passou de 23 min/);
  assert.equal(S.durations(rapid, {}, "L4").options.find(o => o.chosen).frames, 81);
  assert.ok(S.durations(ltx, {frames: 65}, "L4").options.at(-1).custom);
  assert.equal(S.durations(media.find(m => m.category === "Imagem"), {}, "L4"), null);
});

test("som: só os modelos que geram áudio avisam", () => {
  const media = require("../config/media.json").filter(m => m.category === "Vídeo"), row = m => S.details(m).find(r => r[0] === "Som")[1];
  assert.deepEqual(media.filter(m => row(m) === "Gera junto com o vídeo").map(m => m.id), ["Lightricks/LTX-2.3"]);
});

test("duração: duas medidas separam o carregamento do tempo por segundo", () => {
  const m = {category: "Vídeo", pipeline: "LTX2Pipeline", defaults: {frames: 121, fps: 24}, durations: [3, 5, 10, 15],
    benchmarks: [{gpu: "L4", seconds: 230, clip_seconds: 5}, {gpu: "L4", seconds: 283, clip_seconds: 10}]};
  const at = (frames, x = m) => Number(S.durations(x, {frames}, "L4").note.match(/cerca de (\d+) min/)[1]);
  assert.deepEqual([at(121), at(241), at(361)], [4, 5, 6]);
  assert.equal(at(241, {...m, benchmarks: m.benchmarks.slice(0, 1)}), 8);
});

test("memória: a L4 já aparece como High-RAM e a escolha volta nas GPUs com opção", () => {
  const old = globalThis.document;
  globalThis.document = {createElement: () => ({})};
  try {
    const select = {value: "standard", dataset: {}, replaceChildren(...o) { this.options = o; this.value = o[0].value; }};
    const draw = gpu => S.memoryOptions(select, gpu, ["standard", "high_mem"]);
    draw("L4");
    assert.deepEqual(select.options.map(o => o.textContent), ["High-RAM · 53 GiB"]);
    assert.equal(select.disabled, true);
    assert.equal(select.value, "standard");
    draw("T4");
    assert.deepEqual(select.options.map(o => o.value), ["standard", "high_mem"]);
    assert.equal(select.disabled, false);
    assert.equal(select.value, "standard");
    select.value = "high_mem";
    draw("T4");
    assert.equal(select.value, "high_mem");
    draw("L4");
    draw("A100");
    assert.equal(select.value, "high_mem");
    assert.match(select.options[1].textContent, /High-RAM · 167 GiB/);
  } finally { globalThis.document = old; }
});

test("GPU do modelo: sem máquina ou sem modelo de mídia vale a escolhida na tela", () => {
  const media = {id: "video"}, session = {model_id: "video", gpu: "NVIDIA L4"};
  assert.equal(S.gpuFor(undefined, null, "T4"), "T4");
  assert.equal(S.gpuFor(undefined, session, "T4"), "T4");
  assert.equal(S.gpuFor(media, null, "T4"), "T4");
  assert.equal(S.gpuFor(media, {model_id: "outro", gpu: "A100"}, "T4"), "T4");
  assert.equal(S.gpuFor(media, session, "T4"), "L4");
  assert.equal(S.gpuFor(media, {model_id: "video"}, "T4"), "T4");
});
