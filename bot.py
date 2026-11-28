# -*- coding: utf-8 -*-
"""
Bot de noticias del ORO (XAUUSD) para Telegram.

Que hace, cada vez que se ejecuta:
  1. Lee varias fuentes de noticias gratuitas (RSS).
  2. Descarta las que ya envio antes y las que no tienen que ver con el oro.
  3. Le pide a DeepSeek un resumen corto en espanol y si es ALCISTA o BAJISTA para el oro.
  4. Te manda el aviso por Telegram (y Telegram lo pasa a tu reloj).
  5. Ademas, te avisa unos minutos antes de los datos de ALTO impacto del USD
     (calendario de ForexFactory).

No necesitas tocar este archivo. Todo se configura con "secretos" en GitHub:
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, DEEPSEEK_API_KEY
Opcionales: MIN_IMPORTANCIA (1 a 5, por defecto 3)

Esto NO es asesoramiento financiero: es un resumen automatico hecho por una IA,
que puede equivocarse.
"""

import html
import json
import os
import re
import sys
import time
import hashlib
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

# ----------------------------------------------------------------------------
# CONFIGURACION
# ----------------------------------------------------------------------------

FUENTES = [
    # (nombre que aparece en el aviso, direccion del RSS)
    ("investingLive", "https://investinglive.com/feed"),
    ("investingLive Bancos Centrales", "https://investinglive.com/feed/centralbank"),
    ("FXStreet", "https://xml.fxstreet.com/news/forex-news/index.xml"),
    ("Reserva Federal", "https://www.federalreserve.gov/feeds/press_all.xml"),
    ("Google News", "https://news.google.com/rss/search?q=(gold+OR+XAUUSD+OR+Fed+OR+Powell)+when:1h&hl=en-US&gl=US&ceid=US:en"),
]

# Palabras que hacen que una noticia "pase el primer filtro" (en ingles, porque
# las fuentes estan en ingles). DeepSeek despues decide si de verdad importa.
PALABRAS_CLAVE = [
    "gold", "xau", "bullion", "precious metal", "silver",
    "fed", "federal reserve", "fomc", "powell", "rate cut", "rate hike",
    "interest rate", "dot plot", "waller", "williams", "jefferson", "bowman", "goolsbee",
    "cpi", "pce", "inflation", "ppi", "nonfarm", "non-farm", "payrolls", "nfp",
    "jobless", "unemployment", "jobs report", "jolts", "adp", "ism", "gdp", "retail sales",
    "treasury", "yields", "10-year", "bond", "dollar", "dxy", "greenback",
    "usd/jpy", "usdjpy", "yen", "boj", "bank of japan",
    "tariff", "trade war", "sanction", "war", "missile", "attack", "iran", "israel",
    "russia", "ukraine", "china", "taiwan", "geopolitic", "safe haven", "safe-haven",
    "central bank", "pboc", "ecb", "recession", "shutdown", "debt ceiling", "trump",
]

MIN_IMPORTANCIA = int(os.getenv("MIN_IMPORTANCIA", "3"))  # 1 = todo, 5 = solo bombazos
MAX_EDAD_MINUTOS = 90          # ignora noticias mas viejas que esto
MAX_ANALISIS_POR_VUELTA = 12   # limite de consultas a DeepSeek por ejecucion
AVISO_CALENDARIO_MIN = 30      # avisar de datos de alto impacto con esta anticipacion
MINUTOS_SENAL_MIXTA = 30       # si un aviso contradice a otro de hace menos de esto, se marca
HORA_ARGENTINA = timezone(timedelta(hours=-3))

ARCHIVO_ESTADO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "estado.json")
CALENDARIO_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DRY_RUN = os.getenv("DRY_RUN", "") == "1"   # 1 = solo mostrar en pantalla, no enviar

HEADERS = {"User-Agent": "Mozilla/5.0 (gold-news-bot)"}


# ----------------------------------------------------------------------------
# ESTADO (para no repetir noticias)
# ----------------------------------------------------------------------------

