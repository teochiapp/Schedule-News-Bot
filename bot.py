# -*- coding: utf-8 -*-
"""
Bot de noticias -> resumen con IA local (Ollama, gratis) -> Telegram

Uso:
    python bot.py            # corre siempre, revisa cada INTERVALO_MINUTOS
    python bot.py --una-vez  # una sola pasada (para el Programador de tareas)
    python bot.py --chatid   # muestra el chat_id de Telegram (mandale un mensaje al bot antes)
    python bot.py --prueba   # prueba Telegram y la IA
"""
import argparse
import html
import json
import logging
import os
import re
import sqlite3
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote_plus, urlencode, urlparse, urlunparse

import feedparser
import requests

try:
    import trafilatura
except ImportError:
    trafilatura = None

try:
    from googlenewsdecoder import gnewsdecoder as _gdecode
except ImportError:
    try:
        from googlenewsdecoder import new_decoderv1 as _gdecode
    except ImportError:
        _gdecode = None

BASE = os.path.dirname(os.path.abspath(__file__))
DATOS = os.environ.get("DATA_DIR") or BASE  # en Docker/Coolify: volumen persistente
os.makedirs(DATOS, exist_ok=True)
ARG = timezone(timedelta(hours=-3))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    datefmt="%d/%m %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler(os.path.join(DATOS, "bot.log"), encoding="utf-8")],
)
log = logging.getLogger("bot")


# ----------------------------------------------------------------- config
def cargar_config():
    cfg = {
        "TELEGRAM_TOKEN": "",
        "TELEGRAM_CHAT_ID": "",
        "OLLAMA_URL": "http://localhost:11434",
        "OLLAMA_MODELO": "gemma4:e4b",
        "INTERVALO_MINUTOS": "10",
        "ANTIGUEDAD_MAX_HORAS": "24",
        "MAX_NOTICIAS_POR_CICLO": "30",
        "FILTRO_IA": "si",
        "VISTA_PREVIA_LINK": "si",
        # Solo se manda una noticia si nombra a alguno de estos (sin importar mayúsculas/acentos)
        "NOMBRES": "Cappabianca, Capabianca, Capobianca",
        # A esta hora (Argentina) el bot olvida todo lo que mandó y arranca un día nuevo
        "HORA_OLVIDO": "23:59",
        # si = después de olvidar, solo considera noticias publicadas desde esa hora
        "SOLO_NOTICIAS_DEL_DIA": "si",
        # Cada cuántos minutos vuelve a abrir una nota ya enviada para ver si cambió
        "REVISAR_CAMBIOS_MINUTOS": "30",
        # Cuántas palabras nuevas tiene que tener una nota para reenviarla como actualizada
        "MIN_PALABRAS_CAMBIO": "25",
        # Manda "no hay noticias nuevas" al final de cada revisión sin novedades
        "AVISAR_SIN_NOVEDADES": "si",
        # si = ese aviso llega sin sonido ni vibración (igual se ve en el chat)
        "AVISO_SILENCIOSO": "si",
    }
    ruta = os.path.join(BASE, "config.env")
    if os.path.exists(ruta):
        with open(ruta, encoding="utf-8-sig") as f:
            for linea in f:
                linea = linea.strip()
                if not linea or linea.startswith("#") or "=" not in linea:
                    continue
                k, v = linea.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    for k in cfg:
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


def si(valor):
    return str(valor).strip().lower() in ("si", "sí", "s", "true", "1", "yes", "y")


def cargar_temas():
    temas = []
    with open(os.path.join(BASE, "temas.txt"), encoding="utf-8-sig") as f:
        for linea in f:
            linea = linea.strip()
            if not linea or linea.startswith("#"):
                continue
            if "|" in linea:
                etiqueta, consulta = [p.strip() for p in linea.split("|", 1)]
            else:
                etiqueta = consulta = linea
            temas.append((etiqueta, consulta))
    return temas


# ----------------------------------------------------------------- utilidades
def sin_acentos(t):
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")


def limpiar_html(t):
    t = re.sub(r"<[^>]+>", " ", t or "")
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def clave_titulo(titulo):
    t = sin_acentos(titulo.lower())
    t = re.sub(r"[^a-z0-9 ]", "", t)
    return "t:" + re.sub(r"\s+", " ", t).strip()[:90]


