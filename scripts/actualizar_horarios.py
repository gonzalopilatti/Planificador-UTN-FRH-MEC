# -*- coding: utf-8 -*-
"""
Horarios de la FRH -> publicar/horarios.json  (lo que la app lee sola al abrirse)

    python actualizar_horarios.py                        las seis carreras
    python actualizar_horarios.py --ciclo 2027           un ciclo puntual
    python actualizar_horarios.py --salida RUTA          escribe el JSON en otro lado
    python actualizar_horarios.py --datos                ademas reescribe carreras/*/comisiones.json,
                                                         que es lo que queda adentro de la app al compilar
    python actualizar_horarios.py --html pagina.html --ciclo 2027    sin internet, desde un archivo

Pensado para correr solo, una o mas veces por dia, en el servidor que publica la app.
No necesita nada fuera de Python: usa esta carpeta (carreras/<slug>/carrera.json dice como
reconocer cada carrera en la web) y deja un unico archivo.

Por que no lo hace el navegador: horarios.frh.utn.edu.ar es otro origen, no habilita CORS,
y el servidor oficial ademas prohibe por CSP pedir datos afuera. La pagina pesa 6 a 9 MB
y el JSON unas 40 veces menos.

Si la pagina viene rota, a medias o con otro formato, NO escribe nada y sale con error:
la app sigue con el ultimo archivo bueno. Es preferible un horario de ayer a uno vacio.
"""
import argparse, json, os, re, sys, unicodedata, urllib.request
from datetime import date, datetime, timezone
from html import unescape
from pathlib import Path

AQUI = Path(__file__).parent
CARRERAS = AQUI / "carreras"
SALIDA = AQUI.parent / "publicar" / "horarios.json"
URL = "https://horarios.frh.utn.edu.ar/horarios.php"
# Las basicas se dictan en comisiones propias del Departamento, que sirven a todas las
# carreras: hay que levantarlas aparte o el primer nivel queda sin horarios.
BASICAS = {"analisis matematico i", "fisica i", "quimica general",
           "algebra y geometria analitica"}
DIAS = {"lunes": 1, "martes": 2, "miercoles": 3, "jueves": 4, "viernes": 5, "sabado": 6}
ROLES = ("titular", "adjunto", "asociado", "jtp")
# Si una carrera pierde mas de la mitad de sus comisiones de una corrida a la siguiente,
# lo mas probable es que la web este a medio cargar y no que se hayan dado de baja.
CAIDA_SOSPECHOSA = 0.5
MES_CAMBIO_DE_CICLO = 12


class HorariosError(Exception):
    """La web no devolvio algo en lo que se pueda confiar."""


def norm(s):
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"\s+", " ", s).strip().lower()
    return re.sub(r"\s*\(int\.?\)\s*", "", s)


def nombre_carrera(s):
    """La web publicaba «Mecánica» y paso a publicar «Ingeniería Mecánica»: comparando el
    texto exacto se perdian todas las carreras. Se compara sin el prefijo."""
    return re.sub(r"^ingenieria\s+(en\s+)?", "", norm(s))


def hhmm_a_min(h):
    m = re.match(r"(\d{1,2}):(\d{2})", (h or "").strip())
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def texto(v):
    return re.sub(r"\s+", " ", str(v or "")).strip()


# ---------------------------------------------------------------- descarga
def descargar(ciclo=None):
    url = f"{URL}?ciclo={ciclo}" if ciclo else URL
    with urllib.request.urlopen(url, timeout=90) as r:
        return r.read().decode("utf-8")


def ciclos_publicados(html):
    return sorted({int(a) for a in re.findall(r"horarios\.php\?ciclo=(\d{4})", html)})


def ciclo_por_defecto(publicados, hoy=None):
    """El ciclo del año en curso; desde diciembre, con la cursada terminada, el siguiente
    si ya esta publicado. Asi un borrador subido en octubre no le pisa a nadie la grilla
    del cuatrimestre que esta cursando."""
    hoy = hoy or date.today()
    tope = hoy.year + (1 if hoy.month >= MES_CAMBIO_DE_CICLO else 0)
    posibles = [c for c in publicados if c <= tope]
    if not posibles:
        raise HorariosError(f"la web no ofrece ningun ciclo hasta {tope} (publica: {publicados})")
    return max(posibles)


