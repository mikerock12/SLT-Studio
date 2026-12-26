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

test("escolhas prontas: toda opção de todo modelo é válida e aparece marcada depois do clique", () => {
  for (const m of require("../config/media.json")) {
    const ltx = m.pipeline.startsWith("LTX"), side = ltx || m.id.includes("TI2V") ? 32 : 16, stride = ltx ? 8 : 4;
    const start = S.quick(m, {}, "L4"), seen = new Set(), todo = [{}];
    assert.equal(start.changed, false, m.id);
    assert.ok(start.controls.every(c => c.options.length > 1 && c.options.filter(o => o.chosen).length === 1), m.id);
    while (todo.length) {
      const values = todo.pop();
      for (const c of S.quick(m, values, "L4").controls) for (const o of c.options) {
        const next = {...values, ...o.patch}, key = JSON.stringify(Object.entries(next).sort());
        const p = {...m.defaults, ...next}, again = S.quick(m, next, "L4").controls.find(x => x.key === c.key);
        assert.ok(again.options.find(x => x.title === o.title)?.chosen, m.id + " " + c.key + " " + o.title);
        assert.ok(p.width % side === 0 && p.height % side === 0, m.id + " " + p.width + "x" + p.height);
        if (p.frames) assert.equal((p.frames - 1) % stride, 0, m.id);
        if (!seen.has(key)) { seen.add(key); todo.push(next); }
      }
    }
    assert.deepEqual({...m.defaults, ...start.reset}, m.defaults);
  }
});

test("escolhas prontas: só o que o modelo aceita vira botão", () => {
  const media = require("../config/media.json"), of = (id, v) => S.quick(media.find(m => m.id.includes(id)), v, "L4");
  const keys = (id, v) => of(id, v).controls.map(c => c.key);
  assert.deepEqual(keys("Z-Image"), ["format", "quality", "size", "steps"]);
  assert.deepEqual(keys("LTX-2.3"), ["duration", "format", "quality", "size", "fps"]);
  assert.match(of("LTX-2.3").note, /Fixo neste modelo: 8 passos/);
  assert.deepEqual(keys("CogVideoX"), ["quality", "steps"]);
  assert.match(of("CogVideoX").note, /6 s de vídeo, 720 × 480, 8 quadros por segundo/);
  assert.equal(S.quick({id: "chat"}, {}, "L4"), null);
});

test("escolhas prontas: formato, qualidade e taxa preservam o resto", () => {
  const media = require("../config/media.json"), ltx = media.find(m => m.id.includes("13B"));
  const opt = (values, key, text) => S.quick(ltx, values, "L4").controls.find(c => c.key === key).options.find(o => o.title.includes(text));
  let v = {seed: 7, ...opt({}, "format", "Vertical").patch};
  v = {...v, ...opt(v, "quality", "Alta").patch};
  assert.deepEqual([v.width, v.height, v.seed], [704, 1216, 7]);
  v = {...v, ...opt(v, "duration", "10 seg").patch};
  v = {...v, ...opt(v, "fps", "30").patch};
  assert.equal(S.durations(ltx, v, "L4").options.find(o => o.chosen).seconds, 10);
  assert.match(S.quick(ltx, v, "L4").note, /ainda não foi medida/);
  const long = {...opt({}, "duration", "30 seg").patch};
  assert.match(opt(long, "fps", "30").detail, /até 20 s/);
  const custom = S.quick(ltx, {width: 800, height: 448, steps: 8}, "L4");
  assert.equal(custom.controls.find(c => c.key === "quality").value, "Personalizada");
  assert.ok(custom.controls.find(c => c.key === "format").options.every(o => !o.chosen));
});

test("tempo de espera por vaga: padrão, escolha e valor fora da lista", () => {
  const chosen = m => S.waitOptions(m).filter(o => o.selected).map(o => o.label);
  assert.deepEqual(chosen(30), ["tentar por até 30 min"]);
  assert.deepEqual(chosen(0), ["não esperar"]);
  assert.deepEqual(S.waitOptions(90).map(o => o.value), [0, 30, 60, 90, 120, 240]);
  assert.deepEqual(chosen(90), ["tentar por até 1 h 30 min"]);
  assert.equal(S.waitMinutes(), null);
  S.setWait(120);
  assert.deepEqual([chosen(30), S.waitMinutes()], [["tentar por até 2 h"], 120]);
  S.setWait(null);
});

test("gasto: aparece com o tempo estimado, antes e durante a geração", () => {
  const run = {active: true, media: "mp4", eta_seconds: 5400, signal_age_seconds: 2, ccu_spent: 0.33, ccu_total: 3.33};
  assert.ok(S.job(run).meta.includes("Gasto estimado: cerca de 3,33 CCUs (0,33 até agora)"));
  assert.ok(S.job({...run, ccu_total: null}).meta.includes("Gasto até agora: cerca de 0,33 CCUs"));
  assert.ok(!S.job({active: true, media: "png"}).meta.some(t => /CCU/.test(t)));
  assert.match(S.job({...run, ccu_short: true}).late, /saldo de CCUs pode não bastar/);
  assert.equal(S.job(run).late, "");
  const m = {id: "x", min_ram_gib: 37, durations: [3], defaults: {steps: 30, width: 848, height: 480, fps: 24, frames: 73},
    benchmarks: [{gpu: "T4", seconds: 6000, clip_seconds: 3, width: 848, height: 480, steps: 30}]};
  assert.match(S.durations(m, {}, "T4").note, /cerca de 1 h 40 min e 3,62 CCUs/);
  assert.match(S.durations({...m, min_ram_gib: 8}, {}, "T4").note, /e 2,2 CCUs/);
});
