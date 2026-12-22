// Capturas de una ejecución EN VIVO, de punta a punta, con el mismo trace_id en cada paso:
//   1. la consulta en curso (línea de tiempo de agentes trabajando, trace_id ya visible);
//   2. la respuesta terminada;
//   3. el run en la API (GET /api/v1/runs/{run_id}), con su campo trace_id;
//   4. esa traza abierta en Phoenix.
//
//   npm run screenshots:vivo
//
// OJO: a diferencia de `npm run screenshots`, este script CREA un run real (LLMs reales, cuesta unos
// centavos de dólar). Usa una pregunta de normativa: no tiene pausa HITL, así la traza queda en un
// solo tramo. Necesita el stack corriendo (docker compose). Guarda en ../screenshots/vivo/.
import { mkdir } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const BASE = (process.env.BASE_URL ?? "http://localhost:8080").replace(/\/$/, "");
const PHOENIX = (process.env.PHOENIX_URL ?? "http://localhost:6006").replace(/\/$/, "");
const PREGUNTA = process.env.PREGUNTA ?? "¿Qué plazo de mantenimiento de oferta fija el Decreto 1030/2016?";
const SALIDA = resolve(dirname(fileURLToPath(import.meta.url)), "../../screenshots/vivo");
const VIEWPORT = { width: 1600, height: 1090 };
const TRACE_ID = /^[0-9a-f]{32}$/;

async function guardar(page, nombre, fullPage = false) {
  await page.evaluate(() => document.fonts.ready);
  const archivo = resolve(SALIDA, `${nombre}.png`);
  await page.screenshot({ path: archivo, fullPage });
  console.log(`  ✓ ${archivo}`);
}

await mkdir(SALIDA, { recursive: true });
const navegador = await chromium.launch();
try {
  const contexto = await navegador.newContext({ viewport: VIEWPORT, deviceScaleFactor: 2, colorScheme: "light", locale: "es-AR" });
  await contexto.addInitScript(() => localStorage.removeItem("tema"));
  const page = await contexto.newPage();

  let runId = process.env.RUN_ID;
  if (runId) {
    // RUN_ID=<id>: se engancha a un run ya encolado (p. ej. uno que quedó PENDING porque el worker
    // estaba apagado) en lugar de crear otro y pagarlo dos veces.
    const run = await (await fetch(`${BASE}/api/v1/runs/${runId}`)).json();
    await page.goto(`${BASE}/#/t/${run.thread_id}`, { waitUntil: "load" });
    console.log(`Esperando a que el worker tome el run ${runId}…`);
  } else {
    // La respuesta del POST trae el run_id: se escucha antes de enviar.
    const creado = page.waitForResponse((r) => r.request().method() === "POST" && /\/runs$/.test(new URL(r.url()).pathname));
    await page.goto(`${BASE}/#/nueva`, { waitUntil: "load" });
    await page.getByRole("textbox", { name: "Pregunta" }).fill(PREGUNTA);
    await page.getByRole("button", { name: "Enviar" }).click();
    ({ run_id: runId } = await (await creado).json());
    console.log(`Run creado: ${runId}`);
  }

  // 1. En curso: el trace_id aparece en el pie apenas arranca la ejecución. Se esperan unos
  //    segundos para que la línea de tiempo muestre agentes trabajando, y se verifica que el run
  //    siga en curso (sin el resultado de la validación todavía).
  const codigo = page.locator("article footer code");
  await codigo.waitFor({ timeout: 0 }); // sin límite: espera a que el worker tome el run
  const traceId = (await codigo.textContent())?.trim() ?? "";
  if (!TRACE_ID.test(traceId)) throw new Error(`trace_id inesperado: ${traceId}`);
  console.log(`trace_id: ${traceId}`);
  await page.waitForTimeout(6000);
  const terminado = page.getByText(/Validada por reglas y juez|Validación con observaciones/);
  if (await terminado.count()) console.warn("  ! El run terminó antes de la primera captura: no muestra la ejecución en curso.");
  await guardar(page, "1-en-curso");

  // 2. Terminado.
  await terminado.or(page.getByRole("alert")).first().waitFor({ timeout: 5 * 60_000 });
  await page.waitForTimeout(1500);
  await page.locator("article footer code").last().scrollIntoViewIfNeeded();
  await guardar(page, "2-terminado");

  // 3. El mismo run en la API, con su trace_id. Se muestra la respuesta TAL CUAL la devuelve
  //    GET /api/v1/runs/{run_id}, formateada (Chrome la mostraría en una sola línea) y con la
  //    línea del trace_id resaltada.
  const ruta = `/api/v1/runs/${runId}`;
  const cuerpo = JSON.stringify(await (await fetch(`${BASE}${ruta}`)).json(), null, 2);
  const escapar = (t) => t.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const html = escapar(cuerpo).replace(/^(\s*"trace_id": .*)$/m, "<mark>$1</mark>");
  await page.setContent(
    `<body style="margin:0;font:14px/1.5 Consolas,monospace;background:#fff;color:#16212b">
       <div style="padding:12px 20px;background:#16212b;color:#fff">GET ${escapar(BASE + ruta)}  →  200 OK</div>
       <pre style="margin:0;padding:16px 20px;white-space:pre-wrap">${html}</pre></body>`,
  );
  await guardar(page, "3-api-run", true); // página completa: el trace_id va al final del JSON

  // 4. La traza en Phoenix (la ruta de redirección de Phoenix lleva a la traza por su ID).
  await page.goto(`${PHOENIX}/redirects/traces/${traceId}`, { waitUntil: "load" });
  await page.getByText("run.execute").first().waitFor({ timeout: 60_000 });
  await page.waitForTimeout(2500);
  await guardar(page, "4-phoenix-traza");

  console.log(`\nrun_id ${runId} · trace_id ${traceId}`);
} finally {
  await navegador.close();
}
