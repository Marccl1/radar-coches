"""Rastreador diario de oportunidades de coches de segunda mano (España + Alemania).

Portales: AutoScout24 (ES, DE), coches.net (ES) y Autohero (ES, DE).

Uso:
    python rastreador.py            # rastreo completo
    python rastreador.py --rapido   # 1 página por búsqueda y pocas fichas (para probar)
    python rastreador.py --perfil reventa   # radar de reventa (config-reventa.toml)
"""
import argparse
import gzip
import json
import sys
import tomllib
from datetime import date, datetime, timedelta, timezone

import analisis
import informe
import reventa
from autohero import Autohero
from autoscout import AutoScout24
from cochesnet import CochesNet
from comun import Bloqueado
from contado import Contado
from perfil import rutas

DIAS_HISTORIAL = 45
DIAS_MERCADO = 30         # anuncios vistos en los últimos X días también cuentan para valorar el mercado
MAX_PAGINAS = 20          # AutoScout24 nunca enseña más: con 20 puede haber anuncios sin ver
MIN_MUESTRAS_IMPORT = 20  # anuncios comparables en España para fiarse del ahorro de importar


def cargar_historial(ruta):
    if ruta.exists():
        with gzip.open(ruta, "rt", encoding="utf-8") as f:
            return json.load(f)
    return {}


def rasgos_mercado(a):
    """Lo mínimo de un anuncio para reconstruirlo al valorar el mercado otro día."""
    return [a["pais"], a["marca"], a["modelo_norm"], int(a["electrico"]), a["precio"], a["km"],
            a["matriculacion"], a["kw"], a["grupo"]]


def mercado_historico(hist, hoy, ids_hoy):
    """Anuncios de días anteriores (no vistos hoy) con su último precio al contado conocido.

    Con solo los anuncios del día cada modelo tiene muy pocos ejemplos y muchos coches se
    quedan sin precio de mercado; con 30 días la muestra se multiplica.
    """
    limite = (hoy - timedelta(days=DIAS_MERCADO)).isoformat()
    previos = []
    for k, v in hist.items():
        m = v.get("m")
        if not m or k in ids_hoy or v["visto"] < limite:
            continue
        pais, marca, modelo_norm, electrico, precio, km, matric, kw, grupo = m
        previos.append({"pais": pais, "marca": marca, "modelo_norm": modelo_norm,
                        "electrico": bool(electrico), "precio": precio, "km": km,
                        "matriculacion": matric, "kw": kw, "grupo": grupo})
    return previos


def guardar_historial(ruta, hist, hoy):
    limite = (hoy - timedelta(days=DIAS_HISTORIAL)).isoformat()
    hist = {k: v for k, v in hist.items() if v["visto"] >= limite}
    ruta.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(ruta, "wt", encoding="utf-8") as f:
        json.dump(hist, f, separators=(",", ":"))
    return len(hist)


# ------------------------------------------------------------------ recogida
def busqueda_de(busq, marca):
    """La búsqueda general con lo que esa marca o modelo cambie (año, km, combustible...)."""
    propia = {k: marca[k] for k in ("anio_desde", "km_max", "precio_min", "precio_max", "paises") if k in marca}
    return {**busq, **propia, "extra": {**busq.get("extra", {}), **marca.get("extra", {})}}