# ---------------------------------------------------------------- lectura de la pagina
def leer_bloques(html):
    """Una fila por materia, curso y dia, de TODAS las carreras."""
    bloques, ilegibles = [], 0
    for tag in re.findall(r'<div class="materia-bloque[^"]*"[^>]*>', html):
        def attr(nombre):
            m = re.search(nombre + r'="(.*?)"', tag, re.S)
            return unescape(m.group(1)) if m else ""
        try:
            c = json.loads(attr("data-comision").replace("\xa0", " "))
        except json.JSONDecodeError:
            ilegibles += 1
            continue
        # «Plantel» trae a todos; las claves sueltas guardan uno solo por rol.
        plantel = [(p.get("rol"), p.get("nombre")) for p in c.get("Plantel") or []] \
            or [(k, c.get(k)) for k in ("Titular", "Adjunto", "Asociado", "Jtp")]
        docentes = [texto(n) for rol in ROLES for r, n in plantel
                    if norm(r or "") == rol and texto(n)]
        bloques.append({
            "carrera": nombre_carrera(attr("data-carrera-nombre")),
            "anio": texto(c.get("Año académico")),
            "curso": texto(c.get("Curso")),
            "plan": texto(c.get("Plan")),
            "materia": texto(c.get("Nombre Materia")),
            "dictado": texto(c.get("Tipo Dictado")),          # A / 1 / 2
            "dia": DIAS.get(norm(c.get("Día") or c.get("Dia") or "")),
            "inicio": hhmm_a_min(c.get("H. Comienzo")),
            "fin": hhmm_a_min(c.get("H. Fin")),
            "aula": texto(c.get("Aula")),
            "modalidad": attr("data-modalidad") or "presencial",
            "nivel": texto(c.get("Año/Nivel")),
            "docentes": list(dict.fromkeys(docentes)),
        })
    if not bloques:
        raise HorariosError("la pagina no trae ningun bloque de materia: cambio el formato")
    if ilegibles > len(bloques) * 0.05:
        raise HorariosError(f"{ilegibles} bloques ilegibles: cambio el formato")
    return bloques


# ---------------------------------------------------------------- seleccion por carrera
def elegir_por_plan(bloques, cfg):
    """Nos quedamos con el plan vigente; las materias que SOLO existen como plan viejo
    (clase compartida durante la transicion) se incluyen marcadas. Entre esas se prefieren
    los cursos sin -R: uno -R entra solo si no hay otra fuente."""
    actual, viejos = cfg["planActual"], set(cfg["planesViejos"])
    nuevas = {norm(b["materia"]) for b in bloques if b["plan"] == actual}
    cubiertas = nuevas | {norm(b["materia"]) for b in bloques
                          if b["plan"] in viejos and not b["curso"].endswith("-R")}
    sel = []
    for b in bloques:
        if b["plan"] == actual:
            sel.append({**b, "compartida": False})
        elif b["plan"] in viejos and norm(b["materia"]) not in nuevas:
            if not b["curso"].endswith("-R") or norm(b["materia"]) not in cubiertas:
                sel.append({**b, "compartida": True})
    return sel


def agrupar(sel):
    """Junta los dias de cada (curso, materia) en una comision."""
    grupos = {}
    for b in sel:
        g = grupos.setdefault((b["curso"], norm(b["materia"])), {
            "curso": b["curso"], "materia": b["materia"], "plan": b["plan"],
            "dictado": b["dictado"], "compartida": b["compartida"],
            "modalidad": b["modalidad"], "docentes": [],
            # el nivel que declara la propia web: sirve para contrastar el catalogo
            # contra la realidad de lo que se dicta (ver extraer_correlativas.py)
            "nivel": b["nivel"], "bloques": []})
        g["docentes"] += [d for d in b["docentes"] if d not in g["docentes"]]
        if b["dia"] and b["inicio"] is not None and b["fin"] is not None:
            bl = {"dia": b["dia"], "inicio": b["inicio"], "fin": b["fin"], "aula": b["aula"]}
            if bl not in g["bloques"]:
                g["bloques"].append(bl)
    for g in grupos.values():
        g["bloques"].sort(key=lambda x: (x["dia"], x["inicio"]))
    return sorted(grupos.values(), key=lambda g: (g["materia"], g["curso"]))


def comisiones_de(bloques, cfg):
    objetivo, re_ingles = nombre_carrera(cfg["carrera"]), re.compile(cfg["regexIngles"])
    propios = [b for b in bloques
               if b["carrera"] == objetivo or re_ingles.match(b["curso"])
               or (norm(b["materia"]) in BASICAS and re.match(r"^[A-Z]{1,2}(-R)?$", b["curso"]))]
    return agrupar(elegir_por_plan(propios, cfg))


