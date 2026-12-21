// Ubica en la página el fragmento citado. El texto extraído del PDF trae saltos de línea, espacios
// dobles y guiones de corte ("implemen-\ntación"); la cita del finding viene limpia. Se comparan
// las dos versiones normalizadas y se traducen las posiciones al texto original.

export interface Rango {
  inicio: number;
  fin: number;
}

export interface Ubicacion {
  rangos: Rango[];
  exacta: boolean; // false = se marcó el párrafo más parecido
}

interface Normalizado {
  texto: string;
  origen: number[]; // origen[i] = posición en el texto original del carácter i normalizado
}

/** Minúsculas, sin acentos, sin guiones de corte y con todo el espacio colapsado a uno. */
export function normalizar(texto: string): Normalizado {
  let salida = "";
  const origen: number[] = [];
  let i = 0;
  while (i < texto.length) {
    const c = texto[i];
    // guión de corte de línea: "implemen-\n   tación" -> "implementación"
    if ((c === "-" || c === "\u00ad") && /^[ \t]*\r?\n[ \t]*/.test(texto.slice(i + 1))) {
      const salto = /^[ \t]*\r?\n[ \t]*/.exec(texto.slice(i + 1))!;
      i += 1 + salto[0].length;
      continue;
    }
    if (/\s/.test(c)) {
      if (salida && !salida.endsWith(" ")) {
        salida += " ";
        origen.push(i);
      }
      i += 1;
      continue;
    }
    for (const base of c.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase()) {
      salida += base;
      origen.push(i);
    }
    i += 1;
  }
  return { texto: salida.trimEnd(), origen };
}

function palabras(t: string): Set<string> {
  return new Set(t.split(/[^a-z0-9ñ]+/).filter((p) => p.length > 2));
}

/** Busca cada fragmento; si ninguno aparece, marca el párrafo con más palabras en común. */
export function ubicarCita(pagina: string, fragmentos: string[]): Ubicacion | null {
  const n = normalizar(pagina);
  const rangos: Rango[] = [];
  for (const f of fragmentos) {
    const aguja = normalizar(f).texto;
    if (aguja.length < 4) continue;
    let desde = n.texto.indexOf(aguja);
    while (desde !== -1) {
      const finNorm = desde + aguja.length - 1;
      rangos.push({ inicio: n.origen[desde], fin: n.origen[finNorm] + 1 });
      desde = n.texto.indexOf(aguja, desde + aguja.length);
    }
  }
  if (rangos.length) return { rangos: fusionar(rangos), exacta: true };

  const buscadas = new Set(fragmentos.flatMap((f) => [...palabras(normalizar(f).texto)]));
  if (!buscadas.size) return null;
  let mejor: { rango: Rango; puntaje: number } | null = null;
  for (const p of parrafos(pagina)) {
    const propias = palabras(normalizar(pagina.slice(p.inicio, p.fin)).texto);
    let comunes = 0;
    for (const w of buscadas) if (propias.has(w)) comunes += 1;
    const puntaje = comunes / buscadas.size;
    if (!mejor || puntaje > mejor.puntaje) mejor = { rango: p, puntaje };
  }
  // Menos de un tercio de las palabras en común: mejor no marcar nada que marcar cualquier cosa.
  return mejor && mejor.puntaje >= 0.34 ? { rangos: [mejor.rango], exacta: false } : null;
}

/** Párrafos de la página (bloques separados por línea en blanco, o por líneas si no hay). */
export function parrafos(texto: string): Rango[] {
  const separador = /\n\s*\n/.test(texto) ? /\n\s*\n/g : /\n/g;
  const salida: Rango[] = [];
  let inicio = 0;
  for (const m of texto.matchAll(separador)) {
    if (m.index! > inicio && texto.slice(inicio, m.index).trim()) salida.push({ inicio, fin: m.index! });
    inicio = m.index! + m[0].length;
  }
  if (texto.slice(inicio).trim()) salida.push({ inicio, fin: texto.length });
  return salida;
}

function fusionar(rangos: Rango[]): Rango[] {
  const orden = [...rangos].sort((a, b) => a.inicio - b.inicio);
  const salida: Rango[] = [];
  for (const r of orden) {
    const ultimo = salida.at(-1);
    if (ultimo && r.inicio <= ultimo.fin) ultimo.fin = Math.max(ultimo.fin, r.fin);
    else salida.push({ ...r });
  }
  return salida;
}
