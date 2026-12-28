// Textos que escribe el navegador, en el idioma de la página.
const words = document.documentElement.lang === "es" ? {
  copied: "Copiado", copy: "Copiar", byHand: "Selecciónalo y cópialo a mano", marked: (n) => `Borrar las marcadas (${n})`,
  all: "todo", filterBy: "Filtrar por ", clear: "Limpiar", shown: (n, all) => `Filtro: ${n} de ${all}`,
  zones: (app, mine, at, local) => `La app usa la hora de ${app} y tu navegador la de ${mine}. La revisión de las ${at} empieza a las ${local} de tu hora. `,
  use: "Usar ", change: "Cambiarla en Ajustes", now: "ahora mismo",
} : {
  copied: "Copied", copy: "Copy", byHand: "Select it and copy it by hand", marked: (n) => `Delete the ticked ones (${n})`,
  all: "all", filterBy: "Filter by ", clear: "Clear", shown: (n, all) => `Filter: ${n} of ${all}`,
  zones: (app, mine, at, local) => `The app runs on ${app} time and your browser on ${mine}. The ${at} review starts at ${local} your time. `,
  use: "Use ", change: "Change it in Settings", now: "just now",
};

// Todo botón que manda algo dice que está en ello hasta que llega la respuesta, y no se puede pulsar dos veces.
let sending = false;
function working(button, on) {
  if (on === (button.getAttribute("aria-busy") === "true")) return;
  if (on) {
    button.dataset.label = button.textContent;
    button.style.minWidth = button.offsetWidth + "px";
    if (button.dataset.busy) button.textContent = button.dataset.busy;
    button.setAttribute("aria-busy", "true");
  } else {
    button.textContent = button.dataset.label;
    button.style.minWidth = "";
    button.removeAttribute("aria-busy");
  }
}
document.addEventListener("submit", (event) => {
  if (event.defaultPrevented) return;
  if (sending) return event.preventDefault();
  sending = true;
  const button = event.submitter || event.target.querySelector("button");
  if (button) working(button, true);
  if (button?.matches("[data-reads]")) look(400);
});
// Al volver atrás, el navegador puede enseñar la página tal como se quedó.
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  sending = false;
  document.querySelectorAll("[aria-busy=true]").forEach((b) => working(b, false));
});

// De cuándo son los datos, contado desde ahora.
function ages() {
  const text = new Intl.RelativeTimeFormat(document.documentElement.lang, { numeric: "always" });
  for (const x of document.querySelectorAll("[data-ago]")) {
    const minutes = Math.max(0, Math.round((Date.now() / 1000 - Number(x.dataset.ago)) / 60));
    x.textContent = "(" + (minutes < 1 ? words.now : minutes < 60 ? text.format(-minutes, "minute")
      : minutes < 2880 ? text.format(-Math.round(minutes / 60), "hour") : text.format(-Math.round(minutes / 1440), "day")) + ")";
  }
}
ages();
setInterval(ages, 30000);

// Pregunta a la app, no a Proxmox, si hay algo nuevo que enseñar y qué está leyendo.
// La página de máquinas se recarga cuando cambia algo, salvo que se esté usando un formulario.
const place = document.querySelector("[data-phase]");
let last = null, timer, reads = document.querySelector("[data-reads]");
function look(wait) {
  clearTimeout(timer);
  timer = setTimeout(async () => {
    let next = 5000;
    try {
      const r = await fetch("/estado");
      if (r.status === 401) return location.assign("/entrar");
      const { v, phase } = await r.json(), now = JSON.stringify(v);
      if (place) {
        if (place.textContent !== phase) place.textContent = phase;
        place.previousElementSibling.hidden = Boolean(phase);
      }
      if (reads && !sending) working(reads, Boolean(phase));
      if (phase || sending) next = 700;
      const busy = document.querySelector("details[open], tr.more:not([hidden]), :checked[form]") || document.activeElement?.matches("input,select");
      if (location.pathname === "/" && last !== null && now !== last && !busy && !sending) return location.replace("/");
      if (last === null || !busy) last = now;
    } catch { /* sin conexión: se vuelve a intentar */ }
    look(next);
  }, wait);
}
if (place) look(place.textContent ? 300 : 5000);

// Copiar órdenes. El portapapeles moderno solo funciona con HTTPS, así que hay un segundo camino.
for (const button of document.querySelectorAll("button[data-copy]")) {
  button.addEventListener("click", async () => {
    const area = document.getElementById(button.dataset.copy);
    let done = false;
    try { await navigator.clipboard.writeText(area.value); done = true; } catch {
      area.focus(); area.select(); done = document.execCommand("copy");
    }
    button.textContent = done ? words.copied : words.byHand;
    setTimeout(() => { button.textContent = words.copy; }, 2500);
  });
}

// Abre y cierra la fila de detalle que hay debajo de cada fila de una tabla.
document.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-more]");
  if (!button) return;
  const row = document.getElementById(button.dataset.more);
  row.hidden = !row.hidden;
  button.setAttribute("aria-expanded", String(!row.hidden));
});

