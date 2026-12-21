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
import shutil
import sqlite3
import subprocess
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
        # Si una nota nombra a alguno de estos, se marca con ⭐ y tiene prioridad
        "NOMBRES": "Cappabianca, Capabianca, Capobianca, Capiabianca",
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
        # Cuántas revisiones reintenta una nota cuya página no cargó antes de mandarla igual
        "REINTENTOS_NOTA": "3",
        # Cuántos segundos espera a que Ollama abra si estaba cerrado
        "ESPERA_OLLAMA_SEGUNDOS": "180",
        # Segundos de pausa entre una búsqueda y la siguiente (evita el bloqueo 429 de Google)
        "PAUSA_ENTRE_BUSQUEDAS": "4",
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


def cargar_temas(cfg=None):
    """Lee temas.txt. Cada línea: Etiqueta | búsqueda | palabras obligatorias."""
    nombres = patron_nombres(cfg) if cfg else None
    temas = []
    with open(os.path.join(BASE, "temas.txt"), encoding="utf-8-sig") as f:
        for linea in f:
            linea = linea.strip()
            if not linea or linea.startswith("#"):
                continue
            partes = [p.strip() for p in linea.split("|")]
            etiqueta = partes[0]
            consulta = partes[1] if len(partes) > 1 and partes[1] else etiqueta
            if len(partes) > 2 and partes[2]:
                palabras = [p for p in partes[2].split(",") if p.strip()]
            else:
                palabras = re.findall(r'"([^"]+)"', consulta) or [etiqueta]
            patron = patron_de(palabras)
            prioridad = bool(nombres and any(nombres.search(normalizar(p)) for p in palabras))
            temas.append({"etiqueta": etiqueta, "consulta": consulta, "patron": patron,
                          "prioridad": prioridad})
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


def patron_de(palabras):
    palabras = [normalizar(x) for x in palabras if normalizar(x)]
    if not palabras:
        return None
    return re.compile(r"\b(" + "|".join(re.escape(p) for p in palabras) + r")\b")


def patron_nombres(cfg):
    return patron_de(cfg["NOMBRES"].split(","))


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
        self.db.execute("CREATE TABLE IF NOT EXISTS intentos (clave TEXT PRIMARY KEY, n INTEGER)")
        self.db.execute("DELETE FROM intentos")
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

    def intento(self, clave):
        """Suma un intento fallido para esta nota y devuelve cuántos lleva (hoy)."""
        self.db.execute("CREATE TABLE IF NOT EXISTS intentos (clave TEXT PRIMARY KEY, n INTEGER)")
        self.db.execute("INSERT INTO intentos VALUES (?,1) ON CONFLICT(clave) DO UPDATE SET n=n+1",
                        (clave,))
        self.db.commit()
        return self.db.execute("SELECT n FROM intentos WHERE clave=?", (clave,)).fetchone()[0]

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
    for intento in range(3):
        r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
        if r.status_code == 429 and intento < 2:
            espera = 20 * (intento + 1)
            log.info("  el buscador pide ir más despacio (429), espero %d s...", espera)
            time.sleep(espera)
            continue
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
    """Convierte el link de news.google.com en el link real del diario (con reintentos)."""
    if not _gdecode or "news.google.com" not in link:
        return link
    for intento in range(3):
        try:
            r = _gdecode(link, interval=1)
            if isinstance(r, dict) and r.get("status") and r.get("decoded_url"):
                return r["decoded_url"]
        except Exception as ex:
            log.debug("No se pudo decodificar link de Google: %s", ex)
        time.sleep(2 + intento * 3)
    return link


# Frases típicas de muro de pago / publicación solo para registrados
MUROS = ("suscribite", "suscribete", "suscribirse", "suscripcion", "hacete socio", "hazte socio",
         "exclusivo para suscriptores", "solo para suscriptores", "contenido exclusivo",
         "para seguir leyendo", "para continuar leyendo", "segui leyendo", "sigue leyendo",
         "inicia sesion", "registrate", "registrese", "paywall", "acceso ilimitado")

