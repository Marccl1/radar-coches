"""Cálculo de reventa: venta prevista, compra máxima, margen neto y rotación observada."""
import json
import re
import unicodedata
from datetime import date, timedelta

IVA = 0.21
DIAS_ROTACION = 30
MIN_LECTURAS = 14      # días de lecturas antes de fiarse de la rotación medida
MIN_RETIRADOS = 10


def calcular(a, cfg):
    """Añade a["reventa"] con los números del coche, o None si no hay precio de mercado en España.

    Profesional (REBU): el IVA va dentro del margen -> neto = (venta - coste) / 1,21 - gastos.
    Particular: paga ITP al comprar              -> neto = venta - coste - ITP - gastos.
    """
    a["reventa"] = None
    if a["pais"] == "ES":
        refs = [r for r in (a["esperado"], a["mediana_portal"]) if r]
        extra = 0
    else:
        refs = [a["esperado_es"]] if a["esperado_es"] else []
        extra = a["importacion"]["total"] - a["precio"] if a["importacion"] else 0
    if not refs:
        return None
    mercado = sum(refs) / len(refs)
    venta = mercado * cfg["factor_venta"]
    gastos, beneficio = cfg["gastos"], cfg["beneficio_minimo"]
    if cfg["regimen"] == "profesional":
        compra_max = venta - extra - (1 + IVA) * (gastos + beneficio)
        neto = (venta - extra - a["precio"]) / (1 + IVA) - gastos
    else:
        compra_max = (venta - extra - gastos - beneficio) / (1 + cfg["itp"])
        neto = venta - extra - a["precio"] * (1 + cfg["itp"]) - gastos
    a["reventa"] = {"mercado": round(mercado), "venta": round(venta), "compra_max": round(compra_max),
                    "margen": round(neto), "negociar": a["precio"] > compra_max}
    return a["reventa"]


def interesa(a, cfg, holgura=0.0):
    r = a["reventa"]
    return bool(r) and a["precio"] <= min(cfg["inversion_max"],
                                          r["compra_max"] * (1 + cfg["negociacion"] + holgura))


def _plano(texto):
    t = unicodedata.normalize("NFD", re.sub(r"<[^>]+>", " ", texto or "").lower())
    return re.sub(r"\s+", " ", "".join(c for c in t if unicodedata.category(c) != "Mn"))


def palabra_excluida(texto, cfg):
    """Primera expresión prohibida que aparece en el anuncio, o None."""
    t = _plano(texto)
    for p in cfg.get("palabras_permitidas", []):  # «no siniestrado» no es un problema
        t = t.replace(_plano(p), " ")
    return next((p for p in cfg.get("palabras_excluidas", [])
                 if re.search(r"\b" + re.escape(_plano(p)), t)), None)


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
    """Añade los días previstos hasta venderlo y la ganancia por día en stock."""
    marca = marcas.get(a.get("objetivo"), {})
    medido = (medida.get(a.get("objetivo")) or {}).get("dias")
    dias = medido or marca.get("dias_venta") or cfg["dias_venta"]
    total = dias + (cfg["dias_importacion"] if a["pais"] != "ES" else 0)
    a["nota"] = marca.get("nota", "")
    a["reventa"].update(dias=total, dias_medidos=bool(medido), por_dia=round(a["reventa"]["margen"] / total, 1))
