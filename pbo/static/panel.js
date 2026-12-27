// Recarga la página de máquinas cuando cambia algo, salvo que se esté usando un formulario.
if (location.pathname === "/") {
  let last = null;
  setInterval(async () => {
    try {
      const r = await fetch("/estado");
      if (r.status === 401) return location.assign("/entrar");
      const now = JSON.stringify((await r.json()).v);
      const busy = document.querySelector("details[open]") || document.activeElement?.matches("input,select");
      if (last !== null && now !== last && !busy) return location.replace("/");
      if (last === null || !busy) last = now;
    } catch { /* sin conexión: se vuelve a intentar */ }
  }, 5000);
}