def recoger(cfg, rapido, estado, leidos):
    """Lee los portales. En `leidos` deja, por objetivo, si su listado español se leyó entero."""
    busq, port = cfg["busqueda"], cfg["portales"]
    solo_hoy = busq["solo_publicados_hoy"]
    anuncios = []

    def portal(nombre, tarea):
        n0 = len(anuncios)
        try:
            tarea()
            estado[nombre] = f"OK · {len(anuncios) - n0} anuncios"
        except Bloqueado as e:
            portales.pop(nombre, None)  # ni fichas ni más peticiones a este portal hoy
            estado[nombre] = f"Bloqueado ({e}) · {len(anuncios) - n0} anuncios antes del bloqueo"
            print(f"  ! {nombre} rechaza las peticiones ({e}); se sigue con los demás portales.")
        except Exception as e:  # un portal que cambia su web no debe tumbar el resto
            estado[nombre] = f"Error ({type(e).__name__}) · {len(anuncios) - n0} anuncios antes del error"
            print(f"  ! {nombre} falló: {e!r}; se sigue con los demás portales.")

    def autoscout():
        as24 = portales["AutoScout24"] = AutoScout24()
        planes = [(False, 1 if rapido else port["paginas_mercado"])]  # muestra para valorar el mercado
        if solo_hoy:
            planes.append((True, 2 if rapido else port["paginas_nuevos"]))
        for pais in busq["paises"]:
            for marca in cfg["marcas"]:
                busq_m = busqueda_de(busq, marca)
                if pais not in busq_m["paises"]:
                    continue
                for hoy, paginas in planes:
                    if pais == "DE" and not hoy:
                        paginas = min(paginas, port.get("paginas_mercado_de", paginas))
                    for pagina in range(1, paginas + 1):
                        lista, n_pag = as24.buscar(pais, marca, busq_m, pagina, hoy)
                        for a in lista:
                            a["objetivo"] = marca.get("objetivo")
                            if a["objetivo"]:  # el combustible ya lo fija la búsqueda ("Elektro/Benzin" es híbrido)
                                a["electrico"] = "E" in busq_m["extra"].get("fuel", "")
                        anuncios.extend(lista)
                        if lista and not hoy and pais == "ES" and marca.get("objetivo") \
                                and pagina >= min(n_pag, MAX_PAGINAS):
                            leidos[marca["objetivo"]] = n_pag < MAX_PAGINAS
                        if not lista or pagina >= n_pag:
                            break
                print(f"  AutoScout24 {pais} {marca.get('objetivo') or marca['nombre']:<14} {len(anuncios):>5} acumulados", flush=True)

    def cochesnet():
        cn = portales["coches.net"] = CochesNet()
        for marca in cfg["marcas"]:
            for pagina in range(1, (1 if rapido else port["paginas_cochesnet"]) + 1):
                lista, n_pag = cn.buscar(marca, busq, pagina)
                anuncios.extend(lista)
                if not lista or pagina >= n_pag:
                    break
            print(f"  coches.net  ES {marca['nombre']:<14} {len(anuncios):>5} acumulados", flush=True)

    def autohero():
        ah = Autohero()
        for pais in busq["paises"]:
            for marca in cfg["marcas"]:
                busq_m = busqueda_de(busq, marca)
                if pais in busq_m["paises"]:
                    anuncios.extend(ah.buscar(pais, marca, busq_m))
            print(f"  Autohero    {pais} {'':<14} {len(anuncios):>5} acumulados", flush=True)

    portales = {}
    if port.get("autoscout24"):
        portal("AutoScout24", autoscout)
        vistos = {a.get("objetivo") for a in anuncios}
        vacios = [m["objetivo"] for m in cfg["marcas"] if m.get("objetivo") and m["objetivo"] not in vistos]
        if vacios:
            estado["AutoScout24"] += " · sin anuncios de: " + ", ".join(vacios)
    if port.get("cochesnet") and "ES" in busq["paises"]:
        portal("coches.net", cochesnet)
    if port.get("autohero"):
        portal("Autohero", autohero)
    return anuncios, portales


def deduplicar(anuncios):
    """Mismo id -> uno. Mismo coche (marca, modelo, precio, km exactos) en varios portales o
    sedes del mismo concesionario -> uno, con los demás enlaces."""
    por_id = {}
    for a in anuncios:
        previo = por_id.get(a["id"])
        if previo:
            previo["publicado_hoy"] = previo["publicado_hoy"] or a["publicado_hoy"]
        else:
            por_id[a["id"]] = a
    unicos, huellas = [], {}
    for a in por_id.values():
        huella = (a["marca"], a["modelo_norm"], a["precio"], a["km"])
        a["tambien_en"] = []
        otro = huellas.get(huella)
        if otro and a["km"] > 1000:  # con muy pocos km (km 0) hay coches idénticos de verdad
            otro["tambien_en"].append({"fuente": a["fuente"], "url": a["url"]})
            otro["publicado_hoy"] = otro["publicado_hoy"] or a["publicado_hoy"]
            continue
        huellas[huella] = a
        unicos.append(a)
    return unicos


