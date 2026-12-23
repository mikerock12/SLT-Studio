const test = require("node:test");
const assert = require("node:assert/strict");
const catalog = require("../src/aihub/web/catalog.js");
const media = require("../config/media.json");
test("a barra inclui código, imagem e vídeo sem ocultar modelos grandes", () => {
  const groups = catalog({models:[{id:"coder",min_free_vram_gib:10,download_size_gb:4}],media},22.5);
  assert.deepEqual(groups.map(g=>g.items.length),[1,8,8]);
  assert.equal(new Set(groups.flatMap(g=>g.items.map(m=>m.id))).size,17);
  assert.ok(groups[1].items.some(m=>m.label.includes("Acesso HF")));
  assert.ok(groups[1].items.some(m=>m.label.startsWith("⚠")));
});

test("referência só nos modelos com pipeline de imagem ou primeiro quadro verificado", () => {
  const ids = media.filter(m => m.reference).map(m => m.id);
  assert.equal(ids.length, 12);
  for (const blocked of ["zai-org/CogVideoX-2b","tencent/HunyuanVideo-1.5","Wan-AI/Wan2.2-T2V-A14B"])
    assert.ok(!ids.includes(blocked));
  for (const m of media.filter(m => m.reference))
    assert.equal(m.reference.first_frame, m.category === "Vídeo");
  const labels = catalog({models:[],media},80).flatMap(g=>g.items.map(i=>i.label));
  assert.equal(labels.filter(l=>l.includes("Referência")).length, 12);
});

test("modelos uncensored ficam ocultos até a confirmação e nunca aceitam referência", () => {
  const adult = media.filter(m => m.adult);
  assert.ok(adult.length >= 1);
  for (const m of adult) assert.ok(!m.reference, m.id + " não pode aceitar referência");
  const hidden = catalog({models:[{id:"x",adult:true,min_free_vram_gib:1,download_size_gb:1}],media},80);
  assert.ok(!hidden.flatMap(g=>g.items).some(i=>i.label.includes("uncensored")));
  const shown = catalog({adult_enabled:true,models:[{id:"x",adult:true,min_free_vram_gib:1,download_size_gb:1}],media},80);
  assert.ok(shown.flatMap(g=>g.items).some(i=>i.label.includes("uncensored")));
});