def cargar_estado():
    try:
        with open(ARCHIVO_ESTADO, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def guardar_estado(estado):
    estado["vistas"] = estado.get("vistas", [])[-1500:]
    estado["eventos_avisados"] = estado.get("eventos_avisados", [])[-300:]
    with open(ARCHIVO_ESTADO, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False, indent=1)


def huella(texto):
    return hashlib.sha1(texto.encode("utf-8")).hexdigest()[:16]


# ----------------------------------------------------------------------------
# LECTURA DE NOTICIAS (RSS / Atom, sin librerias extra)
# ----------------------------------------------------------------------------

def limpiar(texto):
    texto = re.sub(r"<[^>]+>", " ", texto or "")
    texto = html.unescape(texto)
    return re.sub(r"\s+", " ", texto).strip()


def leer_fecha(texto):
    if not texto:
        return None
    texto = texto.strip()
    try:
        d = parsedate_to_datetime(texto)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(texto.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def hijo(elem, *nombres):
    for n in nombres:
        for e in elem.iter():
            if e.tag.split("}")[-1] == n and e is not elem:
                return e
    return None


def leer_rss(nombre, url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        r.raise_for_status()
        raiz = ET.fromstring(r.content)
    except Exception as e:  # una fuente caida no debe frenar al resto
        print(f"[aviso] No pude leer {nombre}: {e}")
        return []

    noticias = []
    for item in raiz.iter():
        if item.tag.split("}")[-1] not in ("item", "entry"):
            continue
        t = hijo(item, "title")
        titulo = limpiar(t.text if t is not None else "")
        l = hijo(item, "link")
        link = ""
        if l is not None:
            link = (l.text or l.get("href") or "").strip()
        d = hijo(item, "description", "summary", "content")
        desc = limpiar(d.text if d is not None else "")[:600]
        f = hijo(item, "pubDate", "published", "updated", "date")
        fecha = leer_fecha(f.text if f is not None else "")
        g = hijo(item, "guid", "id")
        ident = (g.text if g is not None and g.text else link or titulo).strip()
        if titulo:
            noticias.append({
                "fuente": nombre, "titulo": titulo, "link": link,
                "desc": desc, "fecha": fecha, "id": huella(ident),
                "clave_titulo": huella(re.sub(r"\W+", "", titulo.lower())[:80]),
            })
    return noticias


_PATRON = re.compile(r"\b(" + "|".join(re.escape(p.strip()) for p in PALABRAS_CLAVE) + r")\b")


def pasa_filtro(noticia):
    texto = (noticia["titulo"] + " " + noticia["desc"]).lower()
    return bool(_PATRON.search(texto))


# ----------------------------------------------------------------------------
# DEEPSEEK
# ----------------------------------------------------------------------------

PROMPT_SISTEMA = """Eres un analista de mercados que ayuda a una trader intradia de XAUUSD (oro) \
que tambien mira DXY, USDJPY y el rendimiento del bono US10Y.
Recibes UNA noticia en ingles. Responde SOLO con un JSON con estas claves:
- "relevante": true si la noticia puede mover el precio del oro en las proximas horas, si no false.
- "impacto": "ALCISTA", "BAJISTA" o "NEUTRAL" para el oro (XAUUSD).
- "importancia": numero entero de 1 (casi nada) a 5 (puede mover fuerte el oro ya).
- "resumen": maximo 2 frases cortas en espanol simple (Argentina), que digan que paso y por que \
afecta al oro (por ejemplo via dolar, tasas o refugio). Sin inventar datos que no esten en la noticia.
Reglas de referencia: dato de EE.UU. mas fuerte de lo esperado / Fed mas dura / rendimientos y dolar \
arriba suelen ser BAJISTAS para el oro; datos debiles / Fed mas blanda / tension geopolitica / \
busqueda de refugio suelen ser ALCISTAS. Si no esta claro, NEUTRAL."""


def analizar_con_deepseek(noticia):
    if not DEEPSEEK_API_KEY:
        return None
    contenido = f"Titulo: {noticia['titulo']}\nTexto: {noticia['desc']}\nFuente: {noticia['fuente']}"
    try:
        r = requests.post(
            "https://api.deepseek.com/chat/completions",
            headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                     "Content-Type": "application/json"},
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "system", "content": PROMPT_SISTEMA},
                             {"role": "user", "content": contenido}],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
                "max_tokens": 300,
            },
            timeout=60,
        )
        r.raise_for_status()
        texto = r.json()["choices"][0]["message"]["content"]
        datos = json.loads(texto)
        datos["importancia"] = int(datos.get("importancia", 0))
        datos["impacto"] = str(datos.get("impacto", "NEUTRAL")).upper()
        return datos
    except Exception as e:
        print(f"[aviso] DeepSeek fallo: {e}")
        return None


# ----------------------------------------------------------------------------
# TELEGRAM
# ----------------------------------------------------------------------------

def enviar_telegram(texto):
    if DRY_RUN or not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("----- (no enviado, modo prueba) -----\n" + texto + "\n")
        return True
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            data={"chat_id": TELEGRAM_CHAT_ID, "text": texto, "parse_mode": "HTML",
                  "disable_web_page_preview": "true"},
            timeout=20,
        )
        if r.status_code != 200:
            print(f"[error] Telegram respondio {r.status_code}: {r.text[:300]}")
            return False
        return True
    except Exception as e:
        print(f"[error] No pude enviar a Telegram: {e}")
        return False