def clave_nota(titulo, fuente):
    """Mismo título + mismo medio. Dos medios distintos con el mismo título NO son duplicado."""
    return clave_titulo(titulo) + "|" + normalizar(fuente)


def clave_url(url):
    try:
        p = urlparse(url)
        q = [(k, v) for k, v in parse_qs(p.query).items()
             if not k.lower().startswith(("utm_", "fbclid", "gclid", "ocid"))]
        p = p._replace(netloc=p.netloc.lower().replace("www.", ""), fragment="",
                       query=urlencode(sorted(q), doseq=True))
        return "u:" + urlunparse(p).rstrip("/")
    except Exception:
        return "u:" + url


def hashtag(etiqueta):
    return "#" + re.sub(r"[^A-Za-z0-9]", "", sin_acentos(etiqueta.title()))


def fecha_de(entry):
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    if t:
        return datetime(*t[:6], tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def normalizar(t):
    t = sin_acentos((t or "").lower())
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", t)).strip()


def patron_nombres(cfg):
    nombres = [normalizar(x) for x in cfg["NOMBRES"].split(",") if normalizar(x)]
    if not nombres:
        return None
    return re.compile(r"\b(" + "|".join(re.escape(n) for n in nombres) + r")\b")


def menciona(patron, *textos):
    """True si alguno de los textos nombra a la persona buscada."""
    if patron is None:
        return True
    return any(t and patron.search(normalizar(t)) for t in textos)


def oraciones(texto):
    partes = re.split(r"(?<=[.!?])\s+|\n+", texto or "")
    return [p.strip() for p in partes if len(p.split()) >= 5]


def novedades(viejo, nuevo):
    """Devuelve las oraciones de 'nuevo' que no estaban en 'viejo'."""
    antes = {normalizar(o) for o in oraciones(viejo)}
    return [o for o in oraciones(nuevo) if normalizar(o) not in antes]


# ----------------------------------------------------------------- memoria del día
class Memoria:
    """Recuerda lo que se mandó (y lo descartado) durante el día. A HORA_OLVIDO borra todo."""

    def __init__(self, hora_olvido="23:59"):
        try:
            h, m = [int(x) for x in hora_olvido.split(":")]
        except Exception:
            h, m = 23, 59
        self.h, self.m = h, m
        self.db = sqlite3.connect(os.path.join(DATOS, "vistos.db"))
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS vistos (clave TEXT PRIMARY KEY, fecha TEXT);
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS enviadas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                clave_url TEXT, clave_titulo TEXT, titulo TEXT, link TEXT, fuente TEXT,
                texto TEXT, enviada TEXT, revisada TEXT, versiones INTEGER DEFAULT 1);
            CREATE INDEX IF NOT EXISTS ix_env_url ON enviadas(clave_url);
            CREATE INDEX IF NOT EXISTS ix_env_tit ON enviadas(clave_titulo);
        """)
        self.db.commit()
        self.olvidar_si_toca()

    # --- manejo del día
    def ultimo_olvido(self):
        """Momento (hora Argentina) del último borrado programado."""
        ahora = datetime.now(ARG)
        corte = ahora.replace(hour=self.h, minute=self.m, second=0, microsecond=0)
        return corte if ahora >= corte else corte - timedelta(days=1)

    def proximo_olvido(self):
        return self.ultimo_olvido() + timedelta(days=1)

    def olvidar_si_toca(self):
        dia = self.ultimo_olvido().isoformat()
        fila = self.db.execute("SELECT v FROM meta WHERE k='dia'").fetchone()
        if fila and fila["v"] == dia:
            return False
        n = self.db.execute("SELECT COUNT(*) FROM enviadas").fetchone()[0]
        self.db.execute("DELETE FROM vistos")
        self.db.execute("DELETE FROM enviadas")
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('dia', ?)", (dia,))
        self.db.commit()
        if fila:
            log.info("Memoria borrada (%02d:%02d): se olvidaron %d noticias enviadas. Arranca un día nuevo.",
                     self.h, self.m, n)
        return True

    # --- noticias descartadas / ya procesadas
    def esta(self, *claves):
        for c in claves:
            if c and self.db.execute("SELECT 1 FROM vistos WHERE clave=?", (c,)).fetchone():
                return True
        return False

    def marcar(self, *claves):
        ahora = datetime.now(timezone.utc).isoformat()
        for c in claves:
            if c:
                self.db.execute("INSERT OR IGNORE INTO vistos VALUES (?,?)", (c, ahora))
        self.db.commit()

    # --- noticias enviadas
    def buscar_enviada(self, titulo, fuente, ku):
        """Devuelve la nota ya enviada si es del MISMO medio (mismo link, o mismo título en el
        mismo medio). La misma noticia en otro medio no cuenta: esa sí se manda."""
        return self.db.execute("SELECT * FROM enviadas WHERE clave_url=? OR clave_titulo=?",
                               (ku, clave_nota(titulo, fuente))).fetchone()

    def registrar_envio(self, n, texto):
        ahora = datetime.now(timezone.utc).isoformat()
        self.db.execute(
            "INSERT INTO enviadas (clave_url, clave_titulo, titulo, link, fuente, texto, enviada, revisada) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (clave_url(n["link"]), clave_nota(n["titulo"], n["fuente"]), n["titulo"], n["link"], n["fuente"],
             texto or "", ahora, ahora))
        self.db.commit()
        self.marcar(clave_nota(n["titulo"], n["fuente"]), clave_url(n["link"]))

    def toca_revisar(self, fila, minutos):
        try:
            ultima = datetime.fromisoformat(fila["revisada"])
        except Exception:
            return True
        return datetime.now(timezone.utc) - ultima >= timedelta(minutes=minutos)

    def marcar_revisada(self, id_, texto=None, titulo=None, nueva_version=False):
        ahora = datetime.now(timezone.utc).isoformat()
        self.db.execute("UPDATE enviadas SET revisada=? WHERE id=?", (ahora, id_))
        if texto is not None:
            self.db.execute("UPDATE enviadas SET texto=? WHERE id=?", (texto, id_))
        if titulo:
            self.db.execute("UPDATE enviadas SET titulo=? WHERE id=?", (titulo, id_))
        if nueva_version:
            self.db.execute("UPDATE enviadas SET versiones=versiones+1 WHERE id=?", (id_,))
        self.db.commit()


# ----------------------------------------------------------------- buscadores
def bajar_feed(url):
    r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
    r.raise_for_status()
    return feedparser.parse(r.content)


def buscar_google(consulta, horas):
    q = f"{consulta} when:{max(1, horas)}h"
    url = ("https://news.google.com/rss/search?q=" + quote_plus(q) +
           "&hl=es-419&gl=AR&ceid=AR:es-419")
    salida = []
    for e in bajar_feed(url).entries:
        fuente = (e.get("source") or {}).get("title", "")
        titulo = limpiar_html(e.get("title", ""))
        if fuente and titulo.endswith(" - " + fuente):
            titulo = titulo[: -len(" - " + fuente)]
        salida.append({"titulo": titulo, "link": e.get("link", ""), "fuente": fuente,
                       "fecha": fecha_de(e), "extracto": "", "google": True})
    return salida


def buscar_bing(consulta):
    url = ("https://www.bing.com/news/search?q=" + quote_plus(consulta) +
           "&format=rss&setlang=es-419&cc=AR&qft=sortbydate%3d%221%22")
    salida = []
    for e in bajar_feed(url).entries:
        link = e.get("link", "")
        real = parse_qs(urlparse(link).query).get("url")
        if real:
            link = real[0]
        fuente = e.get("news_source") or urlparse(link).netloc.replace("www.", "")
        salida.append({"titulo": limpiar_html(e.get("title", "")), "link": link,
                       "fuente": fuente, "fecha": fecha_de(e),
                       "extracto": limpiar_html(e.get("summary", "")), "google": False})
    return salida


def resolver_google(link):
    """Convierte el link de news.google.com en el link real del diario."""
    if not _gdecode or "news.google.com" not in link:
        return link
    try:
        r = _gdecode(link, interval=1)
        if isinstance(r, dict) and r.get("status") and r.get("decoded_url"):
            return r["decoded_url"]
    except Exception as ex:
        log.debug("No se pudo decodificar link de Google: %s", ex)
    return link


def texto_de_nota(link):
    if not trafilatura or "news.google.com" in link:
        return ""
    try:
        r = requests.get(link, headers={"User-Agent": UA, "Accept-Language": "es-AR,es"},
                         timeout=15)
        if r.status_code != 200:
            return ""
        texto = trafilatura.extract(r.text, include_comments=False, include_tables=False,
                                    favor_precision=True) or ""
        return texto[:6000]
    except Exception:
        return ""


# ----------------------------------------------------------------- IA local (Ollama)
SISTEMA = """Sos un editor de noticias argentino que sigue todo lo que se publica sobre el
Brigadier Ricardo Gabriel Cappabianca (Fuerza Aérea Argentina). En los medios su apellido
también aparece mal escrito como "Capabianca" o "Capobianca".
Respondé SOLO con JSON válido con esta forma: {"relevante": true/false, "resumen": "..."}

