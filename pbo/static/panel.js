// Recarga la página de máquinas cuando cambia algo, salvo que se esté usando un formulario.
if (location.pathname === "/") {
  let last = null;
  setInterval(async () => {
    try {
      const r = await fetch("/estado");
      if (r.status === 401) return location.assign("/entrar");
      const now = JSON.stringify((await r.json()).v);
      const busy = document.querySelector("details[open], tr.more:not([hidden]), :checked[form]") || document.activeElement?.matches("input,select");
      if (last !== null && now !== last && !busy) return location.replace("/");
      if (last === null || !busy) last = now;
    } catch { /* sin conexión: se vuelve a intentar */ }
  }, 5000);
}

// Copiar órdenes. El portapapeles moderno solo funciona con HTTPS, así que hay un segundo camino.
for (const button of document.querySelectorAll("button[data-copy]")) {
  button.addEventListener("click", async () => {
    const area = document.getElementById(button.dataset.copy);
    let done = false;
    try { await navigator.clipboard.writeText(area.value); done = true; } catch {
      area.focus(); area.select(); done = document.execCommand("copy");
    }
    button.textContent = done ? "Copiado" : "Selecciónalo y cópialo a mano";
    setTimeout(() => { button.textContent = "Copiar"; }, 2500);
  });
}

// Abre y cierra la fila de detalle que hay debajo de cada fila de una tabla.
for (const button of document.querySelectorAll("button[data-more]")) {
  button.addEventListener("click", () => {
    const row = document.getElementById(button.dataset.more);
    row.hidden = !row.hidden;
    button.setAttribute("aria-expanded", String(!row.hidden));
  });
}