ICONOS = {"ALCISTA": "🟢", "BAJISTA": "🔴", "NEUTRAL": "⚪"}


def armar_mensaje(noticia, analisis):
    hora = ""
    if noticia["fecha"]:
        hora = noticia["fecha"].astimezone(HORA_ARGENTINA).strftime("%H:%M")
    fuente = html.escape(noticia["fuente"])
    link = html.escape(noticia["link"], quote=True)
    if analisis:
        imp = analisis["impacto"] if analisis["impacto"] in ICONOS else "NEUTRAL"
        estrellas = "🔥" * max(1, min(5, analisis["importancia"]))
        cabecera = f"{ICONOS[imp]} <b>ORO {imp}</b> {estrellas}"
        cuerpo = html.escape(str(analisis.get("resumen", "")).strip())
    else:
        cabecera = "📰 <b>Noticia oro</b> (sin analisis IA)"
        cuerpo = html.escape(noticia["titulo"])
    pie = f"{fuente} · {hora}" + (f' · <a href="{link}">abrir</a>' if link else "")
    return f"{cabecera}\n{cuerpo}\n<i>{pie}</i>"


# ----------------------------------------------------------------------------
# CALENDARIO ECONOMICO (ForexFactory, solo USD de alto impacto)
# ----------------------------------------------------------------------------

def revisar_calendario(estado, ahora):
    # ForexFactory pide no descargarlo seguido: lo bajamos como maximo cada 1 hora
    ultimo = estado.get("calendario_descargado", 0)
    if time.time() - ultimo > 3600 or "calendario" not in estado:
        try:
            r = requests.get(CALENDARIO_URL, headers=HEADERS, timeout=20)
            r.raise_for_status()
            eventos = [e for e in r.json()
                       if e.get("country") == "USD" and e.get("impact") == "High"]
            estado["calendario"] = eventos
            estado["calendario_descargado"] = time.time()
        except Exception as e:
            print(f"[aviso] No pude leer el calendario: {e}")

    avisados = set(estado.get("eventos_avisados", []))
    for ev in estado.get("calendario", []):
        cuando = leer_fecha(ev.get("date", ""))
        if not cuando:
            continue
        faltan = (cuando - ahora).total_seconds() / 60
        clave = huella(ev.get("title", "") + ev.get("date", ""))
        if 0 <= faltan <= AVISO_CALENDARIO_MIN and clave not in avisados:
            hora = cuando.astimezone(HORA_ARGENTINA).strftime("%H:%M")
            extra = []
            if ev.get("forecast"):
                extra.append(f"Pronóstico: {ev['forecast']}")
            if ev.get("previous"):
                extra.append(f"Anterior: {ev['previous']}")
            texto = (f"⏰ <b>DATO USD ALTO IMPACTO</b> a las {hora} (en {int(faltan)} min)\n"
                     f"{html.escape(ev.get('title', ''))}\n"
                     + (html.escape(" · ".join(extra)) + "\n" if extra else "")
                     + "<i>Ojo con la volatilidad en el oro</i>")
            if enviar_telegram(texto):
                avisados.add(clave)
    estado["eventos_avisados"] = list(avisados)


# ----------------------------------------------------------------------------
# PROGRAMA PRINCIPAL
# ----------------------------------------------------------------------------

def una_vuelta(estado):
    ahora = datetime.now(timezone.utc)
    vistas = set(estado.get("vistas", []))
    primera_vez = not estado.get("iniciado")

    todas = []
    for nombre, url in FUENTES:
        todas.extend(leer_rss(nombre, url))
    print(f"Leidas {len(todas)} noticias de {len(FUENTES)} fuentes")

    if primera_vez:
        # La primera vez solo memoriza lo que ya existe, para no llenarte de mensajes viejos
        for n in todas:
            vistas.update([n["id"], n["clave_titulo"]])
        estado["vistas"] = list(vistas)
        estado["iniciado"] = True
        enviar_telegram("✅ <b>Bot de noticias del oro activado.</b>\n"
                        "Te voy a avisar de las noticias que puedan mover el XAUUSD.\n"
                        "<i>No es asesoramiento financiero.</i>")
        return

    nuevas = []
    for n in todas:
        if n["id"] in vistas or n["clave_titulo"] in vistas:
            continue
        vistas.update([n["id"], n["clave_titulo"]])
        if n["fecha"] and (ahora - n["fecha"]) > timedelta(minutes=MAX_EDAD_MINUTOS):
            continue
        if pasa_filtro(n):
            nuevas.append(n)
    estado["vistas"] = list(vistas)

    nuevas.sort(key=lambda n: n["fecha"] or ahora)
    print(f"{len(nuevas)} noticias nuevas pasaron el filtro de palabras clave")

    aprobadas = []  # (noticia, analisis)
    for n in nuevas[-MAX_ANALISIS_POR_VUELTA:]:
        analisis = analizar_con_deepseek(n)
        if analisis is not None:
            if not analisis.get("relevante") or analisis["importancia"] < MIN_IMPORTANCIA:
                print(f"  descartada ({analisis.get('importancia')}): {n['titulo']}")
                continue
        elif DEEPSEEK_API_KEY:
            continue  # DeepSeek fallo: mejor no mandar ruido
        aprobadas.append((n, analisis))

    enviar_avisos(aprobadas, estado, ahora)
    revisar_calendario(estado, ahora)