SIN_ACCESO = "No se puede hacer resumen porque la web no permite ver la publicación entera."
SIN_CARGA = "No se pudo hacer el resumen porque la página de la nota no cargó (se intentó varias veces)."


def obtener_nota(link):
    """Baja la nota y devuelve {"texto", "estado"}.
    estado: ok | bloqueada (paga, privada, pide registro o no deja leerla) | error (no cargó) |
            sin_link (no se pudo sacar el link real de Google News)."""
    if "news.google.com" in link:
        return {"texto": "", "estado": "sin_link"}
    if not trafilatura:
        return {"texto": "", "estado": "error"}
    try:
        r = requests.get(link, headers={"User-Agent": UA, "Accept-Language": "es-AR,es;q=0.9"},
                         timeout=25, allow_redirects=True)
    except requests.RequestException:
        return {"texto": "", "estado": "error"}
    if r.status_code in (401, 402, 403, 451):
        return {"texto": "", "estado": "bloqueada"}
    if r.status_code != 200:
        return {"texto": "", "estado": "error"}
    pagina = r.text or ""
    texto = ""
    try:
        texto = trafilatura.extract(pagina, include_comments=False, include_tables=False,
                                    favor_precision=True) or ""
        if len(texto.split()) < 150:
            otro = trafilatura.extract(pagina, include_comments=False, include_tables=False,
                                       favor_recall=True) or ""
            if len(otro.split()) > len(texto.split()):
                texto = otro
    except Exception:
        pass
    palabras = len(texto.split())
    con_muro = any(m in sin_acentos(pagina.lower()) for m in MUROS)
    if palabras < 60 or (con_muro and palabras < 180):
        return {"texto": texto[:15000], "estado": "bloqueada"}
    return {"texto": texto[:15000], "estado": "ok"}


# ----------------------------------------------------------------- IA local (Ollama)
SISTEMA = """Sos un editor de noticias argentino especializado en la Fuerza Aérea Argentina,
defensa, aviación, aeroespacio y la Antártida. Seguís especialmente al Brigadier Ricardo
Gabriel Cappabianca (en los medios también aparece como Capabianca, Capobianca o Capiabianca).
Respondé SOLO con JSON válido con esta forma: {"relevante": true/false, "resumen": "..."}

RESUMEN (tiene que ser un resumen completo y bien hecho, no una línea suelta):
- Entre 5 y 7 oraciones, entre 90 y 160 palabras, en español claro y bien redactado.
- Primera oración: el hecho principal (qué pasó, dónde y cuándo).
- Después: quiénes intervienen y qué hizo o dijo cada uno. Si la nota nombra a Cappabianca,
  contá siempre qué tiene que ver él (qué hizo, qué dijo, en qué participó, qué cargo ocupa).
- Incluí los datos concretos que haya en el texto: cifras, fechas, cargos, nombres, lugares,
  unidades, aeronaves, sistemas. Si hay una frase textual importante, citala entre comillas.
- Cerrá con el contexto o las consecuencias que mencione la nota.
- Solo hechos que estén en el texto. No inventes nada ni agregues opinión.
- No empieces con "La nota" ni "El artículo". No repitas el título tal cual.

RELEVANTE:
- true si la nota trata de verdad del "Tema buscado" en el contexto de Fuerzas Armadas,
  defensa, Fuerza Aérea, aviación militar o civil, aeroespacio, radares de vigilancia, control
  aéreo o meteorológicos, o la Antártida argentina (bases, logística, Campaña Antártica).
- Si el tema buscado es una persona (Cappabianca, Etchegaray, Leiva), true SOLO si la nota
  nombra a esa persona y se trata del militar/brigadier, no de un homónimo.
- false para: recetas y gastronomía, animales y naturaleza (pingüinos, fauna, turismo
  antártico), radares de tránsito o de velocidad, brigadas de policía, bomberos o salud,
  deportes, espectáculos, homónimos, o notas que nombran el tema solo de pasada."""

