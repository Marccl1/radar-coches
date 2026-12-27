"""Reglas del radar de reventa: precio de mercado por comparables, venta, costes, riesgos y aviso.

Los números están en config-reventa.toml ([reventa] e [importacion]).
"""
import json
import re
import unicodedata
from collections import defaultdict
from datetime import date, timedelta
from statistics import median

import analisis

DIAS_ROTACION = 30
MIN_LECTURAS = 14      # días de lecturas antes de fiarse de la rotación medida
MIN_RETIRADOS = 10


# ------------------------------------------------------------------ texto del anuncio
def plano(texto):
    t = unicodedata.normalize("NFD", re.sub(r"<[^>]+>", " ", texto or "").lower())
    return re.sub(r"\s+", " ", "".join(c for c in t if unicodedata.category(c) != "Mn"))


_ACCIDENTE = re.compile(r"\b(accidentad|siniestrad|siniestro|golpe fuerte|golpe reparad|chapa reparad|"
                        r"reparad\w* (?:de |tras |por )?(?:un )?(?:accidente|golpe|siniestro|chapa)|"
                        r"unfallfahrzeug|unfallschaden|nicht unfallfrei|reparierter unfall)")
_SIN_ACCIDENTE = re.compile(r"\b(?:no (?:ha sido |esta |es )?|sin |nunca |jamas |ni |libre de |0 |cero )"
                            r"(?:ningun |haber sido )?(?:accidentad\w*|siniestrad\w*|siniestros?|accidentes?)")
_MAS_IVA = re.compile(r"\+\s*(?:21\s*%\s*(?:de\s*)?)?i\.?v\.?a\b|\bmas (?:el )?(?:21\s*%\s*(?:de\s*)?)?iva\b|"
                      r"\biva (?:no incluido|aparte)\b|\bzzgl\.? (?:19\s*%\s*)?mwst|\+\s*(?:19\s*%\s*)?mwst")
_SIN_IVA_ORIGEN = re.compile(r"mwst\.? (?:ist )?ausweisbar|\bnetto(?:preis)?\b|vat deductible|iva deducible")
_DOS_PLAZAS = re.compile(r"\b(2|dos) plazas\b|\b(2|zwei)[ -]?sitzer\b")
_COMERCIAL = re.compile(r"\b(furgon\w*|van|societe|entreprise|comercial|lkw|kastenwagen|transporter)\b")


def _cerca(t, a, b, distancia=100):
    """¿Aparecen los dos términos a menos de `distancia` caracteres?"""
    return bool(re.search(rf"{a}.{{0,{distancia}}}{b}|{b}.{{0,{distancia}}}{a}", t))


def mas_iva(t):
    """¿El precio va sin IVA? Ignora «transferencia 250 € + IVA» y parecidos."""
    return any(not re.search(r"transferencia|gestion|gestoria|garantia|gastos|matricula|transporte",
                             t[max(0, m.start() - 45):m.start()]) for m in _MAS_IVA.finditer(t))


def motivo_descarte(a, texto, plazas, cfg):
    """Motivo para descartar el coche según su anuncio, o None."""
    cabecera, t = plano(f"{a['titulo']} {a['version']}"), plano(f"{a['titulo']} {a['version']} {texto}")
    if plazas == 2 or _DOS_PLAZAS.search(t) or _COMERCIAL.search(cabecera) \
            or _COMERCIAL.search(plano(a.get("carroceria"))):
        return "furgoneta o 2 plazas"
    limpio = _SIN_ACCIDENTE.sub(" ", t)
    if (m := _ACCIDENTE.search(limpio)) and not _cerca(limpio, m.group(1), r"factura|rechnung"):
        return "accidentado o reparado sin factura"
    return next((p for p in cfg.get("palabras_excluidas", [])
                 if re.search(r"\b" + re.escape(plano(p)), t)), None)


def es_puretech(a, texto=""):
    """1.2 PureTech: lo dice el anuncio, o es un 1.2 de gasolina de Citroën u Opel de esa época."""
    t = plano(f"{a['titulo']} {a['version']}")
    if re.search(r"pure ?tech", t + " " + plano(texto)):
        return not re.search(r"\b1[.,][06]\b", t)
    anio, kw = int(a["matriculacion"][:4]), a["kw"] or 0
    if a["marca"] == "Citroën":
        return bool(re.search(r"\b1[.,]2\b", t)) or kw in (60, 61, 81, 96)
    return a["marca"] == "Opel" and anio >= 2020 and kw in (55, 74, 96)


# ------------------------------------------------------------------ comparables
def cambio(a):
    c = plano(a.get("cambio"))
    if c.startswith(("auto", "semi", "halb")):
        return "A"
    return "M" if c.startswith(("man", "schalt")) else None


def combustible(a):
    c = plano(a.get("combustible"))
    if re.search(r"glp|lpg|autogas|licuado", c):
        return "glp"
    return "hibrido" if re.search(r"hibr|hybr|ele[ck]tr", c) else "gasolina"