RESUMEN:
- 3 o 4 oraciones, máximo 90 palabras, en español claro.
- Contá qué tiene que ver Cappabianca con la noticia: qué hizo, qué dijo o en qué participó,
  dónde y cuándo, con los datos concretos (cifras, cargos, lugares).
- Solo hechos que estén en el texto. No inventes nada ni agregues opinión.
- Si solo tenés el título y un extracto corto, resumí eso sin rellenar.
- No empieces con "La nota" ni "El artículo".

RELEVANTE:
- true SOLO si el texto nombra al Brigadier Ricardo Gabriel Cappabianca (o su apellido con
  alguna de esas grafías) y se refiere a él.
- false si no lo nombra, aunque hable de la Fuerza Aérea, defensa, aviones, la Antártida, etc.
- false si es otra persona con el mismo apellido (un homónimo que no es el brigadier)
  o si es otra cosa: recetas, animales, deportes, espectáculos, etc."""

SISTEMA_CAMBIO = """
ESTA ES UNA ACTUALIZACIÓN: la nota ya se había mandado antes y el texto que recibís son
SOLO las partes nuevas que se le agregaron. En el resumen contá qué cambió o qué se agregó,
sin repetir lo que ya se sabía."""


class Resumidor:
    """Resume con un modelo local de Ollama (gratis, sin API ni claves)."""

    def __init__(self, cfg):
        self.url = cfg["OLLAMA_URL"].rstrip("/")
        self.modelo = cfg["OLLAMA_MODELO"]
        self.con_think = True
        self.ok = False

    def preparar(self):
        """Verifica que Ollama esté abierto y que el modelo esté descargado (si no, lo baja)."""
        try:
            tags = requests.get(f"{self.url}/api/tags", timeout=10).json()
        except Exception:
            log.error("No encuentro Ollama en %s. Instalalo desde https://ollama.com/download "
                      "y dejalo abierto (aparece como una llama en la barra de tareas).", self.url)
            self.ok = False
            return False
        nombres = {m.get("name", "") for m in tags.get("models", [])}
        buscado = self.modelo if ":" in self.modelo else self.modelo + ":latest"
        if buscado not in nombres:
            log.info("Descargando el modelo %s (una sola vez, puede tardar varios minutos)...", self.modelo)
            try:
                r = requests.post(f"{self.url}/api/pull",
                                  json={"model": self.modelo, "stream": False}, timeout=7200)
                if r.status_code != 200:
                    log.error("No se pudo descargar %s: %s", self.modelo, r.text[:300])
                    return False
            except Exception as ex:
                log.error("No se pudo descargar %s: %s", self.modelo, ex)
                return False
            log.info("Modelo %s listo.", self.modelo)
        self.ok = True
        return True

    def hay_ia(self):
        return self.ok

    def resumir(self, tema, titulo, fuente, texto, actualizacion=False):
        if not self.ok and not self.preparar():
            return None
        prompt = (f"Tema buscado: {tema}\nTítulo: {titulo}\nMedio: {fuente}\n\n"
                  f"Texto de la nota:\n{(texto or '(no disponible, usá solo el título)')[:5000]}")
        sistema = SISTEMA + (SISTEMA_CAMBIO if actualizacion else "")
        body = {"model": self.modelo, "stream": False, "format": "json", "keep_alive": "20m",
                "messages": [{"role": "system", "content": sistema},
                             {"role": "user", "content": prompt}],
                "options": {"temperature": 0.2, "num_ctx": 4096, "num_predict": 400}}
        if self.con_think:
            body["think"] = False
        for intento in range(2):
            try:
                r = requests.post(f"{self.url}/api/chat", json=body, timeout=600)
            except requests.RequestException as ex:
                log.error("Ollama no responde (%s). ¿Está abierto?", ex)
                self.ok = False
                return None
            if r.status_code == 200:
                try:
                    return self._json(r.json()["message"]["content"])
                except Exception:
                    return None
            if r.status_code == 400 and "think" in r.text.lower() and "think" in body:
                self.con_think = False
                body.pop("think")
                continue
            if r.status_code == 404:
                self.ok = False
                if self.preparar():
                    continue
            log.error("Error de Ollama %s: %s", r.status_code, r.text[:300])
            return None
        return None

    @staticmethod
    def _json(txt):
        try:
            m = re.search(r"\{.*\}", txt, re.S)
            obj = json.loads(m.group(0) if m else txt)
            return {"relevante": bool(obj.get("relevante", True)),
                    "resumen": str(obj.get("resumen", "")).strip()}
        except Exception:
            return None


# ----------------------------------------------------------------- Telegram
class Telegram:
    def __init__(self, cfg):
        self.token = cfg["TELEGRAM_TOKEN"]
        self.chat = cfg["TELEGRAM_CHAT_ID"]
        self.preview = si(cfg["VISTA_PREVIA_LINK"])

    def enviar(self, texto, silencioso=False):
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        datos = {"chat_id": self.chat, "text": texto, "parse_mode": "HTML",
                 "disable_web_page_preview": not self.preview,
                 "disable_notification": silencioso}
        for _ in range(5):
            r = requests.post(url, data=datos, timeout=30)
            if r.status_code == 200:
                time.sleep(1.2)
                return True
            if r.status_code == 429:
                espera = r.json().get("parameters", {}).get("retry_after", 10)
                time.sleep(espera + 1)
                continue
            log.error("Error Telegram %s: %s", r.status_code, r.text[:300])
            return False
        return False


def armar_mensaje(n, resumen, etiqueta, actualizada=False):
    e = html.escape
    fecha = n["fecha"].astimezone(ARG).strftime("%d/%m/%Y %H:%M")
    cabeza = "🔄 <b>ACTUALIZADA</b> · " if actualizada else "📰 "
    partes = [f"{cabeza}<b>{e(n['titulo'])}</b>",
              f"🗞 {e(n['fuente'] or 'Fuente desconocida')} · 🕒 {fecha}",
              "",
              e(resumen),
              "",
              f'🔗 <a href="{e(n["link"], quote=True)}">Leer la nota completa</a>',
              hashtag(etiqueta)]
    return "\n".join(partes)[:4000]


# ----------------------------------------------------------------- ciclo principal
def revisar_cambio(cfg, mem, ia, tg, n, previa, patron):
    """Vuelve a abrir una nota ya enviada. Si tiene texto nuevo, la reenvía como ACTUALIZADA."""
    if not mem.toca_revisar(previa, int(cfg["REVISAR_CAMBIOS_MINUTOS"])):
        return False
    texto = texto_de_nota(previa["link"])
    viejo = previa["texto"] or ""
    if not texto:
        mem.marcar_revisada(previa["id"])
        return False
    if not viejo:
        # la primera vez no se pudo leer la nota: guardo esta versión como base para comparar
        mem.marcar_revisada(previa["id"], texto=texto)
        return False
    if len(texto) < len(viejo) * 0.5:
        # vino mucho más corta (muro de pago, error de carga): no la tomo como cambio
        mem.marcar_revisada(previa["id"])
        return False
    nuevas = novedades(viejo, texto)
    palabras = sum(len(o.split()) for o in nuevas)
    if palabras < int(cfg["MIN_PALABRAS_CAMBIO"]) or not menciona(patron, n["titulo"], texto):
        mem.marcar_revisada(previa["id"])
        return False
    agregado = "\n".join(nuevas)
    r = ia.resumir(n["etiqueta"], n["titulo"], n["fuente"] or previa["fuente"], agregado,
                   actualizacion=True)
    resumen = (r or {}).get("resumen") or " ".join(agregado.split()[:80]) + "…"
    n = dict(n, link=previa["link"], fuente=n["fuente"] or previa["fuente"])
    if tg.enviar(armar_mensaje(n, resumen, n["etiqueta"], actualizada=True)):
        mem.marcar_revisada(previa["id"], texto=texto, titulo=n["titulo"], nueva_version=True)
        log.info("  ACTUALIZADA (%d palabras nuevas): %s", palabras, n["titulo"][:80])
        return True
    return False


def ciclo(cfg, mem, ia, tg):
    mem.olvidar_si_toca()
    horas = int(cfg["ANTIGUEDAD_MAX_HORAS"])
    limite = datetime.now(timezone.utc) - timedelta(hours=horas)
    if si(cfg["SOLO_NOTICIAS_DEL_DIA"]):
        limite = max(limite, mem.ultimo_olvido().astimezone(timezone.utc))
    tope = int(cfg["MAX_NOTICIAS_POR_CICLO"])
    filtro = si(cfg["FILTRO_IA"])
    patron = patron_nombres(cfg)

    candidatos, ya_enviadas, titulos_ciclo = [], {}, set()
    for etiqueta, consulta in cargar_temas():
        encontrados = []
        for nombre, fn in (("Google", lambda: buscar_google(consulta, horas)),
                           ("Bing", lambda: buscar_bing(consulta))):
            try:
                encontrados += fn()
            except Exception as ex:
                log.warning("%s falló para '%s': %s", nombre, etiqueta, ex)
        nuevos = 0
        for n in encontrados:
            if not n["titulo"] or not n["link"] or n["fecha"] < limite:
                continue
            kt, ku = clave_nota(n["titulo"], n["fuente"]), clave_url(n["link"])
            if kt in titulos_ciclo or ku in titulos_ciclo:
                continue
            titulos_ciclo.update((kt, ku))
            n["etiqueta"] = etiqueta
            previa = mem.buscar_enviada(n["titulo"], n["fuente"], ku)
            if previa is not None:  # mismo medio, misma nota: solo se revisa si cambió
                ya_enviadas.setdefault(previa["id"], (n, previa))
                continue
            if mem.esta(kt, ku):
                continue
            candidatos.append(n)
            nuevos += 1
        log.info("%-38s %3d resultados, %2d nuevos", etiqueta[:38], len(encontrados), nuevos)
        time.sleep(1)

    candidatos.sort(key=lambda x: x["fecha"])
    if len(candidatos) > tope:
        log.info("Hay %d noticias nuevas; reviso las %d más recientes (el resto queda para el próximo ciclo).",
                 len(candidatos), tope)
        candidatos = candidatos[-tope:]

    enviadas = descartadas = 0
    for n in candidatos:
        if n.get("google"):
            n["link"] = resolver_google(n["link"])
        ku = clave_url(n["link"])
        kt = clave_nota(n["titulo"], n["fuente"])
        previa = mem.buscar_enviada(n["titulo"], n["fuente"], ku)
        if previa is not None:
            ya_enviadas.setdefault(previa["id"], (n, previa))
            mem.marcar(kt)
            continue
        if mem.esta(ku):
            mem.marcar(kt)
            continue
        texto = texto_de_nota(n["link"])
        # 1) filtro duro: tiene que nombrar al brigadier en el título, el extracto o la nota
        if not menciona(patron, n["titulo"], n["extracto"], texto):
            log.info("  descartada (no lo nombra): %s", n["titulo"][:80])
            mem.marcar(kt, ku)
            descartadas += 1
            continue
        # 2) la IA descarta homónimos u otras personas con el mismo apellido
        r = ia.resumir(n["etiqueta"], n["titulo"], n["fuente"], texto or n["extracto"])
        if r and filtro and not r["relevante"]:
            log.info("  descartada (la IA dice que no es él): %s", n["titulo"][:80])
            mem.marcar(kt, ku)
            descartadas += 1
            continue
        resumen = (r or {}).get("resumen") or n["extracto"] or "(Sin resumen disponible)"
        if tg.enviar(armar_mensaje(n, resumen, n["etiqueta"])):
            mem.registrar_envio(n, texto)
            enviadas += 1
            log.info("  enviada: %s", n["titulo"][:80])

    actualizadas = 0
    for n, previa in ya_enviadas.values():
        try:
            if revisar_cambio(cfg, mem, ia, tg, n, previa, patron):
                actualizadas += 1
        except Exception as ex:
            log.warning("No pude revisar cambios de '%s': %s", previa["titulo"][:60], ex)

    log.info("Ciclo terminado: %d enviadas, %d actualizadas, %d descartadas.",
             enviadas, actualizadas, descartadas)
    if enviadas == 0 and actualizadas == 0 and si(cfg["AVISAR_SIN_NOVEDADES"]):
        hora = datetime.now(ARG).strftime("%d/%m/%Y %H:%M")
        tg.enviar(f"🕒 {hora} · No hay noticias nuevas.", silencioso=si(cfg["AVISO_SILENCIOSO"]))


def mostrar_chatid(cfg):
    r = requests.get(f"https://api.telegram.org/bot{cfg['TELEGRAM_TOKEN']}/getUpdates", timeout=20).json()
    chats = {}
    for u in r.get("result", []):
        m = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        c = m.get("chat")
        if c:
            chats[c["id"]] = c.get("title") or c.get("first_name") or c.get("username")
    if not chats:
        log.info("No encontré mensajes. Mandale cualquier mensaje a tu bot en Telegram (o agregalo al "
              "grupo/canal y escribí algo) y volvé a ejecutar esto.")
    for cid, nombre in chats.items():
        log.info("chat_id: %s   (%s)", cid, nombre)


def prueba(cfg, ia, tg):
    print("Probando la IA local (Ollama, modelo %s)..." % ia.modelo)
    r = ia.resumir("Brigadier Cappabianca", "Prueba del bot",
                   "Prueba", "El Brigadier Ricardo Gabriel Cappabianca encabezó en la Base Marambio "
                             "la recepción de un Hércules C-130 de la Fuerza Aérea Argentina con carga "
                             "y personal para la Campaña Antártica.")
    print("  IA:", r if r else "FALLÓ (¿está abierto Ollama? mirá bot.log)")
    print("Probando Telegram...")
    ok = tg.enviar("✅ El bot de noticias está funcionando.")
    print("  Telegram:", "OK, revisá el chat" if ok else "FALLÓ (revisá token y chat_id)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--una-vez", action="store_true")
    ap.add_argument("--chatid", action="store_true")
    ap.add_argument("--prueba", action="store_true")
    a = ap.parse_args()

    cfg = cargar_config()
    if not cfg["TELEGRAM_TOKEN"] or "PEGA" in cfg["TELEGRAM_TOKEN"]:
        log.error("Falta TELEGRAM_TOKEN (en config.env o en las variables de Coolify).")
        time.sleep(300)
        sys.exit(1)
    if a.chatid:
        return mostrar_chatid(cfg)
    if not cfg["TELEGRAM_CHAT_ID"] or "PEGA" in cfg["TELEGRAM_CHAT_ID"]:
        log.error("Falta TELEGRAM_CHAT_ID. Mandale un mensaje a tu bot en Telegram; acá abajo aparece el "
                  "número. Copialo en TELEGRAM_CHAT_ID y volvé a desplegar.")
        while True:
            try:
                mostrar_chatid(cfg)
            except Exception as ex:
                log.error("No pude consultar Telegram: %s", ex)
            time.sleep(60)
    ia, tg = Resumidor(cfg), Telegram(cfg)
    if not ia.preparar():
        log.warning("Sin IA por ahora: se mandarán las noticias sin resumen hasta que Ollama esté abierto.")
    if a.prueba:
        return prueba(cfg, ia, tg)

    mem = Memoria(cfg["HORA_OLVIDO"])
    log.info("Solo se mandan noticias que nombren a: %s. La memoria se borra todos los días a las %02d:%02d.",
             cfg["NOMBRES"], mem.h, mem.m)
    if _gdecode is None:
        log.warning("Falta 'googlenewsdecoder': los links de Google News no se convertirán al link del diario.")
    if trafilatura is None:
        log.warning("Falta 'trafilatura': se resumirá solo con título/extracto.")

    while True:
        try:
            ciclo(cfg, mem, ia, tg)
        except Exception as ex:
            log.exception("Error en el ciclo: %s", ex)
            try:
                hora = datetime.now(ARG).strftime("%d/%m/%Y %H:%M")
                tg.enviar(f"⚠️ {hora} · El bot tuvo un error en esta revisión: "
                          f"{html.escape(str(ex))[:300]}\nVuelve a intentar en la próxima.")
            except Exception:
                pass
        if a.una_vez:
            break
        minutos = int(cfg["INTERVALO_MINUTOS"])
        proxima = datetime.now(ARG) + timedelta(minutes=minutos)
        olvido = mem.proximo_olvido()
        if olvido < proxima:
            proxima = olvido  # se despierta justo a la hora de olvidar
        log.info("Próxima revisión a las %s. (Cerrá esta ventana para detener el bot)",
                 proxima.strftime("%H:%M"))
        while True:
            falta = (proxima - datetime.now(ARG)).total_seconds()
            if falta <= 0:
                break
            time.sleep(min(falta, 30))
        try:
            mem.olvidar_si_toca()
        except Exception as ex:
            log.exception("Error al borrar la memoria: %s", ex)


if __name__ == "__main__":
    main()