SISTEMA_CAMBIO = """
ESTA ES UNA ACTUALIZACIÓN: la nota ya se había mandado antes y el texto que recibís son
SOLO las partes nuevas que se le agregaron. En el resumen contá qué cambió o qué se agregó
(entre 3 y 5 oraciones), sin repetir lo que ya se sabía."""

SISTEMA_RELEVANCIA = """Decí si este título/extracto trata de verdad del "Tema buscado" en el
contexto de Fuerza Aérea, defensa, aviación, aeroespacio, radares de vigilancia/control aéreo o la
Antártida argentina. Si el tema es una persona (Cappabianca, Etchegaray, Leiva), tiene que ser el
militar/brigadier y no un homónimo. false para recetas, animales, turismo, radares de tránsito,
brigadas de policía/bomberos, deportes, espectáculos.
Respondé SOLO con JSON: {"relevante": true/false, "resumen": ""}."""


class Resumidor:
    """Resume con un modelo local de Ollama (gratis, sin API ni claves).
    Mientras hay notas para resumir, el modelo queda cargado; si Ollama se cae, lo espera
    (y si está en esta PC intenta abrirlo) en vez de mandar notas sin resumen."""

    def __init__(self, cfg):
        self.url = cfg["OLLAMA_URL"].rstrip("/")
        self.modelo = cfg["OLLAMA_MODELO"]
        self.con_think = True
        self.ok = False
        self.espera_max = int(cfg.get("ESPERA_OLLAMA_SEGUNDOS", "180"))
        self.caida = False  # True = en este ciclo Ollama no respondió: no se lo vuelve a esperar
        self.ultimo_aviso = 0.0

    def _vivo(self):
        try:
            return requests.get(f"{self.url}/api/tags", timeout=10).json()
        except Exception:
            return None

    def _abrir_ollama(self):
        local = any(h in self.url for h in ("localhost", "127.0.0.1"))
        exe = shutil.which("ollama")
        if not exe and os.name == "nt":
            for base in (os.environ.get("LOCALAPPDATA", ""), os.environ.get("ProgramFiles", "")):
                for rel in (r"Programs\Ollama\ollama.exe", r"Ollama\ollama.exe"):
                    p = os.path.join(base, rel)
                    if base and os.path.exists(p):
                        exe = p
                        break
                if exe:
                    break
        if not local:
            return
        if not exe:
            log.warning("No encuentro el programa Ollama instalado en esta PC.")
            return
        log.info("Ollama no responde: intento abrirlo...")
        try:
            extra = {}
            if os.name == "nt":
                extra["creationflags"] = 0x00000008 | 0x00000200  # DETACHED + NEW_PROCESS_GROUP
            else:
                extra["start_new_session"] = True
            subprocess.Popen([exe, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             **extra)
        except Exception as ex:
            log.warning("No pude abrir Ollama: %s", ex)

    def nuevo_ciclo(self):
        self.caida = False

    def preparar(self, esperar=True):
        """Espera a que Ollama esté abierto (lo abre si puede) y que el modelo esté descargado.
        Si ya falló en este ciclo, no vuelve a esperar (para no trabar el bot)."""
        if self.caida:
            return False
        tags = self._vivo()
        if tags is None and not esperar:
            self.caida = True
            return False
        if tags is None:
            self._abrir_ollama()
            limite = time.time() + self.espera_max
            while tags is None and time.time() < limite:
                time.sleep(5)
                tags = self._vivo()
        if tags is None:
            log.error("No encuentro Ollama en %s. Instalalo desde https://ollama.com/download "
                      "y dejalo abierto (aparece como una llama en la barra de tareas).", self.url)
            self.ok = False
            self.caida = True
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

    def mantener_cargado(self):
        """Carga el modelo y lo deja en memoria sin límite hasta que termine el ciclo."""
        if self._vivo() is None:
            self.ok = False
        if not self.ok and not self.preparar():  # acá sí espera (una sola vez por ciclo)
            return False
        try:
            requests.post(f"{self.url}/api/generate",
                          json={"model": self.modelo, "keep_alive": -1}, timeout=600)
            return True
        except Exception:
            self.ok = False
            self.caida = True
            return False

    def soltar(self):
        """Terminado el ciclo, el modelo queda cargado 30 minutos más y después libera la RAM."""
        try:
            requests.post(f"{self.url}/api/generate",
                          json={"model": self.modelo, "keep_alive": "30m"}, timeout=60)
        except Exception:
            pass

    def _pedir(self, sistema, prompt, max_tokens=800):
        body = {"model": self.modelo, "stream": False, "format": "json", "keep_alive": -1,
                "messages": [{"role": "system", "content": sistema},
                             {"role": "user", "content": prompt}],
                "options": {"temperature": 0.2, "num_ctx": 8192, "num_predict": max_tokens}}
        if self.con_think:
            body["think"] = False
        for intento in range(4):
            if self.caida:
                return None
            if not self.ok and not self.preparar(esperar=False):
                return None
            try:
                r = requests.post(f"{self.url}/api/chat", json=body, timeout=900)
            except requests.RequestException as ex:
                log.warning("Ollama no respondió (%s). Reintento %d/3...", ex, intento + 1)
                self.ok = False
                time.sleep(10)
                continue
            if r.status_code == 200:
                try:
                    return self._json(r.json()["message"]["content"])
                except Exception:
                    log.warning("La IA respondió algo que no se pudo leer. Reintento...")
                    continue
            if r.status_code == 400 and "think" in r.text.lower() and "think" in body:
                self.con_think = False
                body.pop("think")
                continue
            if r.status_code == 404:
                self.ok = False
                continue
            log.warning("Error de Ollama %s: %s", r.status_code, r.text[:300])
            time.sleep(10)
        return None

    def resumir(self, tema, titulo, fuente, texto, actualizacion=False):
        """Devuelve {"relevante", "resumen"} con un resumen completo, o None si la IA no pudo."""
        minimo = 35 if actualizacion else 70
        prompt = (f"Tema buscado: {tema}\nTítulo: {titulo}\nMedio: {fuente}\n\n"
                  f"Texto completo de la nota:\n{(texto or '')[:12000]}")
        sistema = SISTEMA + (SISTEMA_CAMBIO if actualizacion else "")
        mejor = None
        for intento in range(3):
            r = self._pedir(sistema, prompt)
            if r is None:
                return mejor
            if not r["relevante"]:
                return r
            palabras = len(r["resumen"].split())
            if mejor is None or palabras > len(mejor["resumen"].split()):
                mejor = r
            if palabras >= minimo and normalizar(r["resumen"]) != normalizar(titulo):
                return r
            log.info("  el resumen quedó corto (%d palabras), le pido que lo rehaga...", palabras)
            prompt += ("\n\nIMPORTANTE: tu resumen anterior quedó corto o incompleto. Rehacelo "
                       "completo, con todos los datos concretos de la nota, siguiendo las reglas.")
        # tres intentos: acepto el mejor solo si es razonable
        if mejor and len(mejor["resumen"].split()) >= minimo * 0.6:
            return mejor
        return None

    def es_el(self, tema, titulo, extracto):
        """Chequeo rápido de relevancia cuando no hay texto completo. None si no hay IA."""
        if not self.ok and not self.preparar():
            return None
        r = self._pedir(SISTEMA_RELEVANCIA,
                        f"Tema buscado: {tema}\nTítulo: {titulo}\nExtracto: {extracto or '-'}",
                        max_tokens=100)
        return None if r is None else r["relevante"]

    @staticmethod
    def _json(txt):
        m = re.search(r"\{.*\}", txt, re.S)
        obj = json.loads(m.group(0) if m else txt)
        return {"relevante": bool(obj.get("relevante", True)),
                "resumen": str(obj.get("resumen", "")).strip()}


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
    cabeza = "🔄 <b>ACTUALIZADA</b> · " if actualizada else ("⭐ " if n.get("destacada") else "📰 ")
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
    nota = obtener_nota(previa["link"])
    texto = nota["texto"] if nota["estado"] == "ok" else ""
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
    if not r or not r["resumen"]:
        log.info("  la IA no pudo resumir la actualización; se reintenta en la próxima revisión.")
        return False  # no marco revisada: vuelve a intentar
    n = dict(n, link=previa["link"], fuente=n["fuente"] or previa["fuente"])
    if tg.enviar(armar_mensaje(n, r["resumen"], n["etiqueta"], actualizada=True)):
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
    nombres = patron_nombres(cfg)
    reintentos = int(cfg["REINTENTOS_NOTA"])

    temas = cargar_temas(cfg)
    patron_todos = re.compile("|".join(t["patron"].pattern for t in temas if t["patron"]) or "$^")

    def tema_de(*textos):
        """Primer tema (en el orden de temas.txt) que la nota nombra, o None."""
        for t in temas:
            if menciona(t["patron"], *textos):
                return t
        return None

    candidatos, ya_enviadas, titulos_ciclo = [], {}, set()
    for tema in temas:
        etiqueta, consulta = tema["etiqueta"], tema["consulta"]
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
            n["prioridad"] = tema["prioridad"] or menciona(nombres, n["titulo"], n["extracto"])
            previa = mem.buscar_enviada(n["titulo"], n["fuente"], ku)
            if previa is not None:  # mismo medio, misma nota: solo se revisa si cambió
                ya_enviadas.setdefault(previa["id"], (n, previa))
                continue
            if mem.esta(kt, ku):
                continue
            candidatos.append(n)
            nuevos += 1
        log.info("%-38s %3d resultados, %2d nuevos", etiqueta[:38], len(encontrados), nuevos)
        time.sleep(int(cfg["PAUSA_ENTRE_BUSQUEDAS"]))  # para que Google no bloquee (error 429)

    # las que nombran a Cappabianca primero (nunca quedan afuera por el tope), después las más nuevas
    candidatos.sort(key=lambda x: (x["prioridad"], x["fecha"]))
    if len(candidatos) > tope:
        log.info("Hay %d noticias nuevas; reviso las %d más recientes (el resto queda para el próximo ciclo).",
                 len(candidatos), tope)
        candidatos = candidatos[-tope:]

    ia.nuevo_ciclo()
    if candidatos or ya_enviadas:
        # el modelo queda cargado hasta resumir la última nota
        if not ia.mantener_cargado() and time.time() - ia.ultimo_aviso > 3600:
            ia.ultimo_aviso = time.time()
            hora = datetime.now(ARG).strftime("%d/%m/%Y %H:%M")
            tg.enviar(f"⚠️ {hora} · No encuentro Ollama (la IA que hace los resúmenes). "
                      "Abrilo en la PC (ícono de la llama al lado del reloj). Mientras tanto las "
                      "notas quedan en espera y se mandan apenas vuelva.")

    enviadas = descartadas = en_espera = 0
    try:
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

            nota = obtener_nota(n["link"])
            texto, estado = nota["texto"], nota["estado"]

            # 1) filtro duro: tiene que nombrar alguno de los temas (título, extracto o texto)
            tema = tema_de(n["titulo"], n["extracto"], texto)
            if tema is not None:
                n["etiqueta"] = tema["etiqueta"]
            else:
                if estado == "ok" or estado == "bloqueada":
                    log.info("  descartada (no nombra ninguno de los temas): %s", n["titulo"][:70])
                    mem.marcar(kt, ku)
                    descartadas += 1
                    continue
                # no se pudo abrir la nota: no se sabe si lo nombra. Reintento más tarde.
                if mem.intento(kt) < reintentos:
                    log.info("  no se pudo abrir (se reintenta): %s", n["titulo"][:80])
                    en_espera += 1
                else:
                    log.info("  descartada (no se pudo abrir y el título no nombra el tema): %s",
                             n["titulo"][:80])
                    mem.marcar(kt, ku)
                    descartadas += 1
                continue

            n["destacada"] = menciona(nombres, n["titulo"], n["extracto"], texto)
            # 2) resumen
            if estado == "ok":
                r = ia.resumir(n["etiqueta"], n["titulo"], n["fuente"], texto)
                if r is None:
                    log.warning("  la IA no pudo resumir, queda en espera: %s", n["titulo"][:80])
                    en_espera += 1
                    continue  # no se marca: se reintenta en la próxima revisión
                if filtro and not r["relevante"]:
                    log.info("  descartada (la IA dice que no es del tema): %s", n["titulo"][:80])
                    mem.marcar(kt, ku)
                    descartadas += 1
                    continue
                resumen = r["resumen"]
            elif estado == "bloqueada":
                if filtro and ia.es_el(n["etiqueta"], n["titulo"], n["extracto"] or texto[:600]) is False:
                    log.info("  descartada (la IA dice que no es del tema): %s", n["titulo"][:80])
                    mem.marcar(kt, ku)
                    descartadas += 1
                    continue
                resumen = SIN_ACCESO
                log.info("  web paga/privada, va sin resumen: %s", n["titulo"][:80])
            else:  # error o sin_link: la página no cargó
                if mem.intento(kt) < reintentos:
                    log.info("  la nota no cargó (se reintenta): %s", n["titulo"][:80])
                    en_espera += 1
                    continue
                resumen = SIN_CARGA

            if tg.enviar(armar_mensaje(n, resumen, n["etiqueta"])):
                mem.registrar_envio(n, texto if estado == "ok" else "")
                enviadas += 1
                log.info("  enviada: %s", n["titulo"][:80])

        actualizadas = 0
        for n, previa in ya_enviadas.values():
            try:
                if revisar_cambio(cfg, mem, ia, tg, n, previa, patron_todos):
                    actualizadas += 1
            except Exception as ex:
                log.warning("No pude revisar cambios de '%s': %s", previa["titulo"][:60], ex)
    finally:
        if candidatos or ya_enviadas:
            ia.soltar()

    log.info("Ciclo terminado: %d enviadas, %d actualizadas, %d descartadas, %d en espera.",
             enviadas, actualizadas, descartadas, en_espera)
    if enviadas == 0 and actualizadas == 0 and si(cfg["AVISAR_SIN_NOVEDADES"]):
        hora = datetime.now(ARG).strftime("%d/%m/%Y %H:%M")
        msg = f"🕒 {hora} · No hay noticias nuevas."
        if en_espera:
            msg = (f"🕒 {hora} · ⏳ Hay {en_espera} nota(s) en espera (la IA o la página no "
                   f"respondieron). Se reintentan en la próxima revisión.")
        tg.enviar(msg, silencioso=si(cfg["AVISO_SILENCIOSO"]))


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
        log.warning("Sin IA por ahora: las notas quedan en espera hasta que Ollama responda (no se mandan resúmenes a medias).")
    if a.prueba:
        return prueba(cfg, ia, tg)

    mem = Memoria(cfg["HORA_OLVIDO"])
    log.info("%d búsquedas en temas.txt. Las notas que nombran a %s salen con ⭐. "
             "La memoria se borra todos los días a las %02d:%02d.",
             len(cargar_temas(cfg)), cfg["NOMBRES"], mem.h, mem.m)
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