# ------------------------------------------------------------------ análisis
def valorar(a, mercado, imp):
    esperado = mercado.esperado(a)
    a["esperado"] = round(esperado) if esperado else None
    a["desc_modelo"] = 1 - a["precio"] / esperado if esperado else None
    a["desc_portal"] = 1 - a["precio"] / a["mediana_portal"] if a["mediana_portal"] else None
    descuentos = [d for d in (a["desc_modelo"], a["desc_portal"]) if d is not None]
    a["descuento"] = sum(descuentos) / len(descuentos) if descuentos else None
    a["esperado_es"], a["ahorro_import"], a["importacion"] = None, None, None
    if a["pais"] == "DE" and mercado.muestras(a, "ES") >= MIN_MUESTRAS_IMPORT:
        esp_es = mercado.esperado(a, "ES")
        if esp_es:
            a["importacion"] = analisis.coste_importacion(a, a["co2"], imp)
            a["esperado_es"] = round(esp_es)
            a["ahorro_import"] = 1 - a["importacion"]["total"] / esp_es
    return max([x for x in (a["descuento"], a["ahorro_import"]) if x is not None], default=None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rapido", action="store_true")
    ap.add_argument("--perfil", help="reventa = radar de reventa; sin perfil, el radar de chollos")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    ruta_config, datos_dir, salida = rutas(args.perfil)
    cfg = tomllib.loads(ruta_config.read_text(encoding="utf-8"))
    rev = cfg.get("reventa")  # None = radar de chollos
    busq, op, imp = cfg["busqueda"], cfg["oportunidad"], cfg["importacion"]
    min_marca = {m["nombre"]: m.get("descuento_minimo", op["descuento_minimo"]) for m in cfg["marcas"]}
    ahora = datetime.now(timezone.utc)
    hoy = ahora.date()
    corte = ahora - timedelta(hours=busq["ventana_horas"])
    excluidos = [v.lower() for v in op.get("vendedores_excluidos", [])]

    def excluido(a):
        return any(v in (a["vendedor"] or "").lower() for v in excluidos)

    def iedmt_ok(a):
        """Alemania: solo coches con 0 % de impuesto de matriculación en España (CO2 ≤ 120 g/km o eléctrico)."""
        if a["pais"] != "DE" or not imp.get("solo_iedmt_cero"):
            return True
        return a["electrico"] or (a["co2"] is not None and analisis.tipo_iedmt(a["co2"], False, 1) == 0)

    print("1/4 Leyendo portales...", flush=True)
    estado, leidos = {}, {}
    anuncios, portales = recoger(cfg, args.rapido, estado, leidos)
    leidos_todos = anuncios
    anuncios = deduplicar(anuncios)
    print(f"  {len(leidos_todos) - len(anuncios)} repetidos de {len(leidos_todos)} "
          f"({len(leidos_todos) - len({a['id'] for a in leidos_todos})} el mismo anuncio; "
          f"el resto, el mismo coche en varias sedes o portales)", flush=True)
    provincias_fuera = set(busq.get("provincias_excluidas", []))
    n0 = len(anuncios)
    anuncios = [a for a in anuncios if not (a["pais"] == "ES" and a["provincia"] in provincias_fuera)]
    print(f"  {n0 - len(anuncios)} anuncios descartados por provincia (Canarias...)", flush=True)
    if not anuncios:
        print("No se ha leído ningún anuncio. Se aborta sin tocar el informe.")
        sys.exit(1)

    # Precio al contado en AutoScout24 España (ver contado.py)
    contado = Contado(datos_dir / "contado.json",
                      rutas()[1] / "contado.json" if args.perfil else None)
    as24 = portales.get("AutoScout24")
    as24_es = [a for a in anuncios if a["fuente"] == "AutoScout24" and a["pais"] == "ES"
               and not a["particular"]]  # un particular siempre anuncia el precio al contado
    if as24 and as24_es:
        muestra = contado.muestra(as24_es, 4 if args.rapido else op["muestra_contado"], hoy.isoformat())
        print(f"  Midiendo el precio al contado en {len(muestra)} fichas de AutoScout24 España...", flush=True)
        for a in muestra:
            try:
                d = as24.detalle(a)
            except Bloqueado:
                break
            if d:
                a["_ficha"] = d
                contado.aprender(a["vendedor"], d["precio_listado"], d["precio_contado"])
        for a in as24_es:
            contado.aplicar(a)
        print(f"  Contado/anunciado: {contado.factor():.3f} de media "
              f"({len(contado.vendedores)} concesionarios medidos)", flush=True)

    de = [a for a in anuncios if a["pais"] == "DE"]
    print(f"2/4 Valorando {len(anuncios)} anuncios (CO2 conocido en {sum(a['co2'] is not None for a in de)} "
          f"de {len(de)} alemanes)...", flush=True)
    # El mercado se calcula solo con precios al contado (conocidos o estimados):
    # los anuncios de hoy + los vistos en los últimos DIAS_MERCADO días.
    hist = cargar_historial(datos_dir / "historial.json.gz")
    hoy_mercado = [a for a in anuncios if not a["financiado"]]
    previos = mercado_historico(hist, hoy, {a["id"] for a in anuncios})
    mercado = analisis.Mercado(hoy_mercado + previos, hoy)
    print(f"  Mercado: {len(hoy_mercado)} anuncios de hoy + {len(previos)} de días anteriores "
          f"-> {len(mercado.modelos)} modelos con precio de referencia", flush=True)
    if rev:
        comparables = reventa.Comparables(anuncios, hist, (hoy - timedelta(days=DIAS_MERCADO)).isoformat())
        n_comp = sum(len(g) for g in comparables.grupos.values())
        print(f"  Comparables en España: {n_comp} coches distintos con potencia y cambio conocidos", flush=True)
    insuficientes, por_estado = [], {}
    autohero_conocido = any(k.startswith("ah:") for k in hist)
    candidatos = []
    for a in anuncios:
        h = hist.get(a["id"])
        anunciado = a["precio_anunciado"] or a["precio"]  # las bajadas se miden sobre el precio del anuncio
        a["nuevo"] = h is None
        a["primera_vez"] = h["desde"] if h else hoy.isoformat()
        a["precio_inicial"] = h["p0"] if h else anunciado + a["bajada_portal"]
        a["bajada"] = max(0, a["precio_inicial"] - anunciado)
        hist[a["id"]] = {"desde": a["primera_vez"], "p0": a["precio_inicial"], "visto": hoy.isoformat()}
        if not a["financiado"]:
            hist[a["id"]]["m"] = rasgos_mercado(a)
            if rev and a["pais"] == "ES" and a.get("objetivo"):
                hist[a["id"]]["c"] = reventa.ficha(a)

        # ¿publicado en la ventana de hoy?
        if a["publicado"]:
            a["publicado_hoy"] = datetime.fromisoformat(a["publicado"].replace("Z", "+00:00")) >= corte
        elif a["publicado_hoy"] is None:
            a["publicado_hoy"] = a["nuevo"] and (a["fuente"] != "Autohero" or autohero_conocido)

        mejor = valorar(a, mercado, imp)
        if busq["solo_publicados_hoy"] and not a["publicado_hoy"]:
            continue
        if a["garantia_meses"] is not None and a["garantia_meses"] < op["garantia_meses_minima"]:
            continue
        if excluido(a) or (a["co2"] is not None and not iedmt_ok(a)):  # el CO2 puede llegar con la ficha
            continue
        if rev:
            r = reventa.calcular(a, comparables, rev, imp, hoy)  # sin ficha: caso más favorable
            por_estado[r["estado"]] = por_estado.get(r["estado"], 0) + 1
            if a["precio"] > rev["inversion_max"]:
                continue
            if r["estado"] == "insuficiente":
                insuficientes.append(a)
            elif r["estado"] in ("oportunidad", "negociar"):
                a["_prefiltro"] = r["margen"]
                candidatos.append(a)
            continue
        umbral = min_marca.get(a["marca"], op["descuento_minimo"])
        if (mejor is not None and mejor >= umbral - 0.04) or a["etiqueta"] == "top-price":
            a["_prefiltro"] = mejor if mejor is not None else 0
            candidatos.append(a)

    if rev:
        medida = reventa.rotacion(leidos_todos, hoy, leidos, datos_dir / "rotacion.json")
        print("  Rotación (activos/nuevos/retirados/días): " + " · ".join(
            f"{f['objetivo']} {f['activos']}/{f['nuevos']}/{f['retirados']}/{f['dias'] or '-'}"
            for f in medida.values()), flush=True)
        por_objetivo = {m.get("objetivo"): m for m in cfg["marcas"]}

        print(f"  Publicados hoy, antes de abrir fichas: {por_estado}", flush=True)

    candidatos.sort(key=lambda a: -a["_prefiltro"])
    # Fichas a abrir por portal: (cliente, máximo al día)
    fichas = {"AutoScout24": [portales.get("AutoScout24"), 15 if args.rapido else op["max_fichas"]],
              "coches.net": [portales.get("coches.net"), 5 if args.rapido else op["max_fichas_cochesnet"]]}
    print(f"3/4 {len(candidatos)} candidatos; verificando fichas (garantía, vendedor, CO2)...", flush=True)
    oportunidades = []
    for a in candidatos:
        texto, extra = "", {}
        if a["fuente"] in fichas:
            d = a.pop("_ficha", None)
            if d is None:
                cliente, restantes = fichas[a["fuente"]]
                if not cliente or restantes <= 0:
                    continue
                fichas[a["fuente"]][1] -= 1
                try:
                    d = cliente.detalle(a)
                except Bloqueado:
                    print(f"  {a['fuente']} empezó a rechazar fichas; se sigue con lo verificado.")
                    fichas[a["fuente"]][0] = None
                    continue
            if not d or not d.pop("activo"):
                continue
            listado, al_contado = d.pop("precio_listado"), d.pop("precio_contado")
            texto, extra = d.pop("texto", ""), d.pop("extra", {})
            if rev and (motivo := reventa.motivo_descarte({**a, **d}, texto, extra.get("plazas"), rev)):
                print(f"  ✗ {a['titulo'][:38]:<38} {a['precio']:>7} €  descartado: «{motivo}»", flush=True)
                continue
            a.update(d)
            # Precio al contado exacto de la ficha
            if a["fuente"] == "AutoScout24" and a["pais"] == "ES" and not a["particular"]:
                contado.aprender(a["vendedor"], listado, al_contado)
                if a["mediana_portal"]:  # la mediana de AutoScout24 se calcula con precios anunciados
                    a["mediana_portal"] = round(a["mediana_portal"] * contado.factor())
            a["precio"] = al_contado
            a["precio_anunciado"] = listado if listado != al_contado else None
            a["contado_estimado"] = a["financiado"] = False
        if a["financiado"]:
            continue
        if excluido(a) or not iedmt_ok(a):
            continue
        if (a["garantia_meses"] or 0) < op["garantia_meses_minima"]:
            continue
        mejor = valorar(a, mercado, imp)
        if rev:
            sin_iva = extra.get("sin_iva_origen") or bool(reventa._SIN_IVA_ORIGEN.search(reventa.plano(texto)))
            r = reventa.calcular(a, comparables, rev, imp, hoy, texto, sin_iva)
            if r["estado"] not in ("oportunidad", "negociar"):
                print(f"  – {a['titulo'][:38]:<38} {a['precio']:>7} €  tras ver la ficha: {r['estado']}", flush=True)
                continue
            a["sospechoso"] = a["precio"] < 0.6 * r["mercado"]
            reventa.ritmo(a, rev, por_objetivo, medida)
            # Manda el beneficio por día en stock: margen y rotación a la vez. Los dudosos, al final.
            a["puntuacion"] = round(a["reventa"]["por_dia"] + (2 if a["bajada"] else 0)
                                    - (1000 if a["sospechoso"] else 0), 1)
            a.pop("_prefiltro", None)
            oportunidades.append(a)
            print(f"  ✓ {r['estado']:<11} {a['pais']} {a['titulo'][:38]:<38} {a['precio']:>7} €  "
                  f"mercado {r['mercado']} € ({r['comparables']})  venta {r['venta']} €  compra máx. {a['reventa']['compra_max']} €  margen {a['reventa']['margen']} €  "
                  f"{a['reventa']['dias']} días", flush=True)
            continue
        if mejor is None or mejor < min_marca.get(a["marca"], op["descuento_minimo"]):
            continue
        a["sospechoso"] = mejor > 0.35
        a["puntuacion"] = round(
            100 * mejor
            + min(4, (a["garantia_meses"] - 12) / 6)
            + (3 if a["bajada"] else 0)
            + (1 if len(a["tambien_en"]) else 0)
            - (15 if a["sospechoso"] else 0), 1)
        a.pop("_prefiltro", None)
        oportunidades.append(a)
        print(f"  ✓ {a['fuente']:<11} {a['pais']} {a['titulo'][:38]:<38} {a['precio']:>7} €  "
              f"-{100 * mejor:.0f}%  garantía {a['garantia_meses']}m", flush=True)

    oportunidades.sort(key=lambda a: -a["puntuacion"])
    oportunidades = oportunidades[:op["max_en_informe"]]

    print("4/4 Generando informe...", flush=True)
    n_hist = guardar_historial(datos_dir / "historial.json.gz", hist, hoy)
    contado.guardar()
    resumen = {
        "generado": ahora.isoformat(timespec="minutes"),
        "analizados": len(anuncios),
        "por_pais": {p: sum(a["pais"] == p for a in anuncios) for p in busq["paises"]},
        "publicados_hoy": sum(bool(a["publicado_hoy"]) for a in anuncios),
        "portales": estado,
        "modelos_valorados": len(mercado.modelos),
        "historial": n_hist,
        "config": {k: v for k, v in busq.items() if k != "extra"},
        "descuento_minimo": op["descuento_minimo"],
        "garantia_minima": op["garantia_meses_minima"],
        "importacion": imp,
    }
    salida.mkdir(parents=True, exist_ok=True)
    datos = {"resumen": resumen, "oportunidades": oportunidades,
             "comparativa": mercado.comparativa_paises()[:25]}
    if rev:
        resumen["reventa"] = {k: v for k, v in rev.items() if not k.startswith("palabras")}
        insuficientes.sort(key=lambda a: (-a["reventa"]["comparables"], a["precio"]))
        resumen["insuficientes"] = len(insuficientes)
        datos["insuficientes"] = [{k: a[k] for k in ("titulo", "version", "pais", "precio", "km", "matriculacion", "url")}
                                  | {"comparables": a["reventa"]["comparables"]} for a in insuficientes[:40]]
        datos["rotacion"] = sorted(medida.values(), key=lambda f: (f["dias"] is None, f["dias"] or 0))
    (salida / "oportunidades.json").write_text(
        json.dumps(datos, ensure_ascii=False, indent=1), encoding="utf-8")
    (salida / "index.html").write_text(informe.html(datos), encoding="utf-8")
    print(f"Listo: {len(oportunidades)} oportunidades -> {salida / 'index.html'}")
    for nombre, txt in estado.items():
        print(f"  {nombre}: {txt}")


if __name__ == "__main__":
    main()
