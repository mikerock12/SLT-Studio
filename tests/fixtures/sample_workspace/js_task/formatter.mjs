export function formatSessionBadge(name, gpu, active) {
  const state = active ? "ACTIVE" : "STOPPED";
  return `[${name}] ${gpu.toUpperCase()} (${state})`;
}
