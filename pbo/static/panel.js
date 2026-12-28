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

// Filtros en las cabeceras: `data-f="text"` busca y `data-f="list"` elige uno de los valores que hay en la columna.
for (const table of document.querySelectorAll("table[data-filter]")) {
  const heads = [...table.tHead.rows[0].cells], bodies = [...table.tBodies], key = "filtro-" + table.dataset.filter;
  const value = (body, i) => body.rows[0].cells[i].textContent.trim().replace(/\s+/g, " ");
  const plain = (t) => t.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  const row = table.tHead.insertRow(), fields = [];
  row.className = "filters";
  let saved = {};
  try { saved = JSON.parse(sessionStorage.getItem(key)) || {}; } catch { /* sin almacenamiento */ }
  heads.forEach((head, i) => {
    const cell = row.appendChild(document.createElement("th"));
    if (head.classList.contains("opt")) cell.className = "opt";
    if (!head.dataset.f) return;
    const list = head.dataset.f === "list", field = document.createElement(list ? "select" : "input");
    field.setAttribute("aria-label", "Filtrar por " + head.textContent);
    if (list) {
      field.add(new Option(matchMedia("(max-width: 760px)").matches ? head.textContent : "todo", ""));
      for (const v of [...new Set(bodies.map((b) => value(b, i)))].sort()) field.add(new Option(v, v));
    } else field.placeholder = head.textContent;
    field.value = saved[head.textContent] ?? "";
    if (field.selectedIndex === -1) field.value = "";
    field.addEventListener("input", apply);
    cell.append(field);
    fields.push({ field, i, list, name: head.textContent });
  });
  const clear = document.createElement("button");
  clear.type = "button"; clear.className = "link"; clear.textContent = "Limpiar";
  clear.addEventListener("click", () => { fields.forEach((f) => { f.field.value = ""; }); apply(); });
  row.lastElementChild.append(clear);
  function apply() {
    const on = fields.filter((f) => f.field.value.trim());
    let shown = 0;
    for (const body of bodies) {
      const ok = on.every(({ field, i, list }) => list ? value(body, i) === field.value : plain(value(body, i)).includes(plain(field.value.trim())));
      body.hidden = !ok;
      shown += ok;
    }
    const count = document.querySelector("[data-shown]");
    if (count) { count.hidden = !on.length; count.textContent = `Filtro: ${shown} de ${bodies.length}`; }
    clear.hidden = !on.length;
    try { sessionStorage.setItem(key, JSON.stringify(Object.fromEntries(on.map((f) => [f.name, f.field.value])))); } catch { /* da igual */ }
  }
  apply();
}
