// Capturas de la interfaz con Playwright, en 1600x1090 (el tamaño del diseño) y en los dos temas.
//
//   npm run screenshots                     # contra http://localhost:8080 (docker compose)
//   BASE_URL=http://localhost:5173 npm run screenshots
//
// Necesita el stack corriendo y, en la base, una conversación de cada tipo: elegibilidad
// terminada, aprobación pendiente, normativa y un run fallido. El script las busca en
// GET /api/v1/threads; si falta alguna, la saltea y lo avisa (no crea runs: cuestan dinero).
// Guarda en ../screenshots/frontend/<caso>-<tema>.png.
import { mkdir } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const BASE = (process.env.BASE_URL ?? "http://localhost:8080").replace(/\/$/, "");
const API = `${BASE}/api/v1`;
const SALIDA = resolve(dirname(fileURLToPath(import.meta.url)), "../../screenshots/frontend");
const VIEWPORT = { width: 1600, height: 1090 };

async function json(ruta) {
  const r = await fetch(`${API}${ruta}`);
  if (!r.ok) throw new Error(`${ruta}: HTTP ${r.status}`);
  return r.json();
}

/** Elige, para cada caso, la conversación más reciente que lo cumple. */
async function elegirCasos() {
  const { items: threads } = await json("/threads?limit=100");
  const casos = {};
  for (const t of threads) {
    const { items: runs } = await json(`/threads/${t.thread_id}/runs`);
    const ultimo = runs.sort((a, b) => a.created_at.localeCompare(b.created_at)).at(-1);
    if (!ultimo) continue;
    const elegibilidad = ultimo.result?.eligibility;
    if (!casos.elegibilidad && elegibilidad && ["DONE", "REJECTED"].includes(ultimo.status) && ultimo.as_of_date &&
        /\[pliego-[a-z0-9-]+ p\.\d+\]/.test(ultimo.final_answer ?? "")) {
      casos.elegibilidad = t.thread_id;
    } else if (!casos.aprobacion && ultimo.status === "AWAITING_APPROVAL" && ultimo.pending_action?.fase === "accion") {
      casos.aprobacion = t.thread_id;
    } else if (!casos.normativa && runs.length === 1 && ultimo.status === "DONE" && !elegibilidad && !ultimo.result?.out_of_scope &&
               t.licitacion_ids.length === 0 && /\[[a-z0-9-]+ p\.\d+\]/.test(ultimo.final_answer ?? "")) {
      casos.normativa = t.thread_id;
    } else if (!casos.fallido && ultimo.status === "FAILED") {
      casos.fallido = t.thread_id;
    }
  }
  return casos;
}

async function capturar(navegador, tema, nombre, hash, preparar) {
  const contexto = await navegador.newContext({ viewport: VIEWPORT, deviceScaleFactor: 2, colorScheme: tema === "oscuro" ? "dark" : "light", locale: "es-AR" });
  // El tema de la app sale de prefers-color-scheme si no hay uno guardado: se limpia por las dudas.
  await contexto.addInitScript(() => localStorage.removeItem("tema"));
  const page = await contexto.newPage();
  // No "networkidle": un run pausado deja abierto su stream SSE (heartbeats) y nunca llega.
  await page.goto(`${BASE}/${hash}`, { waitUntil: "load" });
  await page.locator("main h1").waitFor();
  await page.waitForLoadState("networkidle", { timeout: 4000 }).catch(() => undefined);
  await page.waitForTimeout(1200); // repetición de eventos SSE y fuentes
  if (preparar) await preparar(page);
  await page.evaluate(() => document.fonts.ready);
  const archivo = resolve(SALIDA, `${nombre}-${tema}.png`);
  await page.screenshot({ path: archivo });
  await contexto.close();
  console.log(`  ✓ ${archivo}`);
}

async function abrirCita(page) {
  // La cita del "No cumple" en la tabla si la hay; si no, cualquiera de la tabla o del texto.
  const noCumple = page.locator("table tr", { hasText: "No cumple" }).locator("button[aria-pressed]");
  const enTabla = page.locator("table button[aria-pressed]");
  const chip = (await noCumple.count())
    ? noCumple.first()
    : (await enTabla.count())
      ? enTabla.first()
      : page.locator("article button[aria-pressed]", { hasText: /p\.\d+$/ }).first();
  await chip.click();
  await page.locator("mark.resaltador, [aria-label='Visor de fuentes'] h3, [aria-label='Visor de fuentes'] p").first().waitFor();
  await page.waitForTimeout(600);
  await page.locator("mark.resaltador").first().scrollIntoViewIfNeeded().catch(() => undefined);
}

const casos = await elegirCasos();
console.log("Conversaciones elegidas:", casos);
await mkdir(SALIDA, { recursive: true });
const navegador = await chromium.launch();
try {
  for (const tema of ["claro", "oscuro"]) {
    console.log(`Tema ${tema}:`);
    await capturar(navegador, tema, "estado-vacio", "#/nueva");
    for (const [caso, preparar] of [
      ["elegibilidad", abrirCita],
      ["aprobacion", null],
      ["normativa", abrirCita],
      ["fallido", null],
    ]) {
      if (!casos[caso]) {
        console.log(`  - ${caso}: no hay una conversación así en la base (se saltea)`);
        continue;
      }
      await capturar(navegador, tema, caso, `#/t/${casos[caso]}`, preparar);
    }
  }
} finally {
  await navegador.close();
}