def ficha(a):
    """Lo que hace falta guardar de un anuncio para usarlo otro día como comparable."""
    return [a["objetivo"], a["precio"], a["km"], a["matriculacion"], a["kw"], cambio(a), combustible(a),
            a["vendedor"], bool(a["particular"])]


class Comparables:
    """Anuncios de España, sin repetir coches, agrupados por modelo, combustible y cambio."""

    def __init__(self, anuncios, hist, desde):
        self.grupos = defaultdict(list)
        vistos = set()
        hoy = [(ficha(a), True) for a in anuncios if a["pais"] == "ES" and a.get("objetivo") and not a["financiado"]]
        ids = {a["id"] for a in anuncios}
        previos = [(v["c"], False) for k, v in hist.items() if v.get("c") and k not in ids and v["visto"] >= desde]
        for f, activo in hoy + previos:
            objetivo, precio, km, matric, kw, cam, comb, vendedor, particular = f
            coche = (objetivo, km, matric[:4], kw)  # el mismo coche en varias sedes, webs o días cuenta una vez
            if not kw or not cam or coche in vistos:
                continue
            vistos.add(coche)
            self.grupos[(objetivo, comb, cam)].append(
                {"precio": precio, "km": km, "anio": int(matric[:4]), "matriculacion": matric, "kw": kw,
                 "vendedor": plano(vendedor), "particular": particular, "activo": activo})

    def de(self, a, cfg):
        if not a["kw"] or not cambio(a):
            return []
        anio, vendedor = int(a["matriculacion"][:4]), plano(a["vendedor"])
        return [c for c in self.grupos[(a.get("objetivo"), combustible(a), cambio(a))]
                if abs(c["kw"] - a["kw"]) <= 2 and abs(c["anio"] - anio) <= cfg["comparables_anios"]
                and abs(c["km"] - a["km"]) <= cfg["comparables_km"]
                and not (c["km"] == a["km"] and c["anio"] == anio)            # el propio coche o un duplicado
                and not (vendedor and not a["particular"] and c["vendedor"] == vendedor)]


# ------------------------------------------------------------------ números
def calcular(a, comparables, cfg, imp, hoy, texto=None, sin_iva_origen=False):
    """Aplica las reglas y deja el resultado en a["reventa"].

    estado: oportunidad · negociar · no · insuficiente (menos de N comparables) · sin_co2 · iva_origen
    `texto` None = aún no se ha abierto la ficha: no se restan riesgos que la ficha pueda desmentir.
    """
    comps = comparables.de(a, cfg)
    r = a["reventa"] = {"estado": "insuficiente", "comparables": len(comps)}
    if len(comps) < cfg["comparables_minimo"]:
        return r
    precio, particular = a["precio"], a["particular"]
    mercado = median(c["precio"] for c in comps)
    venta, tope = mercado * cfg["factor_venta"], None
    rivales = [c["precio"] for c in comps if c["activo"] and not c["particular"] and c["km"] <= a["km"]]
    if rivales:
        tope = min(rivales) * cfg["tope_profesional"]
        venta = min(venta, tope)

    t = plano(texto)
    fijos = [["Transferencia, viaje, limpieza y seguro", cfg["gastos"]]]
    porcentajes = []  # se aplican sobre el precio de compra
    avisos = []
    if particular:
        porcentajes.append(["ITP", cfg["itp"]])
    elif mas_iva(t):
        porcentajes.append(["IVA no incluido en el precio", cfg["iva"]])
    if a["pais"] == "DE":
        fijos += [["Transporte desde Alemania", imp["transporte"]], ["Trámites de importación", imp["gestion_itv_placas"]]]
        if a["co2"] is None and not a["electrico"]:
            if texto is not None:
                r["estado"] = "sin_co2"
                return r
            tipo = 0.0
        else:
            tipo = analisis.tipo_iedmt(a["co2"], a["electrico"], 0)
        porcentajes.append([f"Impuesto de matriculación ({a['co2']} g/km)", tipo])
        if a["matriculacion"] < "2018-09-01":
            avisos.append("El CO2 de un coche de antes de septiembre de 2018 puede no ser WLTP: confirma el impuesto")
        if analisis.antiguedad(a, hoy) < 0.5 or a["km"] <= 6000:
            avisos.append("IVA español del 21 %")
            if texto is not None and not sin_iva_origen:
                r["estado"] = "iva_origen"
                return r
            porcentajes.append(["IVA español tras descontar el alemán", (1 + cfg["iva"]) / 1.19 - 1])
    riesgos = []
    if es_puretech(a, texto or "") and texto is not None and not _cerca(t, "correa|zahnriemen", "factura|rechnung"):
        riesgos.append(["1.2 PureTech sin factura de la correa", cfg["riesgo_puretech"]])

    pct = sum(p for _, p in porcentajes)
    fijo = sum(c for _, c in fijos) + sum(c for _, c in riesgos)
    beneficio = venta - precio * (1 + pct) - fijo
    compra_max = (venta - fijo - cfg["beneficio_minimo"]) / (1 + pct)
    estado = "no"
    if beneficio >= cfg["beneficio_minimo"] and (particular or precio <= mercado * (1 - cfg["descuento_profesional"])):
        estado = "oportunidad"
    elif particular and precio * (1 - cfg["negociacion"]) <= compra_max < precio:
        estado = "negociar"
    r.update(estado=estado, mercado=round(mercado), venta=round(venta), con_tope=tope is not None and venta == tope,
             costes=[[n, round(c)] for n, c in fijos] + [[f"{n} {100 * p:.4g} %".replace(".", ","), round(precio * p)]
                                                       for n, p in porcentajes],
             riesgos=riesgos, avisos=avisos, margen=round(beneficio), compra_max=round(compra_max))
    r["coste_total"] = sum(c for _, c in r["costes"])
    return r