// Historial y auditoría: el filtro lo aplica el servidor a todo lo guardado, y aquí solo se cambia la tabla.
const search = document.getElementById("buscar");
if (search) {
  let wait, asked = 0;
  const load = async () => {
    const mine = ++asked, query = new URLSearchParams([...new FormData(search)].filter(([, v]) => v.trim()));
    const url = search.action + (query.size ? "?" + query : "");
    try {
      const r = await fetch(url);
      if (mine !== asked) return;
      if (!r.ok || r.redirected) return location.assign(url);
      const next = new DOMParser().parseFromString(await r.text(), "text/html");
      if (mine !== asked) return;
      const body = (doc) => [...doc.getElementById("resultados").parentElement.querySelectorAll("tbody, p")];
      const fresh = body(next);
      body(document).forEach((x) => x.remove());
      for (const x of fresh) (x.tagName === "P" ? document.getElementById("resultados").parentElement : document.getElementById("resultados")).append(x);
      for (const id of ["cuenta", "paginas"]) document.getElementById(id).replaceWith(next.getElementById(id));
      history.replaceState(null, "", url);
    } catch { location.assign(url); }
  };
  for (const field of search.elements) {
    if (field.matches("input:not([type=hidden]), select")) field.addEventListener("input", () => { clearTimeout(wait); wait = setTimeout(load, 250); });
  }
  search.addEventListener("submit", (event) => { event.preventDefault(); clearTimeout(wait); load(); });
}

// El botón dice cuántas copias marcadas borraría.
const surplus = document.querySelector("#sobran button");
function countMarked() {
  if (surplus) surplus.textContent = words.marked(document.querySelectorAll("input[form=sobran]:checked").length);
}
document.addEventListener("change", countMarked);
countMarked();

// Gráficos: al pasar por un día se lee su valor en la cabecera.
for (const chart of document.querySelectorAll(".chart")) {
  const tip = chart.querySelector("[data-tip]"), clear = () => { tip.textContent = tip.dataset.tip; };
  for (const day of chart.querySelectorAll("[data-value]")) {
    day.addEventListener("pointerenter", () => { tip.textContent = day.dataset.value; });
  }
  chart.querySelector("svg").addEventListener("pointerleave", clear);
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
    cell.className = [...head.classList].filter((c) => c === "opt" || c === "wide").join(" ");
    if (!head.dataset.f) return;
    const list = head.dataset.f === "list", field = document.createElement(list ? "select" : "input");
    field.setAttribute("aria-label", words.filterBy + head.textContent);
    if (list) {
      field.add(new Option(matchMedia("(max-width: 760px)").matches ? head.textContent : words.all, ""));
      for (const v of [...new Set(bodies.map((b) => value(b, i)))].filter(Boolean).sort()) field.add(new Option(v, v));
    } else field.placeholder = head.textContent;
    field.value = saved[head.textContent] ?? "";
    if (field.selectedIndex === -1) field.value = "";
    field.addEventListener("input", apply);
    cell.append(field);
    fields.push({ field, i, list, name: head.textContent });
  });
  const clear = document.createElement("button");
  clear.type = "button"; clear.className = "link"; clear.textContent = words.clear;
  clear.addEventListener("click", () => { fields.forEach((f) => { f.field.value = ""; }); apply(); });
  row.lastElementChild.append(clear);
  function apply() {
    const on = fields.filter((f) => f.field.value.trim());
    let shown = 0;
    for (const body of bodies) {
      const ok = on.every(({ field, i, list }) => list ? value(body, i) === field.value : plain(value(body, i)).includes(plain(field.value.trim())));
      body.hidden = !ok;
      // Nada que no se vea puede quedar marcado para borrar.
      if (!ok) for (const box of body.querySelectorAll(":checked[form]")) box.checked = false;
      shown += ok;
    }
    const count = document.querySelector("[data-shown]");
    if (count) { count.hidden = !on.length; count.textContent = words.shown(shown, bodies.length); }
    countMarked();
    clear.hidden = !on.length;
    try { sessionStorage.setItem(key, JSON.stringify(Object.fromEntries(on.map((f) => [f.name, f.field.value])))); } catch { /* da igual */ }
  }
  apply();
}

// Avisa si la hora de la app no es la de quien la usa: la revisión empezaría a otra hora de la que parece.
{
  const main = document.querySelector("main[data-zone]"), here = -new Date().getTimezoneOffset();
  if (main && here !== Number(main.dataset.offset) && ["/", "/ajustes"].includes(location.pathname)) {
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone, two = (n) => String(n).padStart(2, "0");
    const [h, m] = main.dataset.time.split(":").map(Number);
    const mine = (((h * 60 + m + here - Number(main.dataset.offset)) % 1440) + 1440) % 1440;
    const note = document.createElement("p");
    note.className = "notice warn";
    note.append(words.zones(main.dataset.zone, zone, main.dataset.time, `${two(Math.floor(mine / 60))}:${two(mine % 60)}`));
    const field = document.querySelector("input[name=timezone]");
    if (field) {
      const button = document.createElement("button");
      button.type = "button"; button.textContent = words.use + zone;
      button.addEventListener("click", () => { field.value = zone; field.form.requestSubmit(); });
      note.append(button);
    } else {
      const link = document.createElement("a");
      link.href = "/ajustes"; link.textContent = words.change;
      note.append(link);
    }
    main.prepend(note);
  }
}