# ---------------------------------------------------------------- control y escritura
def controlar(nuevo, anterior, forzar):
    """Aborta antes de escribir si el resultado no es creible."""
    for slug, coms in nuevo["carreras"].items():
        if not coms:
            raise HorariosError(f"{slug}: cero comisiones")
        if forzar or not anterior or anterior.get("ciclo") != nuevo["ciclo"]:
            continue
        antes = len(anterior.get("carreras", {}).get(slug, []))
        if len(coms) < antes * CAIDA_SOSPECHOSA:
            raise HorariosError(f"{slug}: paso de {antes} a {len(coms)} comisiones. "
                                "Si es correcto, correlo de nuevo con --forzar")


def sin_catalogo(slug, coms):
    """Materias publicadas que la app no reconoce y por lo tanto no muestra: suele ser un
    nombre mal tipeado en la web, y se resuelve con un «alias» en catalogo.json."""
    def clave(s):
        return re.sub(r"\s*\((elec|elect|electiva)\.?\)\s*", "", norm(s))
    cat = leer_json(CARRERAS / slug / "catalogo.json") or {"materias": []}
    conocidas = {clave(n) for m in cat["materias"] for n in [m["nombre"], *(m.get("alias") or [])]}
    return sorted({f"{c['materia']} ({c['curso']}, plan {c['plan']})" for c in coms
                   if clave(c["materia"]) not in conocidas})


def leer_json(ruta):
    try:
        return json.loads(Path(ruta).read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None


def escribir(ruta, contenido):
    """Escribe aparte y reemplaza de un saque: nadie llega a leer un archivo a medias."""
    ruta = Path(ruta)
    tmp = ruta.with_name(ruta.name + ".tmp")
    tmp.write_text(contenido, encoding="utf-8")
    os.replace(tmp, ruta)


def main():
    ap = argparse.ArgumentParser(description="Actualiza los horarios desde la web de la FRH.")
    ap.add_argument("--ciclo", type=int)
    ap.add_argument("--salida", type=Path, default=SALIDA)
    ap.add_argument("--html", type=Path, help="leer la pagina de un archivo (necesita --ciclo)")
    ap.add_argument("--datos", action="store_true", help="reescribir carreras/*/comisiones.json")
    ap.add_argument("--forzar", action="store_true", help="aceptar una caida grande de comisiones")
    op = ap.parse_args()
    if op.html and not op.ciclo:
        ap.error("--html necesita --ciclo")

    if op.html:
        ciclo, html = op.ciclo, op.html.read_text(encoding="utf-8")
    else:
        publicados = ciclos_publicados(descargar())
        ciclo = op.ciclo or ciclo_por_defecto(publicados)
        # pedir un ciclo que no existe devuelve otro, sin avisar
        if ciclo not in publicados:
            raise HorariosError(f"la web no publica el ciclo {ciclo} (publica: {publicados})")
        html = descargar(ciclo)

    bloques = leer_bloques(html)
    ajenos = {b["anio"] for b in bloques if b["anio"]} - {str(ciclo)}
    if ajenos:
        raise HorariosError(f"pedi el ciclo {ciclo} y vino {sorted(ajenos)}")

    slugs = sorted(p.parent.name for p in CARRERAS.glob("*/carrera.json"))
    configs = {s: leer_json(CARRERAS / s / "carrera.json")["horarios"] for s in slugs}
    nuevo = {"version": 1, "ciclo": ciclo,
             "actualizado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "fuente": URL, "carreras": {s: comisiones_de(bloques, c) for s, c in configs.items()}}
    controlar(nuevo, leer_json(op.salida), op.forzar)

    escribir(op.salida, json.dumps(nuevo, ensure_ascii=False, separators=(",", ":")))
    print(f"OK: ciclo {ciclo} -> {op.salida}  ({Path(op.salida).stat().st_size // 1024} KB)")
    for slug, coms in nuevo["carreras"].items():
        print(f"      {slug:14s} {len(coms):3d} comisiones, "
              f"{len({norm(c['materia']) for c in coms}):3d} materias")
        for m in sin_catalogo(slug, coms):
            print(f"        ojo: no esta en el catalogo y la app no la muestra: {m}")
        if op.datos:
            escribir(CARRERAS / slug / "comisiones.json",
                     json.dumps({"fuente": URL, "ciclo": ciclo, "actualizado": nuevo["actualizado"],
                                 "comisiones": coms},
                                ensure_ascii=False, indent=1))


if __name__ == "__main__":
    # una consola sin tildes no puede hacer fallar una corrida que ya escribio bien
    sys.stdout.reconfigure(errors="replace")
    try:
        main()
    except (HorariosError, OSError) as e:
        sys.exit(f"ERROR, no se escribio nada: {e}")
