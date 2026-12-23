"use strict";

// Todos os modelos continuam visíveis. A marca de VRAM é uma estimativa, não um filtro.
function studioCatalog(overview, vram, fits = m => m.min_free_vram_gib <= vram) {
  // Modelos uncensored só aparecem depois da confirmação de maioridade nos Ajustes.
  const visible = m => !m.adult || overview.adult_enabled === true;
  const groups = [
    ["Código e chat", (overview.models || []).filter(visible)],
    ...["Imagem", "Vídeo"].map(category => [category, (overview.media || []).filter(m => m.category === category && visible(m))])
  ];
  return groups.map(([label, models]) => ({
    label, items: models.map(m => ({
      id: m.id,
      label: (fits(m) ? "✓ " : "⚠ ") + (m.name || m.display_name || m.id) +
        (m.adult ? "  ·  uncensored" : "") +
        "  ·  " + m.download_size_gb + " GB  ·  " + m.min_free_vram_gib + " GiB VRAM" +
        (m.reference ? "  ·  Referência" : "") +
        (m.gated ? "  ·  Acesso HF" : "")
    }))
  }));
}
if (typeof module !== "undefined") module.exports = studioCatalog;
