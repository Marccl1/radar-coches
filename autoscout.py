"""AutoScout24 (España y Alemania): listados y fichas de detalle.

Lee el JSON que la web incrusta en cada página (__NEXT_DATA__).
"""
import json
import re
import urllib.parse
from datetime import date

from comun import Cliente, anuncio, entero, precio_contado_en_texto

NOMBRE = "AutoScout24"
DOMINIOS = {"ES": "https://www.autoscout24.es", "DE": "https://www.autoscout24.de"}
CODIGO_PAIS = {"ES": "E", "DE": "D"}
_NEXT = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)


class AutoScout24:
    def __init__(self):
        self.cliente = Cliente(pausa=(1.5, 3.5))

    def _datos(self, url, pais):
        html = self.cliente.get(url, pais)
        m = _NEXT.search(html or "")
        return json.loads(m.group(1))["props"]["pageProps"] if m else None

    def buscar(self, pais, marca, busq, pagina, solo_hoy):
        params = {
            "atype": "C", "custtype": busq.get("vendedores", {}).get(pais, "D"), "cy": CODIGO_PAIS[pais],
            "offer": "U,J,D", "ustate": "N,U", "sort": "age", "desc": "1", "page": str(pagina),
            "fregfrom": str(busq["anio_desde"]), "kmto": str(busq["km_max"]),
            "pricefrom": str(busq["precio_min"]), "priceto": str(busq["precio_max"]),
        }
        if params["custtype"] == "T":  # todos: profesionales y particulares
            del params["custtype"]
        if solo_hoy:
            params["adage"] = "1"  # publicados en el último día
        params.update({k: str(v) for k, v in busq.get("extra", {}).items()})
        url = f"{DOMINIOS[pais]}/lst/{marca['slug']}?{urllib.parse.urlencode(params)}"
        pp = self._datos(url, pais)
        if not pp:
            return [], 0
        lista = [a for a in (_anuncio(l, pais, marca) for l in pp.get("listings", [])) if a]
        for a in lista:
            a["publicado_hoy"] = solo_hoy  # los de hoy también salen en la búsqueda con adage=1
        return lista, pp.get("numberOfPages") or 0

    def detalle(self, a):
        pp = self._datos(a["url"], a["pais"])
        if not pp:
            return None
        d = pp.get("listingDetails") or {}
        v = d.get("vehicle") or {}
        publico = (d.get("prices") or {}).get("public") or {}
        texto = str(d.get("warranty") or "")
        m = re.search(r"\d+", texto)
        if m:
            meses = int(m.group())
        else:
            meses = 12 if d.get("warrantyExists") else 0
        # En España muchos concesionarios anuncian el precio financiado y ponen
        # "Precio al contado: X euros" al principio de la descripción.
        anunciado = publico.get("priceRaw") or a.get("precio_anunciado") or a["precio"]
        return {
            "activo": d.get("status", "Active") == "Active",
            "precio_listado": anunciado,
            "precio_contado": precio_contado_en_texto(d.get("description"), anunciado) or anunciado,
            "garantia_meses": meses,
            "mediana_portal": publico.get("median"),
            "co2": (v.get("co2emissionInGramPerKmWithFallback") or {}).get("raw") or a["co2"],
            "publicado": d.get("createdTimestampWithOffset"),
            "carroceria": v.get("bodyType"),
            "texto": str(d.get("description") or ""),  # texto y extra: solo para el radar de reventa
            "extra": {"plazas": _numero(v.get("numberOfSeats")), "cambio": v.get("transmissionType"),
                      "sin_iva_origen": bool(re.search(r'"(?:vat|tax)\w*deductible":\s*true|ausweisbar',
                                                       json.dumps(d.get("prices") or {}), re.I))},
        }


def _numero(x):
    if isinstance(x, dict):
        x = x.get("raw") or x.get("formatted")
    m = re.search(r"\d+", str(x or ""))
    return int(m.group()) if m else None


def _anuncio(l, pais, marca):
    v = l.get("vehicle") or {}
    t = l.get("tracking") or {}
    precio = (l.get("price") or {}).get("priceRaw") or entero(t.get("price"))
    km = entero(t.get("mileage"))
    m = re.match(r"(\d{1,2})-(\d{4})", t.get("firstRegistration") or "")
    if not precio or km is None or not m:
        return None
    kw = None
    for det in l.get("vehicleDetails") or []:
        if det.get("iconName") == "speedometer":
            mk = re.search(r"(\d+)\s*kW", det.get("data") or "")
            kw = int(mk.group(1)) if mk else None
    co2 = None
    for w in l.get("wltpValues") or []:  # en Alemania el listado suele traer el CO2
        # "g/km" solo aparece en las emisiones de CO2 (el consumo va en l/100 km o kWh/100 km),
        # así que no hace falta que el texto diga "CO2" (en alemán a menudo no lo dice).
        mc = re.search(r"(\d+)\s*g\s*(?:CO2|CO₂)?\s*/\s*km", str(w), re.I)
        if mc:
            co2 = int(mc.group(1))
    loc = l.get("location") or {}
    imagenes = l.get("images") or []
    vendedor = l.get("seller") or {}
    version = v.get("modelVersionInput") or v.get("motorTypeName") or ""
    return anuncio(
        id="as24:" + l["id"], fuente=NOMBRE, pais=pais,
        url=DOMINIOS[pais] + l.get("url", ""),
        marca=marca["nombre"], grupo=v.get("modelGroup") or v.get("model") or "?",
        titulo=f'{marca["nombre"]} {v.get("model") or v.get("modelGroup") or ""}'.strip(), version=version,
        precio=int(precio), km=km,
        matriculacion=date(int(m.group(2)), int(m.group(1)), 15).isoformat(),
        kw=kw, combustible=v.get("fuel") or "", electrico=(t.get("fuelType") or "").lower() == "e",
        cambio=v.get("transmission") or "", ciudad=loc.get("city") or "",
        provincia=(loc.get("zip") or "")[:2] if pais == "ES" else "",
        financiado=bool((l.get("price") or {}).get("isConditionalPrice")),
        vendedor=vendedor.get("companyName") or "",
        particular=str(vendedor.get("type") or "").lower().startswith("private"),
        imagen=imagenes[0] if imagenes else "", etiqueta=t.get("priceLabel") or "", co2=co2,
    )
