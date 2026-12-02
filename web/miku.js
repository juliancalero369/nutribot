"use strict";
// Chat de Miku en el navegador. Todo el texto se inserta con textContent (nunca como HTML).

const $ = (id) => document.getElementById(id);

function crear(etiqueta, clase, texto) {
  const el = document.createElement(etiqueta);
  if (clase) el.className = clase;
  if (texto !== undefined) el.textContent = texto;
  return el;
}

async function api(ruta, datos) {
  const opciones = datos === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(datos),
  };
  let respuesta;
  try {
    respuesta = await fetch(ruta, { credentials: "same-origin", ...opciones });
  } catch {
    return { estado: 0, datos: { error: "Sin conexión con el servidor de NutriBot." } };
  }
  let cuerpo = {};
  try { cuerpo = await respuesta.json(); } catch { /* respuesta vacía */ }
  return { estado: respuesta.status, datos: cuerpo };
}

// -- vistas --------------------------------------------------------------------
function mostrarEntrar(error) {
  $("chat").hidden = true;
  $("acciones").hidden = true;
  $("entrar").hidden = false;
  $("error-entrar").textContent = error || "";
  $("clave").value = "";
  $("clave").focus();
}

function mostrarChat(saludo) {
  $("entrar").hidden = true;
  $("chat").hidden = false;
  $("acciones").hidden = false;
  $("descargar").hidden = true;
  $("mensajes").replaceChildren();
  burbuja("miku", saludo);
  $("texto").focus();
}

function burbuja(quien, texto, extra) {
  const el = crear("div", `burbuja ${quien}${extra ? " " + extra : ""}`, texto);
  $("mensajes").append(el);
  el.scrollIntoView({ block: "end", behavior: "smooth" });
  return el;
}

function tabla(columnas, filas) {
  const envoltura = crear("div", "tabla");
  const t = crear("table");
  const cabeza = crear("tr");
  for (const c of columnas) {
    const th = crear("th", c.clase || "", c.titulo);
    cabeza.append(th);
  }
  const thead = crear("thead");
  thead.append(cabeza);
  t.append(thead);
  const cuerpo = crear("tbody");
  for (const fila of filas) {
    const tr = crear("tr");
    for (const c of columnas) {
      const celda = crear("td", c.clase || "");
      const valor = c.valor(fila);
      if (valor instanceof Node) celda.append(valor); else celda.textContent = valor;
      tr.append(celda);
    }
    cuerpo.append(tr);
  }
  t.append(cuerpo);
  envoltura.append(t);
  return envoltura;
}

function lista(elementos, clase) {
  const ul = crear("ul", clase || "lista");
  for (const e of elementos) ul.append(crear("li", "", e));
  return ul;
}

function mostrarPlan(plan) {
  const caja = crear("section", "plan");
  caja.append(crear("h2", "", plan.ok ? "Plan alimentario de mínimo costo (1 día)" : "No se pudo generar el plan"));
  if (plan.perfil && plan.perfil.length) caja.append(lista(plan.perfil, "perfil"));
  if (!plan.ok) {
    caja.append(crear("p", "", plan.mensaje));
  } else {
    caja.append(tabla([
      { titulo: "Alimento", valor: (f) => f.alimento },
      { titulo: "Cantidad", clase: "num", valor: (f) => f.cantidad },
      { titulo: "Costo", clase: "num", valor: (f) => f.costo },
      { titulo: "Grupo", clase: "col-grupo", valor: (f) => f.grupo },
    ], plan.alimentos));
    const total = crear("p", "total", `Costo diario total: ${plan.costo_total}`);
    total.append(crear("small", "", plan.costo_detalle));
    caja.append(total);
    if (plan.chequeos) {
      caja.append(crear("h3", "", "Nutrientes y salvaguardas"));
      caja.append(tabla([
        { titulo: "Criterio", valor: (c) => c.criterio },
        { titulo: "Valor", clase: "num", valor: (c) => c.valor },
        { titulo: "Límite", valor: (c) => c.limite },
        { titulo: "", valor: (c) => crear("span", c.cumple ? "cumple" : "no-cumple", c.cumple ? "✓ OK" : "✗ No cumple") },
      ], plan.chequeos));
    }
    if (plan.notas && plan.notas.length) caja.append(lista(plan.notas));
    if (plan.reglas && plan.reglas.length) {
      const detalle = crear("details");
      detalle.append(crear("summary", "", "Reglas aplicadas"), lista(plan.reglas));
      caja.append(detalle);
    }
    $("descargar").hidden = false;
  }
  if (plan.avisos && plan.avisos.length) {
    const avisos = crear("div", "avisos");
    avisos.append(lista(plan.avisos));
    caja.append(avisos);
  }
  $("mensajes").append(caja);
  caja.scrollIntoView({ block: "start", behavior: "smooth" });
}

// -- acciones --------------------------------------------------------------------
async function enviar(evento) {
  evento.preventDefault();
  const texto = $("texto").value.trim();
  if (!texto) return;
  $("texto").value = "";
  ajustarAltura();
  burbuja("usuario", texto);
  const espera = burbuja("miku", "NutriBot está pensando…", "pensando");
  $("enviar").disabled = true;
  const { estado, datos } = await api("api/mensaje", { texto });
  espera.remove();
  $("enviar").disabled = false;
  if (estado === 401) { mostrarEntrar(datos.error); return; }
  if (estado !== 200) { burbuja("miku", datos.error || `Error ${estado}`, "problema"); return; }
  if (datos.plan) mostrarPlan(datos.plan);
  burbuja("miku", datos.respuesta, datos.ok ? "" : "problema");
  $("texto").focus();
}

async function entrar(evento) {
  evento.preventDefault();
  const boton = evento.submitter;
  if (boton) boton.disabled = true;
  const { estado, datos } = await api("api/entrar", { clave: $("clave").value });
  if (boton) boton.disabled = false;
  if (estado === 200) mostrarChat(datos.saludo); else mostrarEntrar(datos.error || `Error ${estado}`);
}

async function reiniciar() {
  if (!confirm("¿Empezar una conversación nueva? Se borrará la actual.")) return;
  const { estado, datos } = await api("api/reiniciar", {});
  if (estado === 200) mostrarChat(datos.saludo); else if (estado === 401) mostrarEntrar(datos.error);
}

async function salir() {
  await api("api/salir", {});
  mostrarEntrar("");
}

function ajustarAltura() {
  const t = $("texto");
  t.style.height = "auto";
  t.style.height = Math.min(t.scrollHeight, 160) + "px";
}

document.addEventListener("DOMContentLoaded", async () => {
  $("form-entrar").addEventListener("submit", entrar);
  $("form-mensaje").addEventListener("submit", enviar);
  $("reiniciar").addEventListener("click", reiniciar);
  $("salir").addEventListener("click", salir);
  $("texto").addEventListener("input", ajustarAltura);
  $("texto").addEventListener("keydown", (e) => {   // Enter envía; Shift+Enter hace salto de línea
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      $("form-mensaje").requestSubmit();
    }
  });
  const { datos } = await api("api/estado");
  if (datos.autenticado) mostrarChat(datos.saludo); else mostrarEntrar("");
});
