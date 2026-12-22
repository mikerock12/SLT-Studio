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