def dias_hasta_venta(observados):
    """Días en los que se retira la mitad de los anuncios (Kaplan-Meier).

    `observados`: [(días a la venta, retirado)]. Así cuentan también los que siguen sin venderse;
    si aún no se ha retirado la mitad, días acumulados / retirados.
    """
    quedan = 1.0
    for d in sorted({d for d, fuera in observados if fuera}):
        en_venta = sum(x >= d for x, _ in observados)
        quedan *= 1 - sum(x == d and fuera for x, fuera in observados) / en_venta
        if quedan <= 0.5:
            return d
    return round(sum(d for d, _ in observados) / sum(fuera for _, fuera in observados))


def rotacion(anuncios, hoy, leidos, ruta):
    """Cuánto tarda en venderse cada coche, según cuándo se retiran sus anuncios de AutoScout24 España.

    Sigue coches, no anuncios: las cadenas publican el mismo coche desde varias sedes, así que
    se identifica por modelo, km, matriculación y potencia. Solo cuentan los que el radar vio
    aparecer. Uno se da por retirado si falta en las dos últimas lecturas. `leidos`: {objetivo:
    True si el listado se leyó entero}; si no cupo entero se miran solo los de los últimos
    14 días, que siguen en las primeras páginas.
    """
    guardado = json.loads(ruta.read_text(encoding="utf-8")) if ruta.exists() else {}
    dias, coches = guardado.get("lecturas", {}), guardado.get("coches", {})
    hoy_txt = hoy.isoformat()
    for a in anuncios:
        o = a.get("objetivo")
        if o in leidos and a["fuente"] == "AutoScout24" and a["pais"] == "ES" and a["km"] > 1000:
            c = coches.setdefault(o, {}).setdefault(f"{a['km']}|{a['matriculacion']}|{a['kw']}", [hoy_txt, hoy_txt])
            c[1] = hoy_txt
    filas = {}
    for objetivo, entero in leidos.items():
        lecturas = sorted(set(dias.get(objetivo, [])) | {hoy_txt})
        dias[objetivo] = lecturas[-60:]
        limite = (hoy - timedelta(days=DIAS_ROTACION if entero else 14)).isoformat()
        suyos = coches.get(objetivo, {}).values()
        nuevos = [(desde, visto) for desde, visto in suyos if desde > lecturas[0] and desde >= limite]
        corte = lecturas[-2] if len(lecturas) > 1 else lecturas[0]
        observados = [((date.fromisoformat(visto) - date.fromisoformat(desde)).days + 1, visto < corte)
                      for desde, visto in nuevos]
        fuera = [d for d, retirado in observados if retirado]
        fiable = (len(fuera) >= MIN_RETIRADOS and len(lecturas) >= MIN_LECTURAS
                  and (entero or len(nuevos) < 300))
        filas[objetivo] = {"objetivo": objetivo, "lecturas": len(lecturas),
                           "activos": sum(visto == hoy_txt for _, visto in suyos),
                           "nuevos": len(nuevos), "retirados": len(fuera),
                           "dias": min(180, max(5, dias_hasta_venta(observados))) if fiable else None}
    viejo = (hoy - timedelta(days=60)).isoformat()
    coches = {o: {k: c for k, c in v.items() if c[1] >= viejo} for o, v in coches.items()}
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(json.dumps({"lecturas": dias, "coches": coches}, separators=(",", ":")), encoding="utf-8")
    return filas


def ritmo(a, cfg, marcas, medida):
    """Añade los días previstos hasta venderlo y el beneficio por día en stock."""
    marca = marcas.get(a.get("objetivo"), {})
    medido = (medida.get(a.get("objetivo")) or {}).get("dias")
    total = (medido or marca.get("dias_venta") or cfg["dias_venta"]) + (cfg["dias_importacion"] if a["pais"] != "ES" else 0)
    a["reventa"].update(dias=total, dias_medidos=bool(medido), por_dia=round(a["reventa"]["margen"] / total, 1))