# ----------------------------------------------------------------------------
# SENALES MIXTAS: si hay noticias alcistas Y bajistas juntas, un solo mensaje
# ----------------------------------------------------------------------------

def direccion(analisis):
    if not analisis:
        return "NEUTRAL"
    d = analisis.get("impacto", "NEUTRAL")
    return d if d in ("ALCISTA", "BAJISTA") else "NEUTRAL"


def mensaje_mixto(aprobadas):
    peso = {"ALCISTA": 0, "BAJISTA": 0}
    lineas = []
    for n, a in aprobadas:
        d = direccion(a)
        imp = max(1, min(5, a["importancia"])) if a else 1
        if d in peso:
            peso[d] += imp
        hora = n["fecha"].astimezone(HORA_ARGENTINA).strftime("%H:%M") if n["fecha"] else ""
        resumen = html.escape(str(a.get("resumen", "")).strip() if a else n["titulo"])
        link = html.escape(n["link"], quote=True)
        abrir = f' <a href="{link}">abrir</a>' if link else ""
        lineas.append(f"{ICONOS[d]} {'🔥' * imp} {resumen}\n<i>{html.escape(n['fuente'])} · {hora}</i>{abrir}")

    if peso["ALCISTA"] > peso["BAJISTA"]:
        balance = f"Pesa más lo 🟢 alcista ({peso['ALCISTA']} vs {peso['BAJISTA']})"
    elif peso["BAJISTA"] > peso["ALCISTA"]:
        balance = f"Pesa más lo 🔴 bajista ({peso['BAJISTA']} vs {peso['ALCISTA']})"
    else:
        balance = f"Empate ({peso['ALCISTA']} vs {peso['BAJISTA']}): sin dirección clara"
    return (f"⚖️ <b>SEÑALES MIXTAS</b> ({len(aprobadas)} noticias)\n{balance}\n\n"
            + "\n\n".join(lineas))


def enviar_avisos(aprobadas, estado, ahora):
    if not aprobadas:
        return
    direcciones = {direccion(a) for _, a in aprobadas}

    if {"ALCISTA", "BAJISTA"} <= direcciones:
        # En esta misma vuelta hay noticias que tiran para lados opuestos
        enviar_telegram(mensaje_mixto(aprobadas))
        estado["ultimo_aviso"] = {"impacto": "MIXTO", "ts": ahora.timestamp()}
        return

    for n, a in aprobadas:
        texto = armar_mensaje(n, a)
        d = direccion(a)
        ultimo = estado.get("ultimo_aviso") or {}
        minutos = (ahora.timestamp() - ultimo.get("ts", 0)) / 60
        contrario = {"ALCISTA": "BAJISTA", "BAJISTA": "ALCISTA"}.get(d)
        if contrario and ultimo.get("impacto") == contrario and minutos <= MINUTOS_SENAL_MIXTA:
            # Contradice al aviso anterior, que llego hace poco
            texto = (f"⚖️ <b>SEÑALES MIXTAS</b>: contradice el aviso {ICONOS[contrario]} "
                     f"de hace {int(minutos)} min\n" + texto)
        if enviar_telegram(texto) and d != "NEUTRAL":
            estado["ultimo_aviso"] = {"impacto": d, "ts": ahora.timestamp()}


def main():
    # Modo "loop" para dejarlo corriendo en una PC: python bot.py --loop
    loop = "--loop" in sys.argv
    estado = cargar_estado()
    while True:
        try:
            una_vuelta(estado)
        finally:
            guardar_estado(estado)
        if not loop:
            break
        time.sleep(60)


if __name__ == "__main__":
    main()
