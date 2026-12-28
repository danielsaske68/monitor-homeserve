import os
import time
import threading
import logging
import re
from collections import deque
import sys
import requests
import sqlite3
from io import BytesIO
from urllib.parse import quote_plus
from html import escape as esc_html
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from bs4 import BeautifulSoup
from flask import Flask, request, jsonify, send_from_directory, send_file, render_template_string, g
from datetime import datetime, timedelta
try:
    from zoneinfo import ZoneInfo
    ZONA_ESPANA = ZoneInfo("Europe/Madrid")
except Exception:  # sin base de datos de zonas horarias: se usa UTC+1 como aproximación
    ZONA_ESPANA = None
from dotenv import load_dotenv
from werkzeug.utils import secure_filename

# Importar la base de datos de baremos asegurando el nombre correcto
try:
    from baremos import BAREMOS_DATA
except ImportError:
    try:
        from baremos import BAREMOS_DB as BAREMOS_DATA
    except ImportError:
        BAREMOS_DATA = []

load_dotenv()

# =========================================================
# CONFIG
# =========================================================

USUARIO = os.getenv("USUARIO")
PASSWORD = os.getenv("PASSWORD")
BOT_TOKEN = os.getenv("BOT_TOKEN")
INTERVALO = int(os.getenv("INTERVALO_SEGUNDOS", 20))
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "1234")

LOGIN_URL = "https://www.clientes.homeserve.es/cgi-bin/fccgi.exe?w3exec=PROF_PASS&utm_source=homeserve.es&utm_medium=referral&utm_campaign=homeserve_footer&utm_content=profesionales"
ASIGNACION_URL = "https://www.clientes.homeserve.es/cgi-bin/fccgi.exe?w3exec=prof_asignacion"
BASE_URL = "https://www.clientes.homeserve.es/cgi-bin/fccgi.exe"
SERVICIOS_CURSO_URL = "https://www.clientes.homeserve.es/cgi-bin/fccgi.exe?w3exec=lista_servicios_total"

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                    stream=sys.stdout, force=True)
logger = logging.getLogger("bot")
logger.info("🚀 Bot arrancando")

app = Flask(__name__)

# =========================================================
# STATE & DB
# =========================================================

SERVICIOS_ACTUALES = {}
ULTIMA_RENOVACION_SESION = [0.0]
RENOVAR_SESION_SI_VACIO_SEG = 300
RENOVAR_SESION_PERIODICA_SEG = 1200
ULTIMO_LOGIN_OK = [0.0]
PAUSA_NOCTURNA_INICIO_H = 0   # el monitor se pausa a las 00:00 (hora de España)
PAUSA_NOCTURNA_FIN_H = 4      # y vuelve a las 04:00 (hora de España)
PENDIENTES_AUTOACEPTAR = set()  # forzados de hoy cuyo último intento de aceptar falló


def ahora_espana():
    if ZONA_ESPANA is not None:
        return datetime.now(ZONA_ESPANA)
    return datetime.utcnow() + timedelta(hours=1)


def hoy_espana_iso():
    return ahora_espana().date().isoformat()


def segundos_hasta_fin_pausa(ahora=None):
    """0 si el monitor debe trabajar; si estamos en la franja de pausa, segundos que faltan para que acabe."""
    ahora = ahora or ahora_espana()
    if PAUSA_NOCTURNA_INICIO_H <= ahora.hour < PAUSA_NOCTURNA_FIN_H:
        fin = ahora.replace(hour=PAUSA_NOCTURNA_FIN_H, minute=0, second=0, microsecond=0)
        return max(1.0, (fin - ahora).total_seconds())
    return 0
USER_STATE = {}
SERV_STATE = {}
BAREMO_STATE = {}
CITA_STATE = {}
VIEW_STATE = {}
BUSCAR_STATE = {}
IMPORTAR_STATE = {}
ORDENAR_STATE = {}
RUTA_FECHA_STATE = {}
AJUSTAR_RUTA_STATE = {}
WHATSAPP_TEL_STATE = {}

DATA_DIR = os.getenv("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "usuarios.db")
SUPABASE_DB_URL = os.getenv("SUPABASE_DB_URL") or os.getenv("DATABASE_URL")
if not SUPABASE_DB_URL:
    os.makedirs(DATA_DIR, exist_ok=True)


class PostgresConnection:
    def __init__(self, connection, pool=None):
        self.connection = connection
        self.pool = pool

    @staticmethod
    def _sql(query):
        return query.replace("?", "%s")

    def execute(self, query, parameters=()):
        return self.connection.execute(self._sql(query), parameters)

    def executemany(self, query, parameters):
        return self.connection.cursor().executemany(self._sql(query), parameters)

    def commit(self):
        self.connection.commit()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if self.pool is None:
            return self.connection.__exit__(exc_type, exc_value, traceback)
        try:
            if exc_type:
                self.connection.rollback()
            else:
                self.connection.commit()
        finally:
            self.pool.putconn(self.connection)
        return None


_PG_POOL = None
_PG_POOL_LOCK = threading.Lock()


def _pg_pool():
    global _PG_POOL
    with _PG_POOL_LOCK:
        if _PG_POOL is None:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            _PG_POOL = ConnectionPool(
                SUPABASE_DB_URL,
                min_size=1,
                max_size=8,
                timeout=15,
                # prepare_threshold=None: compatible con el pooler de Supabase
                kwargs={"row_factory": dict_row, "connect_timeout": 10, "prepare_threshold": None},
                check=ConnectionPool.check_connection,
                open=True,
            )
    return _PG_POOL


def get_db():
    if SUPABASE_DB_URL:
        pool = _pg_pool()
        return PostgresConnection(pool.getconn(), pool)

    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def parse_datetime(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(value), fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return datetime.now()


def calcular_fecha_caducidad(fecha_estado):
    fecha = fecha_estado.date() + timedelta(days=3)
    while fecha.weekday() >= 5:
        fecha += timedelta(days=1)
    return fecha


def extraer_fecha_caducidad(texto):
    fechas = re.findall(r"\b\d{2}/\d{2}/\d{4}\b", texto or "")
    if not fechas:
        return None
    try:
        return max(datetime.strptime(f, "%d/%m/%Y").date() for f in fechas)
    except ValueError:
        return None


def siguiente_estado_automatico(estado):
    return "318" if estado in ("348", "320") else estado


def revisar_caducados_hoy():
    """Cambia a 348 los servicios cuya fecha de caducidad es hoy o ya vencida.
    Solo se ejecuta una vez al día, antes de las 23:00.
    """
    try:
        servicios = homeserve.obtener_curso()
    except Exception as exc:
        logger.error(f"Error al leer servicios para revisión de caducidad: {exc}")
        return {"cambiados": 0, "saltados": 0, "errores": 0, "total": 0}

    if not servicios:
        return {"cambiados": 0, "saltados": 0, "errores": 0, "total": 0}

    hoy = datetime.now().date()
    cambiados = 0
    saltados = 0
    errores = 0

    for sid, texto in servicios.items():
        fecha_web = extraer_fecha_caducidad(texto)
        if not fecha_web or fecha_web > hoy:
            saltados += 1
            continue

        try:
            estado_actual = homeserve._estado_actual_servicio(sid)
        except Exception:
            estado_actual = None

        if estado_actual == "348":
            saltados += 1
            continue

        ok, _ = homeserve.cambiar_estado(sid, "348")
        if ok:
            cambiados += 1
        else:
            errores += 1

    return {
        "cambiados": cambiados,
        "saltados": saltados,
        "errores": errores,
        "total": len(servicios),
    }


def parsear_servicios_texto(texto):
    if texto is None:
        return {}

    text = str(texto).replace("\r", " ").replace("\u00a0", " ")
    servicios = {}

    if "<a" in text or "<td" in text:
        soup = BeautifulSoup(text, "html.parser")
        for link in soup.find_all("a", href=True):
            href = link.get("href", "")
            if "ver_servicioencurso" not in href or "Servicio=" not in href:
                continue

            match_sid = re.search(r"Servicio=(\d{7,8})", href)
            if not match_sid:
                continue

            sid = match_sid.group(1)
            if sid in servicios:
                continue

            row = link.find_parent("tr")
            if row:
                cols = row.find_all("td")
                if len(cols) >= 3:
                    profesion = cols[1].get_text(" ", strip=True)
                    direccion_cruda = cols[2].get_text(" ", strip=True)
                    row_text = f"{profesion} {direccion_cruda}"
                elif len(cols) >= 2:
                    row_text = cols[1].get_text(" ", strip=True)
                else:
                    row_text = row.get_text(" ", strip=True).replace(sid, "", 1)
            else:
                fragmentos = []
                for elemento in link.next_elements:
                    if getattr(elemento, "name", None) == "a":
                        break
                    if isinstance(elemento, str):
                        fragmentos.append(str(elemento))
                row_text = " ".join(fragmentos)

            row_text = re.sub(r"\s+", " ", row_text).strip(" -:|/")
            direccion = limpiar_direccion_importada(row_text)
            if not direccion:
                direccion = extraer_direccion_servicio(row_text)
            if not direccion and row_text and not re.search(r"\d{2}/\d{2}/\d{4}", row_text):
                direccion = row_text
            if direccion:
                servicios[sid] = direccion

        return servicios

    patrón_pipe = re.compile(
        r"(?<!\d)(\d{7,8})\s*\|\s*(.*?)"
        r"(?=(?:\s+\d{7,8}\s*\|)|$)",
        flags=re.DOTALL,
    )
    for match in patrón_pipe.finditer(text):
        sid = match.group(1)
        if sid in servicios:
            continue
        bloque = re.sub(r"\s+", " ", match.group(2)).strip()
        direccion = limpiar_direccion_importada(bloque)
        if not direccion:
            direccion = extraer_direccion_servicio(bloque)
        if direccion:
            servicios[sid] = direccion

    return servicios


def ordenar_ruta_servicios(items):
    """Devuelve los servicios ordenados por zona y horario para una ruta del día."""
    prioridad = {
        "paterna": 0,
        "meliana": 1,
        "rafelbunyol": 2,
        "pobla de farnals": 3,
        "valencia": 4,
    }

    def score(item):
        sid, texto = item
        texto_norm = normalizar_texto(str(texto or ""))
        direccion = extraer_direccion_servicio(texto) or texto_norm
        direccion_norm = normalizar_texto(direccion)
        prior = 99
        for nombre, value in prioridad.items():
            if nombre in texto_norm or nombre in direccion_norm:
                prior = value
                break
        return (prior, direccion_norm, sid)

    return sorted(items, key=score)


def limpiar_direccion(direccion):
    if not direccion:
        return ""
    texto = re.sub(r"\s+", " ", str(direccion)).strip()
    texto = re.sub(r"^(?:\d{6,8}\s+)+", "", texto)
    texto = re.sub(r"^(?:\d{1,2}:\d{2}\s+)+", "", texto)
    texto = re.sub(r"^(?:[A-ZÁÉÍÓÚÑa-záéíóúñ]+(?:\s+[A-ZÁÉÍÓÚÑa-záéíóúñ]+)*)\s*\(\d{5}\)\s+", "", texto, flags=re.IGNORECASE)
    texto = re.sub(r"\s+VALENCIA\s*\(\d{5}\)\s*$", "", texto, flags=re.IGNORECASE)
    texto = re.sub(r"^(?:[A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\s]*?\d{2}/\d{2}/\d{4}\s+)", "", texto, flags=re.IGNORECASE)
    texto = texto.strip(" ,;:.-/")
    return texto


def extraer_localidad_servicio(texto):
    if not texto:
        return ""
    txt = re.sub(r"\s+", " ", str(texto).replace("\u00a0", " ")).strip()
    patron = r"\b([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\s,'-]{1,40}?)\s*\((\d{5})\)"
    coincidencias = list(re.finditer(patron, txt))
    if not coincidencias:
        return ""
    coincidencia = coincidencias[-1]
    localidad = re.sub(r"\s+", " ", coincidencia.group(1)).strip(" ,'-")
    return f"{localidad} ({coincidencia.group(2)})" if localidad else ""


def extraer_direccion_servicio(texto):
    if not texto:
        return ""

    txt = str(texto).replace("\r", " ").replace("\n", " ").replace("\u00a0", " ")
    txt = re.sub(r"\s+", " ", txt).strip()
    if not txt or not re.search(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]", txt):
        return ""

    txt = re.sub(r"^\d{7,8}\s*(?:\|\s*)?", "", txt)
    txt = re.sub(r"^(?:manitas\s+fontanero|fontanero|manitas)\s*", "", txt, flags=re.IGNORECASE)

    if re.fullmatch(r"(?:Libre\s+Para\s+el\s+\d{2}/\d{2}/\d{2,4}\s+De\s+\d{2}:\d{2}\s+a\s+\d{2}:\d{2}(?:\s+VALENCIA\s*\(\d{5}\))?|\d{2}/\d{2}/\d{4}\s+\d{2}/\d{2}/\d{4}\s+de\s+\d{2}:\d{2}\s+a\s+\d{2}:\d{2}(?:\s+VALENCIA\s*\(\d{5}\))?|\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2}\s*a\s*\d{2}:\d{2}(?:\s+VALENCIA\s*\(\d{5}\))?)", txt, flags=re.IGNORECASE):
        if not re.search(r"(?i)\b(?:avenida|avda|avd|avinguda|carrer|carrera|cra|carretera|ctra|ctr|c\s*/\s*cl|calle|cl|cr|paseo|plaza|travessia|travesia|ronda|urb|urbanizacion|cami|pza|rua)\b", txt):
            return ""

    palabras_clave = [
        "AVENIDA", "AVDA", "AVD", "AVINGUDA", "CARRER", "CARRERA", "CRA", "CARRETERA",
        "CTRA", "CTR", "C/CL", "C/ CL", "C / CL", "CALLE", "CAL", "CL", "CR", "PASEO", "PLAZA",
        "TRAVESIA", "TRAVESSIA", "RONDA", "URB", "URBANIZACION", "CAMI", "PZA", "RUA"
    ]

    pos = None
    for kw in palabras_clave:
        pattern = r"(?i)(?<![A-Za-zÁÉÍÓÚÑáéíóúñ])" + re.escape(kw).replace(r"\ ", r"\s*") + r"(?![A-Za-zÁÉÍÓÚÑáéíóúñ])"
        match = re.search(pattern, txt)
        if match:
            pos = match.start() if pos is None else min(pos, match.start())

    if pos is None:
        patrones = [
            r"(?i)\b(?:av(?:inguda)?|avd|avenida|carrer(?:a)?|cra|carretera|ctra|c\s*/\s*cl|calle|cami|paseo|plaza|ronda|trav(?:ess)?ia|pza)\b",
            r"(?i)\bc\s*/\s*cl\b",
            r"(?i)\bc\s+\w+"
        ]
        for pattern in patrones:
            match = re.search(pattern, txt)
            if match:
                pos = match.start() if pos is None else min(pos, match.start())

    if pos is None:
        localidad_match = re.search(
            r"\b[A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\s,'-]{1,40}?\s*\(\d{5}\)\s*",
            txt,
        )
        pos = localidad_match.end() if localidad_match else 0

    base = txt[pos:]

    base = re.sub(r"(?i)^cal\s+calle\b", "Calle", base)
    base = re.sub(
        r"\s+(?:en\s+espera\s+de\s+profesional|por\s+confirmacion\s+del\s+siniestro|"
        r"por\s+pendiente\s+de\s+citar\s+al\s+cliente|atasco|averia|avería|rotura|"
        r"cambio|reparacion|reparación|sustitucion|sustitución|fuga|informo|"
        r"texto\s+manual|asegurada\s+indica|se\s+necesita|necesita)\b.*$",
        "",
        base,
        flags=re.IGNORECASE,
    )
    base = re.sub(r"\s+\d{2}/\d{2}/\d{4}\s+(?:\d{2}/\d{2}/\d{4}\s+)?(?:de\s+\d{2}:\d{2}\s+a\s+\d{2}:\d{2})?.*$", "", base, flags=re.IGNORECASE)
    base = re.sub(r"\s+\d{2}:\d{2}\s*a\s*\d{2}:\d{2}.*$", "", base, flags=re.IGNORECASE)
    base = re.sub(r"\s+\d{2}/\d{2}/\d{4}.*$", "", base)
    base = re.sub(r"\s+\d{2}:\d{2}\s*\d{2}:\d{2}.*$", "", base)
    base = re.sub(r"^(?:\d{1,2}:\d{2}\s+)+", "", base)
    base = re.sub(r"^(?:[A-ZÁÉÍÓÚÑa-záéíóúñ]+(?:\s+[A-ZÁÉÍÓÚÑa-záéíóúñ]+)*)\s*\(\d{5}\)\s+", "", base, flags=re.IGNORECASE)
    base = re.sub(r"\s+VALENCIA\s*\(\d{5}\)\s*$", "", base, flags=re.IGNORECASE)
    base = re.sub(r"\s+(?:MELIANA|PATERNA|RAFELBUNYOL|VALENCIA|ALBALAT\s+DELS\s+SORELLS|MASAMAGRELL|POBLA\s+DE\s+FARNALS)\s*[-,]?(?:\(?\d{5}\)?)?\s*$", "", base, flags=re.IGNORECASE)
    base = re.sub(r"\s+\d{5}-[A-ZÁÉÍÓÚÑ\s\-]+$", "", base, flags=re.IGNORECASE)
    base = re.sub(r"\s+\(\d{5}\)\s*$", "", base)

    direccion = limpiar_direccion(base)
    es_via_con_nombre = bool(
        re.match(
            r"(?i)^(?:avenida|avda|avd|avinguda|carrer|carrera|cra|carretera|ctra|ctr|"
            r"c\s*/\s*cl|calle|cal|cl|cr|paseo|plaza|travessia|travesia|ronda|urb|"
            r"urbanizacion|cami|pza|rua)\b",
            direccion,
        )
    )
    localidad = extraer_localidad_servicio(txt)
    if direccion and (re.search(r"\d", direccion) or es_via_con_nombre or localidad):
        return direccion

    if re.search(r"\d", txt):
        candidato = limpiar_direccion(txt)
        if candidato and re.search(r"\d", candidato) and not re.fullmatch(r".*\d{2}/\d{2}/\d{4}.*", candidato, flags=re.IGNORECASE):
            return candidato
    return ""


def resumen_servicio_alerta(texto, sid=None):
    direccion = extraer_direccion_servicio(texto)
    localidad = extraer_localidad_servicio(texto)
    if direccion and localidad:
        direccion = f"{direccion}, {localidad}"
    texto_limpio = re.sub(r"\s+", " ", str(texto or "")).strip()
    if len(texto_limpio) > 300:
        texto_limpio = texto_limpio[:297] + "..."

    if not sid:
        match_sid = re.search(r"\b\d{7,8}\b", texto_limpio)
        sid = match_sid.group(0) if match_sid else ""
    identificador = f"\n🔢 <b>Servicio:</b> {sid}" if sid else ""
    if direccion:
        return f"🆕 <b>Nuevo servicio</b>{identificador}\n📍 <b>Dirección:</b> {direccion}\n📝 <b>Comentario:</b> {texto_limpio}"

    return f"🆕 <b>Nuevo servicio</b>{identificador}\n📝 <b>Comentario:</b> {texto_limpio}"


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS usuarios (
                chat_id TEXT PRIMARY KEY
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS seguimiento (
                sid TEXT PRIMARY KEY,
                estado TEXT,
                fecha_cambio TIMESTAMP,
                ultimo_aviso TIMESTAMP,
                fecha_caducidad TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS geocache (
                direccion TEXT PRIMARY KEY,
                lat DOUBLE PRECISION,
                lon DOUBLE PRECISION
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ruta_diaria (
                chat_id TEXT,
                sid TEXT,
                fecha TEXT,
                direccion TEXT,
                orden INTEGER,
                completado INTEGER DEFAULT 0,
                PRIMARY KEY (chat_id, sid, fecha)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS servicios_spam (
                sid TEXT PRIMARY KEY,
                fecha TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS servicios_autoaceptar (
                sid TEXT PRIMARY KEY,
                fecha TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS archivos (
                nombre TEXT PRIMARY KEY,
                contenido BYTEA NOT NULL,
                actualizado TIMESTAMP NOT NULL
            )
        """)
        if SUPABASE_DB_URL:
            conn.execute(
                "ALTER TABLE seguimiento ADD COLUMN IF NOT EXISTS fecha_caducidad TIMESTAMP"
            )
        else:
            columnas = [r[1] for r in conn.execute("PRAGMA table_info(seguimiento)").fetchall()]
            if "fecha_caducidad" not in columnas:
                conn.execute("ALTER TABLE seguimiento ADD COLUMN fecha_caducidad TIMESTAMP")
        conn.commit()


def bloquear_servicio_spam(sid, fecha=None):
    fecha = fecha or datetime.now().date().isoformat()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO servicios_spam (sid, fecha) VALUES (?, ?) "
            "ON CONFLICT(sid) DO UPDATE SET fecha=excluded.fecha",
            (str(sid), fecha),
        )
        conn.commit()


def servicio_en_spam(sid, fecha=None):
    fecha = fecha or datetime.now().date().isoformat()
    with get_db() as conn:
        return conn.execute(
            "SELECT 1 FROM servicios_spam WHERE sid=? AND fecha=?",
            (str(sid), fecha),
        ).fetchone() is not None


def limpiar_spam_caducado(fecha=None):
    fecha = fecha or datetime.now().date().isoformat()
    with get_db() as conn:
        spam_cursor = conn.execute("DELETE FROM servicios_spam WHERE fecha < ?", (fecha,))
        conn.commit()
        return spam_cursor.rowcount


def programar_autoaceptar(sid, fecha=None):
    fecha = fecha or hoy_espana_iso()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO servicios_autoaceptar (sid, fecha) VALUES (?, ?) "
            "ON CONFLICT(sid) DO UPDATE SET fecha=excluded.fecha",
            (str(sid), fecha),
        )
        conn.commit()


def cancelar_autoaceptar(sid):
    PENDIENTES_AUTOACEPTAR.discard(str(sid))
    with get_db() as conn:
        cursor = conn.execute("DELETE FROM servicios_autoaceptar WHERE sid=?", (str(sid),))
        conn.commit()
        return cursor.rowcount > 0


def limpiar_autoaceptar_caducado(fecha=None):
    """Al cambiar el día (hora de España) se eliminan los servicios forzados de días anteriores."""
    fecha = fecha or hoy_espana_iso()
    with get_db() as conn:
        cursor = conn.execute("DELETE FROM servicios_autoaceptar WHERE fecha < ?", (fecha,))
        conn.commit()
        return cursor.rowcount


def cancelar_spam_servicio(sid):
    with get_db() as conn:
        cursor = conn.execute("DELETE FROM servicios_spam WHERE sid=?", (str(sid),))
        conn.commit()
        return cursor.rowcount > 0


def servicio_autoaceptar(sid, fecha=None):
    fecha = fecha or hoy_espana_iso()
    with get_db() as conn:
        return conn.execute(
            "SELECT 1 FROM servicios_autoaceptar WHERE sid=? AND fecha=?",
            (str(sid), fecha),
        ).fetchone() is not None


def guardar_ruta_diaria(chat_id, sid, direccion, fecha=None, orden=None):
    fecha = fecha or datetime.now().date().isoformat()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO ruta_diaria (chat_id, sid, fecha, direccion, orden, completado)
            VALUES (?, ?, ?, ?, ?, 0)
            ON CONFLICT(chat_id, sid, fecha) DO UPDATE SET
                direccion=excluded.direccion,
                orden=COALESCE(excluded.orden, ruta_diaria.orden),
                completado=COALESCE(ruta_diaria.completado, 0)
            """,
            (str(chat_id), str(sid), fecha, direccion, orden if orden is not None else 999)
        )
        conn.commit()


def obtener_ruta_diaria(chat_id, fecha=None):
    fecha = fecha or datetime.now().date().isoformat()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT sid, direccion, orden, completado FROM ruta_diaria WHERE chat_id=? AND fecha=? ORDER BY orden ASC, sid ASC",
            (str(chat_id), fecha),
        ).fetchall()
    return [dict(r) for r in rows]


def limpiar_ruta_dia(chat_id, fecha=None):
    fecha = fecha or datetime.now().date().isoformat()
    with get_db() as conn:
        cursor = conn.execute(
            "DELETE FROM ruta_diaria WHERE chat_id=? AND fecha=?",
            (str(chat_id), fecha),
        )
        conn.commit()
    return int(cursor.rowcount or 0)


def eliminar_servicio_ruta(chat_id, sid, fecha=None):
    fecha = fecha or datetime.now().date().isoformat()
    with get_db() as conn:
        cursor = conn.execute(
            "DELETE FROM ruta_diaria WHERE chat_id=? AND sid=? AND fecha=?",
            (str(chat_id), str(sid), fecha),
        )
        conn.commit()
    return cursor.rowcount


HORA_BASE_RUTA = 9  # "orden" 0 = 09:00
HORA_MINIMA_RUTA = 7
HORA_MAXIMA_RUTA = 21


def hora_de_fila(row):
    orden = row.get("orden")
    return HORA_BASE_RUTA + int(orden if orden is not None else 0)


def _guardar_horas(chat_id, fecha, horas):
    with get_db() as conn:
        for sid, hora in horas.items():
            conn.execute(
                "UPDATE ruta_diaria SET orden=? WHERE chat_id=? AND sid=? AND fecha=?",
                (hora - HORA_BASE_RUTA, str(chat_id), str(sid), fecha),
            )
        conn.commit()


def mover_orden_servicio(chat_id, sid, direccion, fecha=None):
    """"up" pone el servicio una hora más tarde y "down" una antes; si la hora está ocupada, se intercambian."""
    fecha = fecha or datetime.now().date().isoformat()
    horas = {str(r["sid"]): hora_de_fila(r) for r in obtener_ruta_diaria(chat_id, fecha) if not r.get("completado")}
    sid = str(sid)
    if sid not in horas:
        return False
    actual = horas[sid]
    nueva = actual + (1 if direccion == "up" else -1)
    if not HORA_MINIMA_RUTA <= nueva <= HORA_MAXIMA_RUTA:
        return False
    cambios = {sid: nueva}
    ocupante = next((s for s, h in horas.items() if h == nueva and s != sid), None)
    if ocupante:
        cambios[ocupante] = actual
    _guardar_horas(chat_id, fecha, cambios)
    return True


def fijar_hora_inicio(chat_id, hora, fecha=None):
    """Mueve toda la ruta pendiente para que el primer servicio empiece a la hora indicada."""
    fecha = fecha or datetime.now().date().isoformat()
    horas = {str(r["sid"]): hora_de_fila(r) for r in obtener_ruta_diaria(chat_id, fecha) if not r.get("completado")}
    if not horas:
        return False
    salto = hora - min(horas.values())
    _guardar_horas(chat_id, fecha, {s: h + salto for s, h in horas.items()})
    return True


def formatear_fecha_ruta(fecha=None):
    if fecha is None:
        fecha = datetime.now().date()
    if isinstance(fecha, str):
        fecha = parsear_fecha_ruta(fecha)
    if fecha is None:
        return "hoy"
    return fecha.strftime("%d/%b").lower()


def etiqueta_fecha_ruta(fecha=None):
    if fecha is None:
        fecha = datetime.now().date()
    if isinstance(fecha, str):
        fecha = parsear_fecha_ruta(fecha)
    hoy = datetime.now().date()
    if fecha == hoy:
        return "Hoy"
    return formatear_fecha_ruta(fecha)


def parsear_fecha_ruta(texto):
    valor = (texto or "").strip()
    if not valor:
        return datetime.now().date() + timedelta(days=1)

    clave = valor.lower()
    if clave in {"hoy", "today", "actual", "current"}:
        return datetime.now().date()
    if clave in {"mañana", "dia siguiente", "día siguiente", "siguiente", "next"}:
        return datetime.now().date() + timedelta(days=1)

    if re.fullmatch(r"\d{1,2}/\d{1,2}", valor):
        try:
            return datetime.strptime(f"{valor}/{datetime.now().year}", "%d/%m/%Y").date()
        except ValueError:
            return datetime.now().date() + timedelta(days=1)

    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d/%m", "%d-%m"):
        try:
            return datetime.strptime(valor, fmt).date()
        except ValueError:
            continue

    return datetime.now().date() + timedelta(days=1)


def mover_ruta_fecha(chat_id, fecha_origen, fecha_destino):
    origen = fecha_origen or datetime.now().date().isoformat()
    destino = fecha_destino or origen
    if origen == destino:
        return 0

    rows = obtener_ruta_diaria(chat_id, origen)
    if not rows:
        return 0

    with get_db() as conn:
        conn.execute("DELETE FROM ruta_diaria WHERE chat_id=? AND fecha=?", (str(chat_id), destino))
        for row in rows:
            conn.execute(
                "INSERT INTO ruta_diaria (chat_id, sid, fecha, direccion, orden, completado) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(chat_id, sid, fecha) DO UPDATE SET direccion=excluded.direccion, orden=excluded.orden, completado=excluded.completado",
                (str(chat_id), str(row["sid"]), destino, row["direccion"], row["orden"], row.get("completado", 0)),
            )
        conn.commit()
    return len(rows)


def actualizar_fecha_ruta_estado(chat_id, fecha_destino, fecha_origen=None):
    fecha_origen = fecha_origen or RUTA_FECHA_STATE.get(chat_id, datetime.now().date().isoformat())
    fecha_destino = fecha_destino.isoformat() if hasattr(fecha_destino, "isoformat") else str(fecha_destino)

    if fecha_origen == fecha_destino:
        RUTA_FECHA_STATE[chat_id] = fecha_destino
        return {"updated": True, "same_date": True, "moved": 0}

    moved = mover_ruta_fecha(chat_id, fecha_origen, fecha_destino)
    if moved:
        RUTA_FECHA_STATE[chat_id] = fecha_destino
        return {"updated": True, "same_date": False, "moved": moved}

    return {"updated": False, "same_date": False, "moved": 0}


def activar_ruta_diaria(chat_id, sid, fecha=None):
    fecha = fecha or datetime.now().date().isoformat()
    with get_db() as conn:
        conn.execute(
            "UPDATE ruta_diaria SET completado = 0 WHERE chat_id=? AND sid=? AND fecha=?",
            (str(chat_id), str(sid), fecha),
        )
        conn.commit()


def completar_ruta_diaria(chat_id, sid, fecha=None):
    fecha = fecha or datetime.now().date().isoformat()
    with get_db() as conn:
        conn.execute(
            "UPDATE ruta_diaria SET completado = 1 WHERE chat_id=? AND sid=? AND fecha=?",
            (str(chat_id), str(sid), fecha),
        )
        conn.commit()


def es_servicio_bloqueado(texto):
    if texto is None:
        return False
    normalizado = normalizar_texto(str(texto)).lower()
    tokens = [
        "candado",
        "bloqueado",
        "servicio bloqueado",
        "en tratamiento por homeserve",
        "tratamiento por homeserve",
    ]
    return any(token in normalizado for token in tokens)


def exportar_ruta_dia(chat_id, fecha=None, refrescar=True):
    fecha = fecha or datetime.now().date().isoformat()

    if refrescar:
        servicios_limpios = homeserve.obtener_curso()
    else:
        r = homeserve.session.get(SERVICIOS_CURSO_URL, timeout=10)
        r.encoding = "latin-1"
        servicios_limpios = parsear_servicios_texto(r.text) or {}
    
    rutas = []
    for sid, texto in servicios_limpios.items():
        bloque = re.sub(r"\s+", " ", str(texto or "")).strip()
        if bloque:
            rutas.append((sid, bloque))
            
    rutas_ordenadas = ordenar_ruta_servicios(rutas)
    
    with get_db() as conn:
        conn.execute("DELETE FROM ruta_diaria WHERE chat_id=? AND fecha=?", (str(chat_id), fecha))
        conn.commit()
        
    for idx, (sid, direccion) in enumerate(rutas_ordenadas):
        guardar_ruta_diaria(chat_id, sid, direccion, fecha=fecha, orden=idx)
        
    rows = obtener_ruta_diaria(chat_id, fecha)

    rows = sorted(rows, key=lambda r: (hora_de_fila(r), str(r.get("sid", ""))))
    lines = []
    for row in rows:
        direccion = limpiar_direccion_importada(row.get("direccion", ""))
        sid = str(row.get("sid", "") or "").strip()
        if not direccion:
            continue
        if sid and sid.upper().startswith("RUTA_"):
            lines.append(direccion)
        elif sid:
            lines.append(f"{sid}|{direccion}")
        else:
            lines.append(direccion)
    return "\n".join(lines)


def limpiar_direccion_importada(texto):
    if texto is None:
        return ""

    texto = str(texto).strip()
    if not texto:
        return ""

    texto = re.sub(r"^\s*\*+\s*", "", texto)
    texto = re.sub(r"^\d{1,2}:\d{2}\s*[-–]\s*", "", texto)
    texto = re.sub(r"^\s*\d{7,8}\s*(?:[-–—:|]\s*)?", "", texto)
    texto = texto.split("|")[-1].strip() if "|" in texto else texto
    texto = re.sub(r"^(?:\d{7,8}\s+)+", "", texto)
    texto = re.sub(r"^(?:manitas\s+fontanero|fontanero|manitas)\s*", "", texto, flags=re.IGNORECASE)
    texto = re.sub(r"(?i)\b(?:en espera de (?:cliente|profesional)|por indicaciones|por confirmacion del siniestro|siniestro)\b.*$", "", texto)
    texto = re.sub(r"\s+de\s+\d{2}:\d{2}\s+a\s+\d{2}:\d{2}.*$", "", texto, flags=re.IGNORECASE)
    texto = re.sub(r"\s+\d{2}/\d{2}/\d{4}\s+\d{2}/\d{2}/\d{4}.*$", "", texto)
    texto = re.sub(r"\s+\d{2}/\d{2}/\d{4}.*$", "", texto)
    texto = re.sub(r"\s+\d{2}:\d{2}\s*[-–]?\s*\d{2}:\d{2}.*$", "", texto)
    texto = texto.strip(" \t\n\r-–—.,;:")
    texto = re.sub(r"\s+", " ", texto)

    if re.fullmatch(r"\d{2}/\d{2}/\d{4}", texto):
        return ""
    if re.fullmatch(r"\d{8,}", texto):
        return ""
    if not re.search(r"[A-Za-zÁÉÍÓÚáéíóúÑñ]", texto):
        return ""
    if re.search(r"\b(?:de|del|por|para|en)\b\s+\d{2}:\d{2}\s+a\s+\d{2}:\d{2}", texto, flags=re.IGNORECASE):
        return ""
    return texto


def importar_ruta_desde_texto(chat_id, texto, fecha=None):
    texto = texto or ""
    fecha = fecha or datetime.now().date().isoformat()

    entradas = []
    patrón = re.compile(r"(?<!\d)(\d{7,8})\s*(?:\|\s*|[-–—:]\s*)(.*?)(?=(?:\s*(?:\d{7,8}\s*(?:\||[-–—:]))|$))", flags=re.DOTALL)
    for match in patrón.finditer(texto):
        sid = match.group(1).strip()
        direccion = match.group(2).strip()
        if sid and direccion:
            entradas.append((sid, direccion))

    if not entradas:
        lineas = [line.strip() for line in texto.splitlines() if line.strip()]
        for idx, linea in enumerate(lineas):
            sid = f"RUTA_{idx + 1:03d}"
            direccion = linea
            match = re.match(r"^\s*(\d{7,8})(?:\s*[|\-–—:]\s*|\s+)(.+?)\s*$", linea)
            if match:
                sid, direccion = match.group(1), match.group(2).strip()
            elif "|" in linea:
                partes = [p.strip() for p in linea.split("|", 1)]
                if len(partes) == 2 and partes[1]:
                    sid, direccion = partes[0] or sid, partes[1]
            elif "\t" in linea:
                partes = [p.strip() for p in linea.split("\t", 1)]
                if len(partes) == 2 and partes[1]:
                    sid, direccion = partes[0] or sid, partes[1]
            entradas.append((sid, direccion))

    if not entradas:
        return 0

    with get_db() as conn:
        conn.execute("DELETE FROM ruta_diaria WHERE chat_id=? AND fecha=?", (str(chat_id), fecha))
        conn.commit()

    count = 0
    for idx, (sid, direccion) in enumerate(entradas):
        direccion = limpiar_direccion_importada(direccion)
        if not direccion:
            continue
        guardar_ruta_diaria(chat_id, sid, direccion, fecha=fecha, orden=idx)
        count += 1

    return count


# =========================================================
# ORDENAR RUTA (geolocaliza, ordena por carretera y la deja guardada, lista como si la importaras)
# =========================================================
RUTA_PARADAS_POR_ENLACE = 10  # paradas por enlace de Google Maps (9 intermedias + destino)
ORDENANDO_RUTA = set()
GEOCACHE = {}  # dirección -> coordenadas, para no volver a geolocalizar lo ya visto


def ordenar_por_duracion(duraciones, cantidad):
    """Orden óptimo de visita (índices 0..cantidad-1) a partir de la matriz de tiempos; el punto 0 es la salida."""
    if cantidad <= 1:
        return list(range(cantidad))

    from ortools.constraint_solver import pywrapcp, routing_enums_pb2

    matrix = [[int(val * 1000) if val is not None else 99999999 for val in fila] for fila in duraciones]

    manager = pywrapcp.RoutingIndexManager(len(matrix), 1, 0)
    routing = pywrapcp.RoutingModel(manager)

    def distance_callback(from_index, to_index):
        return matrix[manager.IndexToNode(from_index)][manager.IndexToNode(to_index)]

    transit_callback_index = routing.RegisterTransitCallback(distance_callback)
    routing.SetArcCostEvaluatorOfAllVehicles(transit_callback_index)

    search_parameters = pywrapcp.DefaultRoutingSearchParameters()
    search_parameters.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.SAVINGS

    solution = routing.SolveWithParameters(search_parameters)
    if not solution:
        return list(range(cantidad))

    index = routing.Start(0)
    orden = []
    while not routing.IsEnd(index):
        nodo = manager.IndexToNode(index)
        if nodo != 0:
            orden.append(nodo - 1)
        index = solution.Value(routing.NextVar(index))

    if len(orden) > 1:
        # el circuito se puede recorrer en los dos sentidos: se empieza por el extremo más cercano a la salida
        primera = duraciones[0][orden[0] + 1] or 0
        ultima = duraciones[0][orden[-1] + 1] or 0
        if primera > ultima:
            orden.reverse()

    return orden


def enlaces_google_maps(origen, paradas):
    """Enlaces de Google Maps por tramos (cada enlace admite pocas paradas); cada tramo sale donde acaba el anterior."""
    enlaces = []
    inicio = origen
    for i in range(0, len(paradas), RUTA_PARADAS_POR_ENLACE):
        tramo = paradas[i:i + RUTA_PARADAS_POR_ENLACE]
        url = f"https://www.google.com/maps/dir/?api=1&origin={quote_plus(inicio)}&destination={quote_plus(tramo[-1])}"
        if len(tramo) > 1:
            url += "&waypoints=" + "|".join(quote_plus(p) for p in tramo[:-1])
        enlaces.append(url)
        inicio = tramo[-1]
    return enlaces


GEO_LOCK = threading.Lock()
GEO_FALLOS = {}  # dirección no encontrada -> cuándo; no se repite la búsqueda en 1 hora


def separar_lineas(texto):
    # como en Importar: una por línea, o varias "ID|dirección" seguidas en la misma línea
    return [l.strip() for l in re.split(r"[\r\n]+|\s+(?=\d{7,8}\s*\|)", str(texto or "")) if l.strip()]


def leer_geo(clave):
    if clave not in GEOCACHE:
        try:
            with get_db() as conn:
                fila = conn.execute("SELECT lat, lon FROM geocache WHERE direccion=?", (clave,)).fetchone()
            if fila:
                GEOCACHE[clave] = {"lat": float(fila["lat"]), "lon": float(fila["lon"])}
        except Exception as exc:
            logger.warning("No se pudo leer la dirección guardada: %s", exc)
    return GEOCACHE.get(clave)


def guardar_geo(clave, geo):
    GEOCACHE[clave] = geo
    try:
        with get_db() as conn:
            conn.execute("INSERT INTO geocache (direccion, lat, lon) VALUES (?, ?, ?) ON CONFLICT(direccion) DO NOTHING",
                         (clave, geo["lat"], geo["lon"]))
            conn.commit()
    except Exception as exc:
        logger.warning("No se pudo guardar la dirección: %s", exc)


def localizar_linea(linea):
    """Devuelve (registro, coordenadas o None) para una línea "ID|dirección"."""
    from route_core import geocodificar_orden, limpiar_orden

    reg = {"calle": linea, "municipio": ""}
    geo = None
    try:
        # mismos separadores que Importar; para localizar se quita el número, la línea se devuelve intacta
        reg = limpiar_orden(re.sub(r"^(\d{7,8})(?:\s*[|\-–—:]\s*|\s+)", r"\1|", linea))
        clave = reg["direccion_busqueda"]
        with GEO_LOCK:  # así no se busca dos veces a la vez la misma dirección
            geo = leer_geo(clave)
            if geo is None and time.monotonic() - GEO_FALLOS.get(clave, -3600) >= 3600:
                geo, _ = geocodificar_orden(reg, pause=True)
                if geo:
                    guardar_geo(clave, geo)
                else:
                    GEO_FALLOS[clave] = time.monotonic()
        reg.update(geo or {})
    except Exception as exc:
        logger.warning("Ordenar ruta: no se pudo procesar %s: %s", linea, exc)
        geo = None
    return reg, geo


def preparar_direcciones(texto):
    """Localiza en segundo plano lo exportado, para que Ordenar ruta lo tenga ya listo."""
    lineas = separar_lineas(texto)

    def preparar():
        for linea in lineas:
            localizar_linea(linea)
            time.sleep(0.05)  # deja pasar a una ordenación que esté esperando

    threading.Thread(target=preparar, daemon=True).start()


def ordenar_lista_texto(texto, progreso=None):
    """Ordena por carretera las líneas pegadas ("ID|dirección") y las devuelve tal cual, sin guardar nada.

    Las que no se pueden localizar van al final y se avisan. Devuelve None si no hay líneas.
    """
    lineas = separar_lineas(texto)
    if not lineas:
        return None

    from route_core import LAT_SALIDA, LON_SALIDA, PUNTO_SALIDA, matriz_carretara

    localizados, no_localizados = [], []
    for n, linea in enumerate(lineas, start=1):
        reg, geo = localizar_linea(linea)
        reg["linea"] = linea
        (localizados if geo else no_localizados).append(reg)
        if progreso:
            progreso(n, len(lineas))

    if not localizados:
        raise RuntimeError("no se pudo localizar ninguna de las direcciones")

    coords = [(LAT_SALIDA, LON_SALIDA)] + [(x["lat"], x["lon"]) for x in localizados]
    distancias, duraciones = matriz_carretara(coords)
    orden_idx = ordenar_por_duracion(duraciones, len(localizados))
    ruta = [localizados[i] for i in orden_idx]

    previos = [0] + [i + 1 for i in orden_idx[:-1]]
    km = sum((distancias[a][i + 1] or 0) for a, i in zip(previos, orden_idx)) / 1000
    minutos = sum((duraciones[a][i + 1] or 0) for a, i in zip(previos, orden_idx)) / 60

    paradas_mapa = [f"{p.get('calle', '')}, {p.get('municipio', '')}" for p in ruta]
    return {
        "lineas": [r["linea"] for r in ruta + no_localizados],
        "no_localizados": [r["linea"] for r in no_localizados],
        "km": km,
        "minutos": minutos,
        "enlaces": enlaces_google_maps(PUNTO_SALIDA, paradas_mapa),
    }


def ordenar_ruta_y_avisar(chat, msg_id, texto):
    """Se ejecuta en segundo plano (localizar direcciones tarda) y avisa por Telegram al terminar."""
    volver = {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]}
    try:
        ultimo = [time.monotonic()]

        def progreso(n, total):
            if time.monotonic() - ultimo[0] >= 3:  # sin saturar a Telegram
                ultimo[0] = time.monotonic()
                tg_edit(chat, msg_id, f"⏳ <b>Ordenando la ruta…</b>\nDirección {n} de {total}")

        res = ordenar_lista_texto(texto, progreso)
        if not res:
            tg_edit(chat, msg_id, "❌ No he recibido ninguna dirección.", volver)
            return
        aviso = ""
        if res["no_localizados"]:
            aviso = "\n⚠️ Sin localizar (van al final):\n" + "\n".join(
                f"• {esc_html(l[:80])}" for l in res["no_localizados"][:10]) + "\n"
        botones_ruta = []
        for n, url in enumerate(res["enlaces"], start=1):
            etiqueta = "🗺️ Google Maps" if len(res["enlaces"]) == 1 else f"🗺️ Google Maps (tramo {n})"
            botones_ruta.append([{"text": etiqueta, "url": url}])
        botones_ruta.append([{"text": "📥 Importar", "callback_data": "IMPORTAR_RUTA"}])
        botones_ruta.extend(volver["inline_keyboard"])
        lista = esc_html("\n".join(res["lineas"]))
        cabecera = (f"🧭 <b>Ruta ordenada</b>\n📦 {len(res['lineas'])} servicios · 🚗 {res['km']:.1f} km · "
                    f"⏱️ {int(res['minutos'])} min\n{aviso}\n👇 Toca el bloque para copiarlo y pégalo en Importar:\n")
        tg_edit(chat, msg_id, f"{cabecera}<pre>{lista}</pre>", {"inline_keyboard": botones_ruta})
    except Exception as exc:
        logger.error("Error al ordenar la ruta: %s", exc)
        tg_edit(chat, msg_id, f"❌ No se pudo ordenar la ruta: {esc_html(str(exc))}", volver)
    finally:
        ORDENANDO_RUTA.discard(chat)


def vista_ruta(chat, titulo="🧭 <b>Ruta del día</b>"):
    """Texto y botones de la Ruta del día (un único sitio para todas las acciones)."""
    fecha = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
    rows = [r for r in obtener_ruta_diaria(chat, fecha) if not r.get("completado")]
    volver = [{"text": "⬅️ Volver", "callback_data": "BACK_MENU"}]
    if not rows:
        texto = (f"{titulo}\n\n1️⃣ <b>Exportar</b>: saca los servicios de la web\n"
                 "2️⃣ <b>Ordenar ruta</b>: pega la lista y te la devuelvo ordenada\n"
                 "3️⃣ <b>Importar</b>: pega la lista ordenada")
        return texto, {"inline_keyboard": [
            [{"text": "📤 Exportar", "callback_data": "EXPORTAR_RUTA"}, {"text": "📥 Importar", "callback_data": "IMPORTAR_RUTA"}],
            [{"text": "🧭 Ordenar ruta", "callback_data": "ORDENAR_RUTA"}],
            volver,
        ]}

    precargar_citas([r["sid"] for r in rows])
    filas = []
    for row in rows:
        sid = str(row["sid"])
        filas.append([
            {"text": f"📞 {hora_de_fila(row):02d}:00", "callback_data": f"RUTA_CITAR_{sid}"},
            {"text": "⬆️", "callback_data": f"RUTA_UP_{sid}"},
            {"text": "⬇️", "callback_data": f"RUTA_DOWN_{sid}"},
            {"text": "✅", "callback_data": f"RUTA_CHECK_{sid}"},
            {"text": "❌", "callback_data": f"RUTA_DELSERV_{sid}"},
        ])
    filas.append([{"text": "🕘 Hora de inicio", "callback_data": "RUTA_INICIO"}])
    filas.append([{"text": "📅 Ajustar fecha", "callback_data": "AJUSTAR_RUTA"},
                  {"text": "🧹 Limpiar ruta", "callback_data": "LIMPIAR_RUTA"}])
    filas.append(volver)
    texto = f"{titulo}\n<i>📞 citar · ⬆️ +1h · ⬇️ -1h · ✅ hecho · ❌ quitar</i>"
    return texto, {"inline_keyboard": filas}


def generar_ruta_dia(chat_id, servicios=None, refrescar=False):
    today = datetime.now().date().isoformat()
    rows = obtener_ruta_diaria(chat_id, today)

    if refrescar or not rows:
        # Si no pasan servicios, los obtenemos filtrando los candados mediante parsear_servicios_texto
        if not servicios:
            r = homeserve.session.get(SERVICIOS_CURSO_URL, timeout=10)
            r.encoding = "latin-1"
            servicios = parsear_servicios_texto(r.text) or {}
            
        rutas = []
        for sid, texto in servicios.items():
            bloque = re.sub(r"\s+", " ", str(texto or "")).strip()
            if bloque:
                rutas.append((sid, bloque))

        rutas_ordenadas = ordenar_ruta_servicios(rutas)
        with get_db() as conn:
            conn.execute("DELETE FROM ruta_diaria WHERE chat_id=? AND fecha=?", (str(chat_id), today))
            conn.commit()
        for i, (sid, direccion) in enumerate(rutas_ordenadas):
            guardar_ruta_diaria(chat_id, sid, direccion, fecha=today, orden=i)
        rows = obtener_ruta_diaria(chat_id, today)

    active_rows = [r for r in rows if not r.get("completado")]
    return sorted(active_rows, key=lambda r: (hora_de_fila(r), str(r.get("sid", ""))))


def validar_orden_ruta(rows):
    """Comprueba que la ruta tiene orden secuencial desde las 09:00."""
    if not rows:
        return {"ok": True, "issues": [], "hora_esperada": []}

    issues = []
    esperadas = []
    for idx, row in enumerate(rows):
        hora = 9 + idx
        esperadas.append(f"{hora:02d}:00")
        orden = int(row.get("orden", idx) or 0)
        if orden != idx:
            issues.append(f"orden[{idx}]={orden} no coincide con la posición esperada {idx}")
        if not str(row.get("direccion", "")).strip():
            issues.append(f"fila[{idx}] sin dirección válida")

    ok = not issues
    return {"ok": ok, "issues": issues, "hora_esperada": esperadas}


def saludo_actual():
    hora_actual = datetime.now().hour
    if 6 <= hora_actual < 12:
        return "buenos días"
    if 12 <= hora_actual < 21:
        return "buenas tardes"
    return "buenas noches"


def formatear_hora_humana(hora_texto):
    try:
        hora_str = str(hora_texto).strip()
        if not hora_str:
            return "9 am"
        hh, mm = hora_str.split(":", 1)
        h = int(hh)
        m = int(mm)
        suffix = "am" if h < 12 else "pm"
        if h == 0:
            h = 12
        elif h > 12:
            h -= 12
        return f"{h}:{m:02d} {suffix}"
    except Exception:
        return str(hora_texto).strip() or "9 am"


def formatear_fecha_para_mensaje(fecha_texto):
    valor = (fecha_texto or "").strip()
    if not valor:
        return "mañana"

    clave = valor.lower()
    if clave in {"hoy", "today", "actual", "current"}:
        return "mañana"
    if clave in {"mañana", "manana"}:
        return "mañana"
    return f"el {valor}"


def construir_mensaje_cita(direccion, hora_texto, fecha_texto=None):
    direccion = (direccion or "su domicilio").strip()
    hora_texto = str(hora_texto or "9:00").strip()
    hora_humana = formatear_hora_humana(hora_texto)
    saludo = saludo_actual()

    fecha_formateada = formatear_fecha_para_mensaje(fecha_texto)
    return f"Hola {saludo}, soy el fontanero del seguro. Le hablo por el servicio que tiene en {direccion} para {fecha_formateada} a las {hora_humana}."


CACHE_CITA = {}
CACHE_CITA_SEGUNDOS = 6 * 3600
PRECARGA_CITAS = threading.Lock()
PARAR_PRECARGA = threading.Event()
UPDATES_VISTOS = deque(maxlen=500)


def limpiar_estados(chat):
    """Al cambiar de pantalla se deja de esperar el texto de la anterior."""
    for estado in (BAREMO_STATE, BUSCAR_STATE, SERV_STATE, USER_STATE, AJUSTAR_RUTA_STATE, IMPORTAR_STATE, ORDENAR_STATE):
        estado.pop(chat, None)


def datos_cita(sid):
    guardado = CACHE_CITA.get(str(sid))
    if guardado and time.monotonic() - guardado[0] < CACHE_CITA_SEGUNDOS:
        return guardado[1]
    resultado = obtener_datos_servicio(sid)
    if resultado[0].get("TELEFONOS"):
        CACHE_CITA[str(sid)] = (time.monotonic(), resultado)
    return resultado


def precargar_citas(sids):
    """Deja en memoria los datos de la ruta para que ⬅️ ➡️ respondan sin esperar a HomeServe."""
    pendientes = [s for s in map(str, sids) if not s.startswith("RUTA_") and s not in CACHE_CITA]
    if not pendientes or not PRECARGA_CITAS.acquire(blocking=False):
        return

    def cargar():
        try:
            for sid in pendientes:
                if PARAR_PRECARGA.is_set():
                    break
                try:
                    datos_cita(sid)
                except Exception as exc:
                    logger.warning("No se pudieron precargar los datos de %s: %s", sid, exc)
                time.sleep(0.3)
        finally:
            PRECARGA_CITAS.release()

    PARAR_PRECARGA.clear()
    threading.Thread(target=cargar, daemon=True).start()


def extraer_numeros_telefono(telefonos):
    return re.findall(r"\b\d{9}\b", str(telefonos or ""))


def crear_botones_telefono(sid, telefono_idx=0):
    try:
        datos, _ = datos_cita(sid)
        numeros = extraer_numeros_telefono(datos.get("TELEFONOS", ""))
    except Exception:
        numeros = []

    if len(numeros) <= 1:
        return []

    botones = []
    for i, num in enumerate(numeros):
        prefijo = "✅ " if i == telefono_idx else ""
        botones.append({"text": f"{prefijo}{num}", "callback_data": f"RUTA_TEL_{sid}_{i}"})
    return [botones]


def boton_cambiar_numero(sid, telefono_idx=0, total_telefonos=1):
    if total_telefonos <= 1:
        return None

    siguiente_idx = (telefono_idx + 1) % total_telefonos
    return {"text": "🟢 Cambiar número", "callback_data": f"RUTA_TEL_{sid}_{siguiente_idx}"}


def generar_mensaje_cita_sid(sid, fecha_hora=None, telefono_preferido=None):
    try:
        datos, _ = datos_cita(sid)
    except Exception:
        return None

    telefonos = datos.get("TELEFONOS", "")
    numeros = extraer_numeros_telefono(telefonos)
    if not numeros:
        return None

    if telefono_preferido and telefono_preferido in numeros:
        telefono = telefono_preferido
    else:
        telefono = numeros[0]
    direccion = (datos.get("DOMICILIO", "") or "").strip()
    poblacion = (datos.get("POBLACION-PROVINCIA", "") or "").strip()
    ubicacion_str = f"{direccion}, {poblacion}".strip(", ")

    if fecha_hora:
        try:
            dt = datetime.strptime(str(fecha_hora), "%d/%m/%Y %H:%M")
            fecha_fmt = etiqueta_fecha_ruta(dt.date())
            hora_fmt = dt.strftime("%H:%M")
        except ValueError:
            fecha_fmt = "mañana"
            hora_fmt = str(fecha_hora).split()[-1] if " " in str(fecha_hora) else "9:00"
    else:
        fecha_fmt = "mañana"
        hora_fmt = "09:00"

    mensaje = construir_mensaje_cita(ubicacion_str, hora_fmt, fecha_fmt)
    return telefono, mensaje


USUARIOS_GUARDADOS = set()


def guardar_usuario(chat_id):
    if str(chat_id) in USUARIOS_GUARDADOS:
        return
    with get_db() as conn:
        conn.execute(
            "INSERT INTO usuarios (chat_id) VALUES (?) ON CONFLICT(chat_id) DO NOTHING",
            (str(chat_id),),
        )
        conn.commit()
    USUARIOS_GUARDADOS.add(str(chat_id))

def obtener_usuarios():
    with get_db() as conn:
        cursor = conn.execute("SELECT chat_id FROM usuarios")
        return [r["chat_id"] for r in cursor.fetchall()]

def eliminar_usuario(chat_id):
    with get_db() as conn:
        USUARIOS_GUARDADOS.discard(str(chat_id))
        conn.execute("DELETE FROM usuarios WHERE chat_id=?", (str(chat_id),))
        conn.commit()

def registrar_seguimiento(sid, estado, fecha_caducidad=None):
    with get_db() as conn:
        ahora = datetime.now()
        fecha_cad = fecha_caducidad or calcular_fecha_caducidad(ahora)
        conn.execute("""
            INSERT INTO seguimiento (sid, estado, fecha_cambio, ultimo_aviso, fecha_caducidad)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(sid) DO UPDATE SET
                estado=excluded.estado,
                fecha_cambio=excluded.fecha_cambio,
                ultimo_aviso=excluded.ultimo_aviso,
                fecha_caducidad=excluded.fecha_caducidad
        """, (sid, estado, ahora, ahora, fecha_cad))
        conn.commit()

init_db()

# =========================================================
# FILES
# =========================================================

def file_path(chat):
    return os.path.join(DATA_DIR, f"servicios_{chat}.txt")

def guardar_archivo(nombre, contenido):
    if not SUPABASE_DB_URL:
        with open(os.path.join(DATA_DIR, nombre), "wb") as archivo:
            archivo.write(contenido)
        return

    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO archivos (nombre, contenido, actualizado)
            VALUES (?, ?, ?)
            ON CONFLICT(nombre) DO UPDATE SET
                contenido=excluded.contenido,
                actualizado=excluded.actualizado
            """,
            (nombre, contenido, datetime.now()),
        )
        conn.commit()

def leer_archivo(nombre):
    if not SUPABASE_DB_URL:
        try:
            with open(os.path.join(DATA_DIR, nombre), "rb") as archivo:
                return archivo.read()
        except FileNotFoundError:
            return None

    with get_db() as conn:
        row = conn.execute(
            "SELECT contenido FROM archivos WHERE nombre=?",
            (nombre,),
        ).fetchone()
        return bytes(row["contenido"]) if row else None

def listar_archivos():
    if not SUPABASE_DB_URL:
        return os.listdir(DATA_DIR)

    with get_db() as conn:
        filas = conn.execute("SELECT nombre FROM archivos ORDER BY nombre").fetchall()
        return [fila["nombre"] for fila in filas]

def eliminar_archivo(nombre):
    if not SUPABASE_DB_URL:
        path = os.path.join(DATA_DIR, nombre)
        if os.path.exists(path):
            os.remove(path)
        return

    with get_db() as conn:
        conn.execute("DELETE FROM archivos WHERE nombre=?", (nombre,))
        conn.commit()

def add_service(chat, text):
    nombre = f"servicios_{chat}.txt"
    contenido_actual = leer_archivo(nombre) or b""
    guardar_archivo(nombre, contenido_actual + (text + "\n").encode("utf-8"))

def read_services(chat):
    contenido = leer_archivo(f"servicios_{chat}.txt")
    return contenido.decode("utf-8") if contenido is not None else ""

def clear_services(chat):
    nombre = f"servicios_{chat}.txt"
    if leer_archivo(nombre) is not None:
        guardar_archivo(nombre, b"")

# =========================================================
# TELEGRAM
# =========================================================

tg_session = requests.Session()

def tg_send(chat, text, markup=None):
    payload = {"chat_id": chat, "text": text, "parse_mode": "HTML"}
    if markup:
        payload["reply_markup"] = markup
    try:
        res = tg_session.post(f"{TELEGRAM_API}/sendMessage", json=payload, timeout=10)
        data = res.json()
        if data.get("ok"):
            return data["result"]["message_id"]
    except Exception as e:
        logger.error(f"Error tg_send: {e}")
    return None

def tg_edit(chat, msg_id, text, markup=None):
    payload = {"chat_id": chat, "message_id": msg_id, "text": text, "parse_mode": "HTML"}
    if markup:
        payload["reply_markup"] = markup
    try:
        tg_session.post(f"{TELEGRAM_API}/editMessageText", json=payload, timeout=10)
    except Exception as e:
        logger.error(f"Error tg_edit: {e}")


def tg_delete_message(chat, msg_id):
    if msg_id is None:
        return
    try:
        tg_session.post(f"{TELEGRAM_API}/deleteMessage", json={"chat_id": chat, "message_id": msg_id}, timeout=5)
    except Exception as e:
        logger.error(f"Error tg_delete_message: {e}")


def tg_answer(callback_id):
    try:
        tg_session.post(f"{TELEGRAM_API}/answerCallbackQuery", json={"callback_query_id": callback_id}, timeout=5)
    except Exception as e:
        logger.error(f"Error tg_answer: {e}")

# =========================================================
# BOTONES
# =========================================================

def botones():
    return {
        "inline_keyboard": [
            [{"text": "🔐 Login", "callback_data": "LOGIN"}, {"text": "🧭 Ruta del día", "callback_data": "RUTA_DEL_DIA"}],
            [{"text": "🌐 Web", "callback_data": "WEB"}, {"text": "👥 Usuarios", "callback_data": "USUARIOS"}],
            [{"text": "🛠 Cambiar estado", "callback_data": "CAMBIAR"}],
            [{"text": "📋 Servicios en curso", "callback_data": "CURSO"}, {"text": "📦 Número de servicios", "callback_data": "NUM_SERV"}],
            [{"text": "🔍 Buscar Baremo", "callback_data": "SEARCH_BAREMO"}]
        ]
    }


def botones_todos_estados():
    return {
        "inline_keyboard": [
            [
                {"text": "🔴 Todos: En espera de cliente", "callback_data": "TODOS_348"},
                {"text": "🟢 Todos: En espera por confirmación", "callback_data": "TODOS_318"}
            ],
            [
                {"text": "🟠 Todos: En espera por otro gremio", "callback_data": "TODOS_320"}
            ],
            [{"text": "⬅️ Volver", "callback_data": "BACK_MENU"}]
        ]
    }


def botones_num_serv():    return {
        "inline_keyboard": [
            [{"text": "➕ Agregar servicio", "callback_data": "ADD_SERV"}],
            [{"text": "🗑 Eliminar archivo", "callback_data": "DEL_SERV"}],
            [{"text": "📥 Descargar", "callback_data": "DOWN_SERV"}],
            [{"text": "👁 Ver", "callback_data": "VIEW_SERV"}],
            [{"text": "⬅️ Volver", "callback_data": "BACK_NUM_SERV"}]
        ]
    }

def botones_usuarios():
    return {
        "inline_keyboard": [
            [{"text": "➕ Agregar", "callback_data": "ADD_USER"}],
            [{"text": "🗑 Eliminar", "callback_data": "DEL_USER"}],
            [{"text": "📋 Listar", "callback_data": "LIST_USERS"}],
            [{"text": "⬅️ Volver", "callback_data": "BACK_MENU"}]
        ]
    }

def direccion_para_mapa(texto_servicio="", domicilio="", poblacion=""):
    if texto_servicio:
        direccion = extraer_direccion_servicio(texto_servicio)
        localidad = extraer_localidad_servicio(texto_servicio)
        if direccion:
            direccion_completa = f"{direccion}, {localidad}" if localidad else direccion
            return re.sub(r"\s+", " ", direccion_completa).strip(" ,")

    base = f"{domicilio}, {poblacion}".strip(", ")
    if not base:
        return ""

    direccion = extraer_direccion_servicio(base)
    if direccion:
        return re.sub(r"[\[\]\*\/\,\.]+", " ", direccion).strip()

    dir_limpia = re.sub(r"[\[\]\*\/\,\.]+", " ", base)
    dir_limpia = re.sub(r"\s+", " ", dir_limpia).strip()
    return dir_limpia


def botones_servicio(sid, texto_servicio=""):
    gmaps_url = "https://www.google.com/maps"
    waze_url = "https://waze.com"

    direccion = direccion_para_mapa(texto_servicio)
    if direccion:
        query_mapa = quote_plus(direccion)
        gmaps_url = f"https://www.google.com/maps/search/?api=1&query={query_mapa}"
        waze_url = f"https://waze.com/ul?q={query_mapa}&navigate=yes"

    return {
        "inline_keyboard": [
            [{"text": "📍 Google Maps", "url": gmaps_url}, {"text": "🚙 Waze", "url": waze_url}],
            [{"text": "✅ Aceptar", "callback_data": f"ACEPTAR_{sid}"}, {"text": "❌ Rechazar", "callback_data": f"RECHAZAR_{sid}"}],
            [{"text": "⚡ Forzar aceptar", "callback_data": f"FORZAR_{sid}"}, {"text": "🚫 Spam", "callback_data": f"SPAM_{sid}"}],
            [{"text": "⬅️ Volver", "callback_data": "WEB"}]
        ]
    }


def mostrar_lista_servicios_nuevos(chat, msg_id, servicios):
    if not servicios:
        tg_edit(chat, msg_id, "❌ Sin servicios", botones())
        return

    total = len(servicios)
    for idx, (sid, texto) in enumerate(servicios.items(), start=1):
        resumen = f"🆕 <b>Servicio {idx}/{total}</b>\n\n{resumen_servicio_alerta(texto, sid)}"
        markup = botones_servicio(sid, texto)
        if idx == 1:
            tg_edit(chat, msg_id, resumen, markup)
        else:
            tg_send(chat, resumen, markup)


def botones_estado(sid):
    return {
        "inline_keyboard": [
            [
                {"text": "🔴 En espera de cliente", "callback_data": f"ESTADO_{sid}_348"},
                {"text": "🟢 En espera por confirmación", "callback_data": f"ESTADO_{sid}_318"}
            ],
            [
                {"text": "🟠 En Espera de otro Gremio", "callback_data": f"ESTADO_{sid}_320"}
            ],
            [{"text": "⬅️ Volver", "callback_data": "CAMBIAR"}]
        ]
    }


def normalizar_texto(texto):
    if not texto:
        return ""
    mapa = {
        "á": "a", "à": "a", "ä": "a", "â": "a",
        "é": "e", "è": "e", "ë": "e", "ê": "e",
        "í": "i", "ì": "i", "ï": "i", "î": "i",
        "ó": "o", "ò": "o", "ö": "o", "ô": "o",
        "ú": "u", "ù": "u", "ü": "u", "û": "u",
        "ñ": "n", "ç": "c",
    }
    txt = "".join(mapa.get(ch, ch) for ch in str(texto).lower())
    txt = txt.replace("\n", " ")
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def obtener_datos_servicio(sid):
    url = f"{BASE_URL}?w3exec=ver_servicioencurso&Servicio={sid}&Pag=1"
    r = homeserve._get_con_relogin(url, timeout=15)  # con la sesión caducada no salían los teléfonos
    soup = BeautifulSoup(r.text, "html.parser")
    datos = {}
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) >= 2:
            clave = tds[0].get_text(" ", strip=True).replace(":", "").upper()
            valor = tds[1].get_text(" ", strip=True)
            datos[clave] = valor
    return datos, r.text


def mostrar_servicio(chat, msg_id, sid):
    try:
        datos, raw_html = obtener_datos_servicio(sid)

        servicio = datos.get("SERVICIO", sid)
        cliente = datos.get("CLIENTE", "")
        telefonos = datos.get("TELEFONOS", "")
        domicilio = datos.get("DOMICILIO", "")
        poblacion = datos.get("POBLACION-PROVINCIA", "")
        comentarios = datos.get("COMENTARIOS", "")
        comentarios = "\n".join(comentarios.splitlines()[:5])
        caducidad = extraer_fecha_caducidad(raw_html)
        str_caducidad = caducidad.strftime("%d/%m/%Y") if caducidad else "No disponible"

        direccion_completa = direccion_para_mapa(domicilio=domicilio, poblacion=poblacion)
        query_mapa = quote_plus(direccion_completa) if direccion_completa else quote_plus(f"{domicilio}, {poblacion}".strip(", "))
        gmaps_url = f"https://www.google.com/maps/search/?api=1&query={query_mapa}"
        waze_url = f"https://waze.com/ul?q={query_mapa}&navigate=yes"

        numeros = re.findall(r"\b\d{9}\b", telefonos)
        telefonos_formateados = ""
        for num in numeros:
            telefonos_formateados += f"📞 <a href='tel:+34{num}'>{num}</a> (Llamar)\n"
        if not telefonos_formateados:
            telefonos_formateados = telefonos

        texto = (
            f"📋 <b>SERVICIO:</b> {servicio}\n\n"
            f"👤 <b>CLIENTE:</b> {cliente}\n\n"
            f"📞 <b>TELÉFONOS:</b>\n{telefonos_formateados}\n"
            f"🏠 <b>DOMICILIO:</b> {domicilio}\n"
            f"📍 <b>POBLACIÓN:</b> {poblacion}\n"
            f"📅 <b>CADUCIDAD:</b> {str_caducidad}\n\n"
            f"📝 <b>COMENTARIOS:</b>\n{comentarios}"
        )

        curso = homeserve.obtener_curso()
        ordered = list(curso.keys())
        if sid in ordered:
            idx = ordered.index(sid)
            prev_sid = ordered[idx - 1] if idx > 0 else ordered[-1]
            next_sid = ordered[(idx + 1) % len(ordered)]
        else:
            prev_sid = sid
            next_sid = sid

        inline_kb = [
            [{"text": "📍 Google Maps", "url": gmaps_url}, {"text": "🚙 Waze", "url": waze_url}],
            [{"text": "💾Guardar servicio", "callback_data": f"GUARDARSERV_{sid}"}],
            [{"text": "⬅️ " + prev_sid, "callback_data": f"NAV_{prev_sid}_prev"}, {"text": next_sid + " ➡️", "callback_data": f"NAV_{next_sid}_next"}],
            [{"text": "⬅️ Volver", "callback_data": "CURSO"}]
        ]

        tg_edit(chat, msg_id, texto, {"inline_keyboard": inline_kb})
    except Exception as e:
        tg_edit(chat, msg_id, f"❌ Error obteniendo servicio:\n{e}", botones())

def formato_lista_servicio(sid, texto=""):
    fecha = extraer_fecha_caducidad(texto)
    if fecha:
        return f"👁 {sid} | Cad. {fecha.strftime('%d/%m/%Y')}"
    return f"👁 {sid}"


def formato_lista_cambio(sid, texto=""):
    fecha = extraer_fecha_caducidad(texto)
    if fecha:
        return f"🛠 {sid} | Cad. {fecha.strftime('%d/%m/%Y')}"
    return f"🛠 {sid}"


def lista_curso(servicios):
    botones_lista = [
        [{"text": formato_lista_servicio(sid, texto), "callback_data": f"SEL_{sid}"}]
        for sid, texto in servicios.items()
    ]
    botones_lista.append([{"text": "🔎 Buscar servicio", "callback_data": "BUSCAR_SERV"}])
    botones_lista.append([{"text": "⬅️ Volver", "callback_data": "BACK_MENU"}])
    return {"inline_keyboard": botones_lista}


def lista_cambio(servicios):
    botones_lista = [
        [{"text": formato_lista_cambio(sid, texto), "callback_data": f"CAMSEL_{sid}"}]
        for sid, texto in servicios.items()
    ]
    botones_lista.append([
        {"text": "🔁 Cambiar automáticos", "callback_data": "AUTO_TODOS"},
        {"text": "🛠 Cambiar todos", "callback_data": "CAMBIAR_TODOS"}
    ])
    botones_lista.append([{"text": "🔎 Buscar servicio", "callback_data": "BUSCAR_SERV"}])
    botones_lista.append([{"text": "⬅️ Volver", "callback_data": "BACK_MENU"}])
    return {"inline_keyboard": botones_lista}

# =========================================================
# HOMESERVE CLASS
# =========================================================

class HomeServe:
    def __init__(self):
        self.ultimo_obtener_ok = False
        self.ultima_respuesta_info = ""
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "es-ES,es;q=0.9",
            "Connection": "keep-alive"
        })
        retries = Retry(
            total=1,
            connect=1,
            read=0,
            status=0,
            backoff_factor=0,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retries)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def login(self):
        try:
            inicio = self.session.get(LOGIN_URL, timeout=10)
            inicio.raise_for_status()
            r = self.session.post(
                LOGIN_URL,
                data={"CODIGO": USUARIO, "PASSW": PASSWORD, "BTN": "Aceptar"},
                timeout=10
            )
            r.raise_for_status()
            if not getattr(r, "text", "").strip() or self._respuesta_requiere_login(r, comprobar_url=False):
                logger.warning("Login de HomeServe no confirmado: la web mantiene el formulario de acceso")
                return False
            return "error" not in r.text.lower()
        except Exception as e:
            logger.error(f"Login Exception: {e}")
            return False

    @staticmethod
    def _respuesta_requiere_login(response, comprobar_url=True):
        if getattr(response, "status_code", 200) in (401, 403):
            return True

        url_final = str(getattr(response, "url", "") or "").lower()
        if comprobar_url and "w3exec=prof_pass" in url_final:
            return True

        html = getattr(response, "text", "") or ""
        if not isinstance(html, str) or not html.strip():
            return False
        soup = BeautifulSoup(html, "html.parser")
        for form in soup.find_all("form"):
            campos = {
                (campo.get("name") or "").strip().upper()
                for campo in form.select("input[name]")
            }
            if {"CODIGO", "PASSW"}.issubset(campos):
                return True
        return False

    def _get_con_relogin(self, url, timeout):
        response = self.session.get(url, timeout=timeout)
        if getattr(response, "status_code", 200) in (401, 403):
            return self._get_tras_login(url, timeout)

        response.raise_for_status()
        if not self._respuesta_requiere_login(response):
            return response

        logger.warning("HomeServe devolvió el formulario de acceso; renovando la sesión")
        return self._get_tras_login(url, timeout)

    def _get_tras_login(self, url, timeout):
        if not self.login():
            raise RuntimeError("No se pudo renovar la sesión de HomeServe")

        response = self.session.get(url, timeout=timeout)
        response.raise_for_status()
        if self._respuesta_requiere_login(response):
            raise RuntimeError("HomeServe sigue solicitando iniciar sesión tras el reintento")
        return response

    def renovar_sesion(self):
        """Descarta las cookies actuales y hace un login limpio."""
        try:
            self.session.cookies.clear()
        except Exception:
            pass
        return self.login()

    def obtener(self):
        try:
            r = self._get_con_relogin(ASIGNACION_URL, timeout=15)
            self.ultima_respuesta_info = f"url={getattr(r, 'url', '')} status={getattr(r, 'status_code', '')} bytes={len(r.text or '')}"
            text = BeautifulSoup(r.text, "html.parser").get_text("\n")
            bloques = re.split(r"\n(?=\d{7,8}\s)", text)
            servicios = {}
            for b in bloques:
                m = re.search(r"\b\d{7,8}\b", b)
                if m:
                    servicios[m.group(0)] = " ".join(b.split())
            self.ultimo_obtener_ok = True
            return servicios
        except Exception as e:
            self.ultimo_obtener_ok = False
            logger.error("Error definitivo al obtener asignaciones de HomeServe: %s", e)
            return {}

    def obtener_curso(self):
        try:
            r = self._get_con_relogin(SERVICIOS_CURSO_URL, timeout=10)
            r.encoding = "latin-1"
            text = BeautifulSoup(r.text, "html.parser").get_text("\n")
            bloques = re.split(r"\n(?=\d{7,8}\s)", text)
            servicios = {}
            for b in bloques:
                m = re.search(r"\b\d{7,8}\b", b)
                if m:
                    servicios[m.group(0)] = " ".join(b.split())
            return servicios
        except Exception as e:
            logger.error(f"Error obtener_curso: {e}")
            return {}

    def _payload_formulario_servicio(self, sid):
        url = f"{BASE_URL}?w3exec=ver_servicioencurso&Servicio={sid}&Pag=1"
        r = self.session.get(url, timeout=15)
        html = getattr(r, "text", "")
        if not isinstance(html, str) or not html.strip():
            return url, {}

        try:
            r.raise_for_status()
        except Exception:
            pass

        soup = BeautifulSoup(html, "html.parser")
        payload = {}
        form = soup.find("form")
        if form:
            for tag in form.select("input, textarea, select"):
                name = tag.get("name")
                if not name:
                    continue
                if tag.name == "input" and tag.get("type", "").lower() in {"submit", "button", "reset", "image"}:
                    continue
                if tag.name == "textarea":
                    payload[name] = tag.get_text(" ", strip=True)
                elif tag.name == "select":
                    selected = tag.find("option", selected=True)
                    payload[name] = selected.get("value", "") if selected else ""
                else:
                    payload[name] = tag.get("value", "")

        return url, payload

    def _abrir_formulario_cambio_estado(self, sid):
        url = f"{BASE_URL}?w3exec=ver_servicioencurso&Servicio={sid}&Pag=1"
        try:
            r0 = self.session.get(url, timeout=10)
            text0 = getattr(r0, "text", "") or ""
            if "BTNCAMBIAESTADO" in text0 or "Elija un nuevo estado" in text0:
                return True

            click_payload = {"Pag": "1", "repaso.x": "17", "repaso.y": "30", "SERVICIO": str(sid)}
            r1 = self.session.post(url, data=click_payload, timeout=15)
            text1 = getattr(r1, "text", "") or ""
            if getattr(r1, "status_code", 200) < 400:
                time.sleep(0.35)
            return "BTNCAMBIAESTADO" in text1 or "Elija un nuevo estado" in text1 or "ESTADO" in text1
        except Exception as exc:
            logger.warning(f"No se pudo abrir el formulario de cambio de estado para {sid}: {exc}")
            return False

    def _estado_actual_servicio(self, sid):
        try:
            datos, raw_html = obtener_datos_servicio(sid)
            for clave in ("ESTADO", "ESTADO ACTUAL", "ESTADO DE SERVICIO"):
                valor = datos.get(clave)
                if valor:
                    match = re.search(r"\b(?:348|318|320)\b", str(valor))
                    if match:
                        return match.group(0)
            texto_total = " ".join(str(v) for v in datos.values())
            match = re.search(r"\b(?:348|318|320)\b", texto_total)
            if match:
                return match.group(0)
            match = re.search(r"\b(?:348|318|320)\b", str(raw_html or ""))
            if match:
                return match.group(0)
        except Exception:
            pass
        return None

    def cambiar_estado(self, sid, estado):
        try:
            estado_inicial = self._estado_actual_servicio(sid)
            if estado_inicial == estado:
                fecha_caducidad = calcular_fecha_caducidad(datetime.now())
                registrar_seguimiento(sid, estado, fecha_caducidad)
                return True, f"✅ Estado {estado} ya estaba aplicado"

            url = f"{BASE_URL}?w3exec=ver_servicioencurso&Servicio={sid}&Pag=1"
            self.session.get(url, timeout=10)
            self._abrir_formulario_cambio_estado(sid)

            fecha = datetime.now() + timedelta(days=3)
            if fecha.weekday() == 5:
                fecha += timedelta(days=2)
            elif fecha.weekday() == 6:
                fecha += timedelta(days=1)

            fecha_str = fecha.strftime("%d/%m/%Y")
            fecha_caducidad = calcular_fecha_caducidad(datetime.now())

            if estado == "348":
                obs = "Pendiente de localizar a asegurado"
            elif estado == "318":
                obs = "En espera de Profesional por confirmación del Siniestro"
            elif estado == "320":
                obs = "En espera de Profesional por espera de otro gremio"
            else:
                obs = "Cambio de estado tramitado desde bot"

            payload = {
                "Pag": "1",
                "ESTADO": estado,
                "FECSIG": fecha_str,
                "INFORMO": "on",
                "Observaciones": obs,
                "BTNCAMBIAESTADO": "Aceptar el Cambio"
            }

            respuesta = self.session.post(url, data=payload, timeout=15)
            if getattr(respuesta, "status_code", 200) >= 400:
                return False, f"❌ Error HTTP al cambiar el estado de {sid}"

            confirmado = False
            for _ in range(3):
                estado_final = self._estado_actual_servicio(sid)
                if estado_final == estado:
                    confirmado = True
                    break
                time.sleep(0.6)

            if not confirmado:
                return False, f"❌ No se confirmó el cambio del servicio {sid} a {estado}"

            registrar_seguimiento(sid, estado, fecha_caducidad)
            return True, f"✅ Estado {estado} aplicado ({fecha_str})"
        except Exception as e:
            logger.error(f"Error en cambiar_estado({sid}, {estado}): {e}")
            return False, f"❌ Error: {e}"

homeserve = HomeServe()

_HEREDADAS = []  # conexiones del proceso padre: no se usan ni se cierran en el hijo


def _tras_fork():
    """Render arranca gunicorn con --preload: el proceso que atiende Telegram es una copia del que
    cargó la app y no puede compartir sus conexiones (se quedaba colgado sin responder)."""
    global _PG_POOL, _PG_POOL_LOCK, tg_session
    _HEREDADAS.extend([_PG_POOL, tg_session, homeserve.session])
    _PG_POOL, _PG_POOL_LOCK = None, threading.Lock()
    tg_session = requests.Session()
    anterior, homeserve.session = homeserve.session, requests.Session()
    homeserve.session.headers.update(anterior.headers)
    homeserve.session.cookies.update(anterior.cookies)
    for prefijo, adaptador in anterior.adapters.items():
        homeserve.session.mount(prefijo, type(adaptador)(max_retries=adaptador.max_retries))


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_tras_fork)


def aceptar_servicio(sid):
    url = f"{BASE_URL}?w3exec=prof_asignacion&servicio={sid}"
    response = homeserve._get_con_relogin(url, timeout=15)
    html = response.text.lower()
    errores = ["error", "illegal", "denegado", "caducada", "no autorizado", "acceso inválido"]
    return not any(error in html for error in errores)


def intentar_autoaceptar(sid):
    """None si el servicio no está forzado hoy; True si se aceptó; False si falló (se reintentará).
    Aceptar NO borra el forzado: si el mismo número vuelve a salir hoy, se aceptará solo otra vez."""
    if not servicio_autoaceptar(sid):
        return None
    try:
        if aceptar_servicio(sid):
            PENDIENTES_AUTOACEPTAR.discard(str(sid))
            logger.info("🤖 [MONITOR] Servicio %s autoaceptado (forzado de hoy)", sid)
            return True
        logger.warning("No se pudo autoaceptar el servicio %s; se reintentará en la siguiente consulta", sid)
    except Exception as exc:
        logger.error("Error al autoaceptar servicio %s: %s", sid, exc)
    PENDIENTES_AUTOACEPTAR.add(str(sid))
    return False


def mensaje_servicio_autoaceptado(texto, sid):
    direccion = extraer_direccion_servicio(texto)
    localidad = extraer_localidad_servicio(texto)
    if direccion and localidad:
        direccion = f"{direccion}, {localidad}"
    mensaje = f"✅ <b>Servicio {sid} aceptado automáticamente</b> (forzado de hoy)"
    if direccion:
        mensaje += f"\n📍 <b>Dirección:</b> {direccion}"
    return mensaje


def procesar_servicio_monitor(sid, texto):
    es_nuevo = sid not in SERVICIOS_ACTUALES

    if es_nuevo and servicio_en_spam(sid):
        logger.info("🔕 [MONITOR] Servicio %s silenciado por spam hoy", sid)
        return

    if servicio_autoaceptar(sid):
        if not es_nuevo and str(sid) not in PENDIENTES_AUTOACEPTAR:
            return  # ya aceptado y sigue visible un rato: no insistir ni avisar
        if intentar_autoaceptar(sid):
            # aceptado: solo un mensaje corto de confirmación, sin botones
            mensaje_ok = mensaje_servicio_autoaceptado(texto, sid)
            for usuario in obtener_usuarios():
                tg_send(usuario, mensaje_ok)
            return
        if es_nuevo:
            aviso = (
                f"⚠️ No se pudo aceptar automáticamente el servicio <b>{sid}</b>. "
                "Volveré a intentarlo en cada consulta:"
            )
            for usuario in obtener_usuarios():
                tg_send(
                    usuario,
                    f"{aviso}\n\n{resumen_servicio_alerta(texto, sid)}",
                    botones_servicio(sid, texto),
                )
        return

    if not es_nuevo:
        return

    logger.info("🚨 [NUEVO SERVICIO] Detectado servicio ID: %s", sid)
    mensaje_nuevo = resumen_servicio_alerta(texto, sid)
    for usuario in obtener_usuarios():
        tg_send(usuario, mensaje_nuevo, botones_servicio(sid, texto))


# =========================================================
# BACKGROUND LOOPS (MONITOR & RECORDATORIOS)
# =========================================================

def loop():
    global SERVICIOS_ACTUALES
    homeserve.login()
    logger.info("⏱️ [MONITOR] Intervalo de consulta: %s segundos", INTERVALO)
    en_pausa = False

    while True:
        try:
            espera_pausa = segundos_hasta_fin_pausa()
            if espera_pausa:
                if not en_pausa:
                    en_pausa = True
                    logger.info("🌙 [MONITOR] Pausa nocturna (hora de España) hasta las %02d:00", PAUSA_NOCTURNA_FIN_H)
                logger.info("🌙 [MONITOR] En pausa nocturna, quedan %s min", int(espera_pausa // 60))
                time.sleep(min(espera_pausa, 300))
                continue
            if en_pausa:
                en_pausa = False
                ULTIMO_LOGIN_OK[0] = 0.0  # fuerza un login limpio al volver
                logger.info("☀️ [MONITOR] Fin de la pausa nocturna: se reanuda la vigilancia")

            limpiar_spam_caducado()
            if limpiar_autoaceptar_caducado():
                logger.info("🧹 [MONITOR] Nuevo día: se eliminaron los servicios forzados de ayer")
            logger.info("🔎 [MONITOR] Consultando asignación de nuevos servicios...")
            if time.time() - ULTIMO_LOGIN_OK[0] >= RENOVAR_SESION_PERIODICA_SEG:
                # Renovación preventiva: no esperar a que la sesión caduque en silencio.
                if homeserve.renovar_sesion():
                    ULTIMO_LOGIN_OK[0] = time.time()
                    ULTIMA_RENOVACION_SESION[0] = time.time()
                    logger.info("🔑 [MONITOR] Sesión de HomeServe renovada de forma preventiva")
                else:
                    logger.warning("🔑 [MONITOR] No se pudo renovar la sesión preventiva; se reintentará en la siguiente consulta")
            actuales = homeserve.obtener()
            if (
                not actuales
                and homeserve.ultimo_obtener_ok
                and time.time() - ULTIMA_RENOVACION_SESION[0] >= RENOVAR_SESION_SI_VACIO_SEG
            ):
                # 0 servicios puede ser real o una sesión caducada que HomeServe no marca como login.
                logger.warning("♻️ [MONITOR] 0 servicios: renuevo la sesión y compruebo de nuevo (%s)", homeserve.ultima_respuesta_info)
                ULTIMA_RENOVACION_SESION[0] = time.time()
                if homeserve.renovar_sesion():
                    ULTIMO_LOGIN_OK[0] = time.time()
                    actuales = homeserve.obtener()
                    logger.info("♻️ [MONITOR] Tras renovar sesión: %s servicios (%s)", len(actuales), homeserve.ultima_respuesta_info)
                else:
                    logger.warning("♻️ [MONITOR] No se pudo renovar la sesión")
            logger.info(f"📊 [MONITOR] Servicios encontrados en la web: {len(actuales)}")
            if homeserve.ultimo_obtener_ok:
                PENDIENTES_AUTOACEPTAR.intersection_update({str(x) for x in actuales})

                for sid, txt in actuales.items():
                    procesar_servicio_monitor(sid, txt)

                SERVICIOS_ACTUALES = actuales
            else:
                logger.warning("HomeServe no está disponible; conservaré la última lista válida de servicios")
            time.sleep(INTERVALO)
        except Exception as e:
            logger.error(f"Loop error: {e}")
            homeserve.login()
            time.sleep(10)

def loop_recordatorios():
    while True:
        try:
            time.sleep(3600)
            with get_db() as conn:
                cursor = conn.execute("SELECT sid, estado, fecha_cambio, ultimo_aviso FROM seguimiento WHERE estado IN ('348', '320')")
                registros = cursor.fetchall()
                
                ahora = datetime.now()
                for r in registros:
                    ultimo_aviso = datetime.strptime(r["ultimo_aviso"], "%Y-%m-%d %H:%M:%S.%f") if "." in r["ultimo_aviso"] else datetime.strptime(r["ultimo_aviso"], "%Y-%m-%d %H:%M:%S")
                    
                    if (ahora - ultimo_aviso).total_seconds() >= 86400:
                        txt = (
                            f"⏰ <b>RECORDATORIO DE SEGUIMIENTO</b>\n\n"
                            f"El servicio <b>{r['sid']}</b> lleva pendiente en estado <b>{r['estado']}</b>.\n"
                            f"¿Has podido hablar con el cliente o avanzar con la avería?"
                        )
                        for u in obtener_usuarios():
                            tg_send(u, txt, botones_estado(r['sid']))
                        
                        conn.execute("UPDATE seguimiento SET ultimo_aviso=? WHERE sid=?", (ahora, r["sid"]))
                        conn.commit()
        except Exception as e:
            logger.error(f"Error en loop_recordatorios: {e}")


def loop_caducidad_diaria():
    """Revisión nocturna: antes de las 23:00 comprueba si hay servicios caducados hoy y los fuerza a 348."""
    while True:
        try:
            ahora = datetime.now()
            objetivo = ahora.replace(hour=22, minute=0, second=0, microsecond=0)
            if ahora >= objetivo:
                siguiente = (ahora + timedelta(days=1)).replace(hour=22, minute=0, second=0, microsecond=0)
                espera = max(1, (siguiente - ahora).total_seconds())
            else:
                espera = max(1, (objetivo - ahora).total_seconds())

            time.sleep(espera)

            resultado = revisar_caducados_hoy()
            if resultado["cambiados"] or resultado["errores"]:
                logger.info(
                    "🕛 [CADUCIDAD DIARIA] servicios revisados=%s, cambiados=%s, errores=%s",
                    resultado["total"],
                    resultado["cambiados"],
                    resultado["errores"],
                )
        except Exception as exc:
            logger.error(f"Error en loop_caducidad_diaria: {exc}")
            time.sleep(300)

threading.Thread(target=loop, daemon=True).start()
threading.Thread(target=loop_recordatorios, daemon=True).start()
threading.Thread(target=loop_caducidad_diaria, daemon=True).start()

# =========================================================
# WEBHOOK
# =========================================================

@app.before_request
def marcar_inicio():
    g.inicio = time.monotonic()


@app.after_request
def registrar_duracion(respuesta):
    if request.path == "/telegram_webhook":
        logger.info("⏱️ Respondido en %.1f s", time.monotonic() - g.inicio)
    return respuesta


@app.route("/telegram_webhook", methods=["POST"])
def webhook():
    data = request.json or {}

    update_id = data.get("update_id")
    if update_id is not None:
        if update_id in UPDATES_VISTOS:
            logger.info("↩️ Telegram repitió una acción ya atendida; se ignora")
            return jsonify(ok=True)
        UPDATES_VISTOS.append(update_id)

    if "message" in data:
        chat = data["message"]["chat"]["id"]
        text = data["message"].get("text", "")
        msg_id = data["message"].get("message_id")

        logger.info("💬 Mensaje recibido (%s caracteres)", len(text))
        guardar_usuario(chat)

        if text == "/start":
            limpiar_estados(chat)
            tg_send(chat, "🤖 Bot activo", botones())
            return jsonify(ok=True)

        if chat in BAREMO_STATE:
            state_info = BAREMO_STATE[chat]
            msg_id = state_info["msg_id"]
            
            busqueda = text.lower().strip()
            resultados = []
            
            for item in BAREMOS_DATA:
                codigo, nombre, precio = item
                texto_item = f"{codigo} {nombre}".lower()
                
                if any(p in texto_item for p in busqueda.split()):
                    resultados.append({
                        "codigo": codigo,
                        "nombre": nombre,
                        "precio": precio
                    })
            
            if not resultados:
                respuesta = f"❌ No se han encontrado resultados para: <b>{text}</b>.\n\nEscribe otra palabra clave para seguir buscando:"
            else:
                respuesta = f"🔍 <b>Resultados para:</b> {text}\n\n"
                for res in resultados[:10]:
                    c = res["codigo"]
                    n = res["nombre"]
                    p = res["precio"]
                    respuesta += f"<code>{c}</code>\n{n}\n<b>{p}</b>\n\n"
                
                if len(resultados) > 10:
                    respuesta += f"<i>(Mostrando 10 de {len(resultados)} coincidencias...)</i>\n"
            
            kb = {
                "inline_keyboard": [
                    [{"text": "🔍 Buscar otro", "callback_data": "SEARCH_BAREMO"}],
                    [{"text": "⬅️ Volver", "callback_data": "BACK_MENU"}]
                ]
            }
            
            tg_edit(chat, msg_id, respuesta, kb)
            return jsonify(ok=True)

        # Búsqueda por servicio: teléfono o dirección
        if chat in BUSCAR_STATE:
            state_info = BUSCAR_STATE.pop(chat)
            msg_id = state_info.get("msg_id") or msg_id
            query = text.strip()
            if not query:
                tg_edit(chat, msg_id, "❌ Escribe un número o parte de la dirección para buscar.", botones())
                return jsonify(ok=True)

            qnorm = normalizar_texto(query)
            digits = re.sub(r"\D", "", query)
            matches = []
            servicios = homeserve.obtener_curso()

            for sid, texto in servicios.items():
                hay_coincidencia = False
                valores_total = texto
                try:
                    datos, _ = obtener_datos_servicio(sid)
                    valores_total = " ".join(str(v) for v in datos.values()) + " " + texto
                    cliente = normalizar_texto(datos.get("CLIENTE", ""))
                    domicilio = normalizar_texto(datos.get("DOMICILIO", ""))
                    telefonos = normalizar_texto(datos.get("TELEFONOS", ""))
                    poblacion = normalizar_texto(datos.get("POBLACION-PROVINCIA", ""))
                    valores_extra = " ".join(filter(None, [cliente, domicilio, telefonos, poblacion]))
                    valores_total = f"{valores_extra} {texto}"
                except Exception:
                    pass

                if qnorm and qnorm in normalizar_texto(valores_total):
                    hay_coincidencia = True
                if digits and digits in re.sub(r"\D", "", valores_total):
                    hay_coincidencia = True

                if hay_coincidencia:
                    matches.append((sid, texto))

            if not matches:
                tg_edit(chat, msg_id, f"❌ No se encontraron servicios para: <b>{query}</b>", botones())
                return jsonify(ok=True)
            if len(matches) == 1:
                mostrar_servicio(chat, msg_id, matches[0][0])
                return jsonify(ok=True)

            texto = f"🔎 <b>Resultados para:</b> {query}\n\n"
            kb = {"inline_keyboard": []}
            for sid, texto_serv in matches[:30]:
                label = formato_lista_servicio(sid, texto_serv)
                kb["inline_keyboard"].append([{"text": label, "callback_data": f"SEL_{sid}"}])
            kb["inline_keyboard"].append([{"text": "⬅️ Volver", "callback_data": "CURSO"}])
            tg_edit(chat, msg_id, texto, kb)
            return jsonify(ok=True)

        if chat in ORDENAR_STATE:
            msg_edit = ORDENAR_STATE.pop(chat)["msg_id"]
            if chat in ORDENANDO_RUTA:
                tg_send(chat, "⏳ Todavía estoy ordenando la lista anterior.")
            else:
                ORDENANDO_RUTA.add(chat)
                tg_edit(chat, msg_edit, "⏳ <b>Ordenando la ruta…</b>\nPuede tardar un minuto; te aviso al terminar.")
                threading.Thread(target=ordenar_ruta_y_avisar, args=(chat, msg_edit, text), daemon=True).start()
            tg_delete_message(chat, msg_id)
            return jsonify(ok=True)

        if chat in IMPORTAR_STATE:
            state_info = IMPORTAR_STATE.pop(chat)
            msg_edit = state_info["msg_id"]
            count = importar_ruta_desde_texto(chat, text)
            if count:
                RUTA_FECHA_STATE[chat] = datetime.now().date().isoformat()
                tg_edit(chat, msg_edit, f"✅ Ruta importada correctamente ({count} servicios)", {"inline_keyboard": [[{"text": "🧭 Ver ruta", "callback_data": "RUTA_DEL_DIA"}]]})
            else:
                tg_edit(chat, msg_edit, "❌ No se pudieron leer direcciones válidas. Reenvía una lista con una dirección por línea.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})
            tg_delete_message(chat, msg_id)
            return jsonify(ok=True)

        if chat in AJUSTAR_RUTA_STATE:
            state_info = AJUSTAR_RUTA_STATE.pop(chat)
            fecha_obj = parsear_fecha_ruta(text)
            fecha_origen = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
            if not fecha_obj:
                tg_edit(chat, state_info["msg_id"], "❌ Fecha no válida. Ejemplos: 15/10, 15/10/2026 o 'mañana'.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})
                tg_delete_message(chat, msg_id)
                return jsonify(ok=True)

            fecha_destino = fecha_obj.isoformat()
            fecha_label = formatear_fecha_ruta(fecha_obj)
            resultado = actualizar_fecha_ruta_estado(chat, fecha_destino, fecha_origen)
            if resultado["updated"]:
                tg_edit(chat, state_info["msg_id"], f"✅ Ruta ajustada para el {fecha_label}. La hora se mantiene por defecto del sistema.", {"inline_keyboard": [[{"text": "🧭 Ver ruta", "callback_data": "RUTA_DEL_DIA"}]]})
            else:
                tg_edit(chat, state_info["msg_id"], "❌ No hay servicios para ajustar en esta ruta.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})
            tg_delete_message(chat, msg_id)
            return jsonify(ok=True)

        if chat in SERV_STATE:
            msg_edit = SERV_STATE[chat]["msg_id"]
            if text.upper() == "TERMINAR":
                SERV_STATE.pop(chat)
                tg_edit(chat, msg_edit, "✅ Servicios guardados correctamente", botones_num_serv())
            else:
                add_service(chat, text)
                actual = read_services(chat)
                tg_edit(chat, msg_edit, f"✅ Guardado ✔️\n\n{actual}\n\nEscribe otro o TERMINAR", botones_num_serv())
            return jsonify(ok=True)

        if chat in USER_STATE:
            if USER_STATE[chat] == "ADD_USER":
                guardar_usuario(text)
                tg_send(chat, "✅ Usuario añadido")
                USER_STATE.pop(chat)
            elif USER_STATE[chat] == "DEL_USER":
                eliminar_usuario(text)
                tg_send(chat, "🗑 Usuario eliminado")
                USER_STATE.pop(chat)

    elif "callback_query" in data:
        cq = data["callback_query"]
        chat = cq["message"]["chat"]["id"]
        msg_id = cq["message"]["message_id"]
        action = cq["data"]

        logger.info("👉 Botón pulsado: %s", action)
        tg_answer(cq["id"])
        guardar_usuario(chat)
        limpiar_estados(chat)
        if not action.startswith("RUTA_"):
            PARAR_PRECARGA.set()  # HomeServe queda libre para lo que se acaba de pulsar

        if action == "LOGIN":
            ok = homeserve.login()
            tg_edit(chat, msg_id, "✅ Login OK" if ok else "❌ Error Login", botones())

        elif action == "REFRESH":
            total = len(homeserve.obtener())
            tg_edit(chat, msg_id, f"🔄 {total} servicios", botones())

        elif action == "WEB":
            mostrar_lista_servicios_nuevos(chat, msg_id, homeserve.obtener())

        elif action == "CURSO":
            curso = homeserve.obtener_curso()
            tg_edit(
                chat, msg_id,
                "📋 Servicios en curso" if curso else "❌ No hay servicios en curso",
                lista_curso(curso) if curso else botones()
            )

        elif action == "CAMBIAR":
            curso = homeserve.obtener_curso()
            tg_edit(
                chat, msg_id,
                "🛠 Selecciona servicio",
                lista_cambio(curso) if curso else botones()
            )

        elif action == "CAMBIAR_TODOS":
            tg_edit(chat, msg_id, "🛠 Selecciona estado para todos los servicios", botones_todos_estados())

        elif action == "BUSCAR_SERV":
            BUSCAR_STATE[chat] = {"msg_id": msg_id}
            tg_edit(chat, msg_id, "🔎 Escribe número de teléfono o parte de la dirección para buscar el servicio:\n\n(Escribe por ejemplo: 961234567 o AVENIDA DE LA CRUZ)", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "CURSO"}]]})

        elif action == "AUTO_TODOS":
            servicios = homeserve.obtener_curso()
            if not servicios:
                tg_edit(chat, msg_id, "❌ No hay servicios en curso", botones())
                return jsonify(ok=True)

            today = datetime.now().date()
            changed = 0
            skipped_not_due = 0
            skipped_no_seguimiento = 0
            no_change_needed = 0
            errors = 0
            changed_no_seguimiento = 0
            failed_no_seguimiento = 0

            with get_db() as conn:
                for sid, texto in servicios.items():
                    fecha_web = extraer_fecha_caducidad(texto)
                    if not fecha_web or fecha_web > today:
                        skipped_not_due += 1
                        continue

                    row = conn.execute("SELECT sid, estado FROM seguimiento WHERE sid=?", (sid,)).fetchone()
                    if row:
                        estado_actual = row["estado"]
                        nuevo_estado = siguiente_estado_automatico(estado_actual)
                        if nuevo_estado == estado_actual:
                            no_change_needed += 1
                            continue

                        ok, _ = homeserve.cambiar_estado(sid, nuevo_estado)
                        if ok:
                            changed += 1
                        else:
                            errors += 1
                    else:
                        # No seguimiento: intentar cambiar a estado por defecto (318)
                        skipped_no_seguimiento += 1
                        default_target = "318"
                        ok, _ = homeserve.cambiar_estado(sid, default_target)
                        if ok:
                            changed_no_seguimiento += 1
                        else:
                            failed_no_seguimiento += 1

            parts = [f"✅ Actualizados (con seguimiento): {changed}"]
            parts.append(f"✅ Actualizados (sin seguimiento): {changed_no_seguimiento}")
            parts.append(f"❎ No caducados/pendientes: {skipped_not_due}")
            parts.append(f"🟡 Sin seguimiento (intentados): {skipped_no_seguimiento}")
            parts.append(f"ℹ️ Ya en siguiente estado: {no_change_needed}")
            if failed_no_seguimiento:
                parts.append(f"⚠️ Fallos al cambiar sin seguimiento: {failed_no_seguimiento}")
            if errors:
                parts.append(f"⚠️ Errores: {errors}")

            tg_edit(chat, msg_id, "\n".join(parts), botones())

        elif action.startswith("TODOS_"):
            estado = action.split("_", 1)[1]
            servicios = homeserve.obtener_curso()
            if not servicios:
                tg_edit(chat, msg_id, "❌ No hay servicios en curso", botones())
                return jsonify(ok=True)

            ok_count = 0
            for sid in servicios:
                ok, _ = homeserve.cambiar_estado(sid, estado)
                if ok:
                    ok_count += 1

            tg_edit(chat, msg_id, f"✅ Cambiados {ok_count}/{len(servicios)} servicios al estado {estado}", botones())

        elif action.startswith("CAMSEL_"):
            sid = action.split("_")[1]
            tg_edit(chat, msg_id, f"🛠 <b>Cambiar estado del servicio</b>\n\n<b>{sid}</b>", botones_estado(sid))

        elif action.startswith("SEL_"):
            sid = action.split("_")[1]
            mostrar_servicio(chat, msg_id, sid)

        elif action.startswith("NAV_"):
            parts = action.split("_")
            if len(parts) >= 3:
                sid = parts[1]
                direction = parts[2]
                curso = homeserve.obtener_curso()
                ordered = list(curso.keys())
                if sid not in ordered:
                    tg_edit(chat, msg_id, "❌ No se encontró el servicio en la lista actual.", botones())
                else:
                    idx = ordered.index(sid)
                    if direction == "next":
                        new_idx = (idx + 1) % len(ordered)
                    else:
                        new_idx = (idx - 1) % len(ordered)
                    new_sid = ordered[new_idx]
                    mostrar_servicio(chat, msg_id, new_sid)
            else:
                tg_edit(chat, msg_id, "❌ Acción de navegación inválida", botones())

        elif action.startswith("GUARDARSERV_"):
            sid = action.split("_")[1]
            try:
                add_service(chat, sid)
                
                url = f"{BASE_URL}?w3exec=ver_servicioencurso&Servicio={sid}&Pag=1"
                r = homeserve.session.get(url, timeout=15)
                soup = BeautifulSoup(r.text, "html.parser")
                datos = {}
                for tr in soup.find_all("tr"):
                    tds = tr.find_all("td")
                    if len(tds) >= 2:
                        datos[tds[0].get_text(" ", strip=True).replace(":", "").upper()] = tds[1].get_text(" ", strip=True)

                domicilio = datos.get("DOMICILIO", "")
                poblacion = datos.get("POBLACION-PROVINCIA", "")
                direccion_completa = direccion_para_mapa(domicilio=domicilio, poblacion=poblacion)
                query_mapa = quote_plus(direccion_completa) if direccion_completa else quote_plus(f"{domicilio}, {poblacion}".strip(", "))
                gmaps_url = f"https://www.google.com/maps/search/?api=1&query={query_mapa}"
                waze_url = f"https://waze.com/ul?q={query_mapa}&navigate=yes"

                updated_kb = {
                    "inline_keyboard": [
                        [{"text": "📍 Google Maps", "url": gmaps_url}, {"text": "🚙 Waze", "url": waze_url}],
                        [{"text": "✅ Guardado con éxito", "callback_data": "NOOP"}],
                        [{"text": "⬅️ Volver", "callback_data": "CURSO"}]
                    ]
                }
                
                payload = {
                    "chat_id": chat,
                    "message_id": msg_id,
                    "reply_markup": updated_kb
                }
                tg_session.post(f"{TELEGRAM_API}/editMessageReplyMarkup", json=payload, timeout=5)

            except Exception as e:
                logger.error(f"Error al guardar servicio: {e}")


        elif action.startswith("ESTADO_"):
            _, sid, estado = action.split("_")
            ok, msg = homeserve.cambiar_estado(sid, estado)
            tg_edit(chat, msg_id, msg, botones_estado(sid))

        elif action == "NUM_SERV":
            tg_edit(chat, msg_id, "📦 Número de servicios", botones_num_serv())

        elif action == "ADD_SERV":
            SERV_STATE[chat] = {"msg_id": msg_id}
            tg_edit(chat, msg_id, "✍️ Escribe servicios.\n\nTERMINAR para acabar", botones_num_serv())

        elif action == "DEL_SERV":
            clear_services(chat)
            tg_edit(chat, msg_id, "🗑 Archivo eliminado", botones_num_serv())

        elif action == "VIEW_SERV":
            contenido = read_services(chat)
            tg_edit(chat, msg_id, contenido if contenido else "Vacío", botones_num_serv())

        elif action == "DOWN_SERV":
            contenido = leer_archivo(f"servicios_{chat}.txt")
            if contenido is not None:
                requests.post(
                    f"{TELEGRAM_API}/sendDocument",
                    data={"chat_id": chat},
                    files={"document": (f"servicios_{chat}.txt", contenido)},
                    timeout=15,
                )

        elif action == "BACK_NUM_SERV":
            tg_edit(chat, msg_id, "📦 Menú", botones())

        elif action == "SEARCH_BAREMO":
            BAREMO_STATE[chat] = {"msg_id": msg_id}
            texto_busqueda = (
                "🔍 <b>BÚSQUEDA DE BAREMOS</b>\n\n"
                "Escribe a continuación la palabra o frase que deseas buscar (ej. <i>latiguillo</i>, <i>sustitucion</i>):"
            )
            keyboard_busqueda = {
                "inline_keyboard": [
                    [{"text": "⬅️ Volver", "callback_data": "BACK_MENU"}]
                ]
            }
            tg_edit(chat, msg_id, texto_busqueda, keyboard_busqueda)

        elif action == "RUTA_DEL_DIA":
            tg_edit(chat, msg_id, *vista_ruta(chat))

        elif action.startswith(("RUTA_UP_", "RUTA_DOWN_")):
            sentido, sid = action.replace("RUTA_", "", 1).split("_", 1)
            fecha_actual = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
            if mover_orden_servicio(chat, sid, sentido.lower(), fecha=fecha_actual):
                tg_edit(chat, msg_id, *vista_ruta(chat))

        elif action.startswith("RUTA_DELSERV_"):
            sid = action.replace("RUTA_DELSERV_", "", 1)
            fecha_actual = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
            eliminar_servicio_ruta(chat, sid, fecha=fecha_actual)
            tg_edit(chat, msg_id, *vista_ruta(chat, f"🗑️ <b>{sid}</b> quitado de la ruta"))

        elif action == "RUTA_INICIO":
            tg_edit(chat, msg_id, "🕘 <b>¿A qué hora empiezas?</b>\nSe mueve toda la ruta.", {"inline_keyboard": [
                [{"text": f"{h}:00", "callback_data": f"RUTA_INICIO_{h}"} for h in (8, 9, 10, 11)],
                [{"text": f"{h}:00", "callback_data": f"RUTA_INICIO_{h}"} for h in (12, 15, 16, 17)],
                [{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}],
            ]})

        elif action.startswith("RUTA_INICIO_"):
            fecha_actual = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
            fijar_hora_inicio(chat, int(action.rsplit("_", 1)[1]), fecha=fecha_actual)
            tg_edit(chat, msg_id, *vista_ruta(chat))

        elif action == "LIMPIAR_RUTA":
            fecha_actual = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
            deleted = limpiar_ruta_dia(chat, fecha_actual)
            tg_edit(chat, msg_id, f"🧹 Ruta del día borrada. {deleted} servicios eliminados.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "BACK_MENU"}]]})

        elif action == "AJUSTAR_RUTA":
            AJUSTAR_RUTA_STATE[chat] = {"msg_id": msg_id}
            tg_edit(chat, msg_id, "📅 Ajusta la fecha de la ruta.\n\nPuedes escribir: <code>15/10</code>, <code>15/10/2026</code>, <code>hoy</code> o <code>mañana</code>\n\nLa hora se mantiene por defecto según el sistema.", {
                "inline_keyboard": [
                    [{"text": "📅 Hoy", "callback_data": "AJUSTAR_RUTA_HOY"}, {"text": "📅 Mañana", "callback_data": "AJUSTAR_RUTA_MANANA"}],
                    [{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]
                ]
            })

        elif action == "AJUSTAR_RUTA_HOY":
            fecha_origen = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
            fecha_obj = datetime.now().date()
            fecha_destino = fecha_obj.isoformat()
            resultado = actualizar_fecha_ruta_estado(chat, fecha_destino, fecha_origen)
            if resultado["updated"]:
                tg_edit(chat, msg_id, f"✅ Ruta ajustada para {etiqueta_fecha_ruta(fecha_obj)}. La hora se mantiene por defecto del sistema.", {"inline_keyboard": [[{"text": "🧭 Ver ruta", "callback_data": "RUTA_DEL_DIA"}]]})
            else:
                tg_edit(chat, msg_id, "❌ No hay servicios para ajustar en esta ruta.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})

        elif action == "AJUSTAR_RUTA_MANANA":
            fecha_origen = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
            fecha_obj = datetime.now().date() + timedelta(days=1)
            fecha_destino = fecha_obj.isoformat()
            resultado = actualizar_fecha_ruta_estado(chat, fecha_destino, fecha_origen)
            if resultado["updated"]:
                tg_edit(chat, msg_id, f"✅ Ruta ajustada para {etiqueta_fecha_ruta(fecha_obj)}. La hora se mantiene por defecto del sistema.", {"inline_keyboard": [[{"text": "🧭 Ver ruta", "callback_data": "RUTA_DEL_DIA"}]]})
            else:
                tg_edit(chat, msg_id, "❌ No hay servicios para ajustar en esta ruta.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})

        elif action == "EXPORTAR_RUTA":
            # Obtenemos el HTML real y le aplicamos el parser limpio sin candados
            try:
                r = homeserve._get_con_relogin(SERVICIOS_CURSO_URL, timeout=15)
                r.encoding = "latin-1"
                servicios = parsear_servicios_texto(r.text) or {}
            except Exception:
                servicios = {}

            rutas = []
            for sid, direccion in servicios.items():
                bloque = re.sub(r"\s+", " ", str(direccion or "")).strip()
                if bloque:
                    rutas.append((sid, bloque))
                    
            rutas_ordenadas = ordenar_ruta_servicios(rutas)
            texto = "\n".join(f"{sid}|{direccion}" for sid, direccion in rutas_ordenadas)
            
            if not texto:
                tg_edit(chat, msg_id, "❌ No hay direcciones para exportar.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})
                return jsonify(ok=True)
                
            preparar_direcciones(texto)
            tg_edit(chat, msg_id, f"📤 <b>Direcciones exportadas</b>\n👇 Toca para copiar y pégalo en Ordenar ruta:\n<pre>{esc_html(texto)}</pre>", {"inline_keyboard": [[{"text": "🧭 Ordenar ruta", "callback_data": "ORDENAR_RUTA"}], [{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})

        elif action == "IMPORTAR_RUTA":
            IMPORTAR_STATE[chat] = {"msg_id": msg_id}
            tg_edit(chat, msg_id, "📥 Envíame la lista ordenada de direcciones para importarla a la ruta del día.\n\nRegla: una dirección por línea y sin texto extra.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})

        elif action == "ORDENAR_RUTA":
            ORDENAR_STATE[chat] = {"msg_id": msg_id}
            tg_edit(chat, msg_id, ("🧭 <b>Ordenar ruta</b>\n\nPega tu lista, un servicio por línea.\n\n<b>Ejemplo:</b>\n"
                     "<pre>16124583|CALLE MAYOR 5 46980 - PATERNA\n16124590|AVENIDA DEL PUERTO 20 46023 - VALENCIA</pre>"),
                    {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})

        elif action.startswith("RUTA_TEL_"):
            try:
                payload = action.replace("RUTA_TEL_", "", 1)
                sid, idx_raw = payload.rsplit("_", 1)
                idx = int(idx_raw)
                if sid and idx >= 0:
                    WHATSAPP_TEL_STATE.setdefault(chat, {})[sid] = idx
            except Exception:
                pass

            sid = action.replace("RUTA_TEL_", "", 1).rsplit("_", 1)[0]
            fecha_actual = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
            fecha_ruta = datetime.strptime(fecha_actual, "%Y-%m-%d").date()
            with get_db() as conn:
                rows = conn.execute(
                    "SELECT sid, orden FROM ruta_diaria WHERE chat_id=? AND fecha=? AND completado=0 ORDER BY orden ASC, sid ASC",
                    (str(chat), fecha_actual),
                ).fetchall()
                row = conn.execute(
                    "SELECT orden FROM ruta_diaria WHERE chat_id=? AND sid=? AND fecha=?",
                    (str(chat), str(sid), fecha_actual),
                ).fetchone()

            orden = int((row["orden"] if row else 0) or 0)
            ids = [str(r["sid"]) for r in rows]
            prev_sid = ids[(ids.index(str(sid)) - 1) % len(ids)] if len(ids) > 1 else None
            next_sid = ids[(ids.index(str(sid)) + 1) % len(ids)] if len(ids) > 1 else None
            hora_orden = 9 + orden
            fecha_hora = f"{fecha_ruta.strftime('%d/%m/%Y')} {hora_orden:02d}:00"

            telefono_idx = WHATSAPP_TEL_STATE.get(chat, {}).get(sid, 0)
            info = generar_mensaje_cita_sid(sid, fecha_hora, telefono_preferido=extraer_numeros_telefono(datos_cita(sid)[0].get("TELEFONOS", ""))[telefono_idx] if extraer_numeros_telefono(datos_cita(sid)[0].get("TELEFONOS", "")) else None)
            if not info:
                tg_edit(chat, msg_id, f"❌ No se pudo preparar la cita para {sid}.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})
                return jsonify(ok=True)

            telefono, mensaje_final = info
            whatsapp_url = f"https://wa.me/34{telefono}?text={quote_plus(mensaje_final)}"
            tel_buttons = crear_botones_telefono(sid, telefono_idx)
            numeros = extraer_numeros_telefono(datos_cita(sid)[0].get("TELEFONOS", ""))
            cambiar_numero_btn = boton_cambiar_numero(sid, telefono_idx, len(numeros)) if len(numeros) > 1 else None

            kb = {
                "inline_keyboard": [
                    [
                        {"text": "⬅️", "callback_data": f"RUTA_CITAR_{prev_sid}" if prev_sid else "RUTA_DEL_DIA"},
                        {"text": "💬 Enviar por WhatsApp", "url": whatsapp_url},
                        {"text": "➡️", "callback_data": f"RUTA_CITAR_{next_sid}" if next_sid else "RUTA_DEL_DIA"}
                    ],
                    [{"text": f"📞 Teléfono: {telefono}", "callback_data": f"RUTA_TEL_{sid}_{telefono_idx}"}],
                    *([[cambiar_numero_btn]] if cambiar_numero_btn else []),  # sin filas vacías
                    *tel_buttons,
                    [{"text": "⬅️ Volver a ruta", "callback_data": "RUTA_DEL_DIA"}]
                ]
            }
            tg_edit(chat, msg_id, f"📞 <b>Cita lista</b>\n\n<code>{esc_html(mensaje_final)}</code>", kb)

        elif action.startswith("RUTA_CITAR_"):
            sid = action.replace("RUTA_CITAR_", "", 1)  # entero: los "RUTA_001" se cortaban
            if sid.startswith("RUTA_"):
                tg_edit(chat, msg_id, "❌ Esta línea se importó sin número de servicio, así que no puedo sacar el teléfono.\nImpórtala como <code>16124583|dirección</code>.",
                        {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})
                return jsonify(ok=True)
            fecha_actual = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
            fecha_ruta = datetime.strptime(fecha_actual, "%Y-%m-%d").date()
            with get_db() as conn:
                rows = conn.execute(
                    "SELECT sid, orden FROM ruta_diaria WHERE chat_id=? AND fecha=? AND completado=0 ORDER BY orden ASC, sid ASC",
                    (str(chat), fecha_actual),
                ).fetchall()
                row = conn.execute(
                    "SELECT orden FROM ruta_diaria WHERE chat_id=? AND sid=? AND fecha=?",
                    (str(chat), str(sid), fecha_actual),
                ).fetchone()

            orden = int((row["orden"] if row else 0) or 0)
            ids = [str(r["sid"]) for r in rows]
            prev_sid = ids[(ids.index(str(sid)) - 1) % len(ids)] if len(ids) > 1 else None
            next_sid = ids[(ids.index(str(sid)) + 1) % len(ids)] if len(ids) > 1 else None
            hora_orden = 9 + orden
            fecha_hora = f"{fecha_ruta.strftime('%d/%m/%Y')} {hora_orden:02d}:00"

            telefono_idx = WHATSAPP_TEL_STATE.get(chat, {}).get(sid, 0)
            try:
                datos, _ = datos_cita(sid)
                numeros = extraer_numeros_telefono(datos.get("TELEFONOS", ""))
                telefono_pref = numeros[telefono_idx] if numeros and telefono_idx < len(numeros) else None
            except Exception:
                telefono_pref = None

            info = generar_mensaje_cita_sid(sid, fecha_hora, telefono_preferido=telefono_pref)
            if not info:
                tg_edit(chat, msg_id, f"❌ No se pudo preparar la cita para {sid}.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})
                return jsonify(ok=True)

            telefono, mensaje_final = info
            whatsapp_url = f"https://wa.me/34{telefono}?text={quote_plus(mensaje_final)}"
            tel_buttons = crear_botones_telefono(sid, telefono_idx)
            numeros = extraer_numeros_telefono(datos.get("TELEFONOS", ""))
            cambiar_numero_btn = boton_cambiar_numero(sid, telefono_idx, len(numeros)) if len(numeros) > 1 else None

            kb = {
                "inline_keyboard": [
                    [
                        {"text": "⬅️", "callback_data": f"RUTA_CITAR_{prev_sid}" if prev_sid else "RUTA_DEL_DIA"},
                        {"text": "💬 Enviar por WhatsApp", "url": whatsapp_url},
                        {"text": "➡️", "callback_data": f"RUTA_CITAR_{next_sid}" if next_sid else "RUTA_DEL_DIA"}
                    ],
                    [{"text": f"📞 Teléfono: {telefono}", "callback_data": f"RUTA_TEL_{sid}_{telefono_idx}"}],
                    *([[cambiar_numero_btn]] if cambiar_numero_btn else []),  # sin filas vacías
                    *tel_buttons,
                    [{"text": "⬅️ Volver a ruta", "callback_data": "RUTA_DEL_DIA"}]
                ]
            }
            tg_edit(chat, msg_id, f"📞 <b>Cita lista</b>\n\n<code>{esc_html(mensaje_final)}</code>", kb)

        elif action.startswith("RUTA_CHECK_"):
            sid = action.replace("RUTA_CHECK_", "", 1)
            fecha_actual = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
            completar_ruta_diaria(chat, sid, fecha=fecha_actual)
            tg_edit(chat, msg_id, f"✅ Servicio {sid} marcado como completado en la ruta del día.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})

        elif action.startswith("RUTA_REACT_"):
            sid = action.replace("RUTA_REACT_", "", 1)
            fecha_actual = RUTA_FECHA_STATE.get(chat, datetime.now().date().isoformat())
            activar_ruta_diaria(chat, sid, fecha=fecha_actual)
            tg_edit(chat, msg_id, f"🔄 Servicio {sid} reactivado para la ruta del día.", {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "RUTA_DEL_DIA"}]]})

        elif action == "USUARIOS":
            tg_edit(chat, msg_id, "👥 Usuarios", botones_usuarios())

        elif action == "ADD_USER":
            USER_STATE[chat] = "ADD_USER"
            tg_send(chat, "Envía ID")

        elif action == "DEL_USER":
            USER_STATE[chat] = "DEL_USER"
            tg_send(chat, "Envía ID")

        elif action == "LIST_USERS":
            usuarios = "\n".join(obtener_usuarios())
            tg_edit(chat, msg_id, usuarios if usuarios else "Vacío", botones_usuarios())

        elif action.startswith("ACEPTAR_"):
            sid = action.split("_")[1]
            try:
                if not aceptar_servicio(sid):
                    tg_edit(
                        chat, msg_id, f"❌ No se pudo aceptar el servicio {sid}. Puedes volver a intentarlo.",
                        botones_servicio(sid, SERVICIOS_ACTUALES.get(sid, "")),
                    )
                else:
                    cancelar_autoaceptar(sid)
                    tg_edit(chat, msg_id, f"✅ Servicio {sid} aceptado correctamente", botones())
            except Exception as e:
                tg_edit(
                    chat, msg_id, f"❌ Error al aceptar el servicio {sid}: {e}. Puedes volver a intentarlo.",
                    botones_servicio(sid, SERVICIOS_ACTUALES.get(sid, "")),
                )

        elif action.startswith("FORZAR_"):
            sid = action.split("_", 1)[1]
            cancelar_spam_servicio(sid)
            programar_autoaceptar(sid)
            try:
                if aceptar_servicio(sid):
                    PENDIENTES_AUTOACEPTAR.discard(str(sid))
                    tg_edit(
                        chat, msg_id,
                        f"✅ Servicio {sid} aceptado correctamente.\n"
                        "⚡ Si vuelve a salir hoy, lo aceptaré solo y sin avisarte.",
                        botones(),
                    )
                else:
                    PENDIENTES_AUTOACEPTAR.add(str(sid))
                    tg_edit(
                        chat, msg_id,
                        f"⚠️ No se pudo aceptar ahora el servicio {sid}. Seguiré intentándolo automáticamente "
                        "en cada consulta, hasta que se acepte. Hoy no te volveré a avisar de este servicio.",
                        botones_servicio(sid, SERVICIOS_ACTUALES.get(sid, "")),
                    )
            except Exception as e:
                logger.error("Error al forzar aceptación del servicio %s: %s", sid, e)
                PENDIENTES_AUTOACEPTAR.add(str(sid))
                tg_edit(
                    chat, msg_id,
                    f"⚠️ Error al intentar aceptar el servicio {sid}: {e}. Seguiré intentándolo "
                    "automáticamente en cada consulta, hasta que se acepte.",
                    botones_servicio(sid, SERVICIOS_ACTUALES.get(sid, "")),
                )

        elif action.startswith("AUTOACEPTAR_"):
            sid = action.split("_", 1)[1]
            tg_edit(chat, msg_id, "⚠️ Usa «Forzar aceptar» para activar los intentos automáticos.", botones_servicio(sid, SERVICIOS_ACTUALES.get(sid, "")))

        elif action.startswith("SPAM_"):
            sid = action.split("_", 1)[1]
            cancelar_autoaceptar(sid)
            bloquear_servicio_spam(sid)
            tg_edit(
                chat, msg_id,
                f"🚫 El servicio <b>{sid}</b> se ocultará de las alertas hasta el final de hoy.",
                {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "WEB"}]]},
            )

        elif action.startswith("RECHAZAR_"):
            sid = action.split("_")[1]
            cancelar_autoaceptar(sid)
            homeserve.cambiar_estado(sid, "348")
            tg_edit(chat, msg_id, "❌ Rechazado", botones())

        elif action == "BACK_MENU":
            BAREMO_STATE.pop(chat, None)
            CITA_STATE.pop(chat, None)
            tg_edit(chat, msg_id, "🏠 Menú", botones())

    return jsonify(ok=True)

# =========================================================
# PANEL NUBE RAILWAY (SECURED)
# =========================================================

@app.route("/health")
def health():
    return jsonify(ok=True), 200


def comprobar_login():
    auth = request.authorization
    return auth and auth.username == ADMIN_USER and auth.password == ADMIN_PASS

@app.route("/")
def nube():
    if not comprobar_login():
        return ("Acceso denegado", 401, {"WWW-Authenticate": 'Basic realm="Nube Railway"'})

    archivos = listar_archivos()
    html = """
    <!doctype html>
    <html>
    <head><title>Nube Railway</title>
    <style>body{font-family:Arial;margin:40px;} button{padding:8px;} a{margin:5px;}</style>
    </head>
    <body>
    <h1>☁️ Nube Railway</h1>
    <h3>/data</h3>
    <p><button>📤 Exportar</button> <button>📥 Importar</button></p>
    <form action="/subir" method="post" enctype="multipart/form-data">
        <input type="file" name="archivo">
        <button>📥 Subir</button>
    </form>
    <hr>
    {% for archivo in archivos %}
    <p>
    📄 <b>{{archivo}}</b>
    <a href="/descargar/{{archivo}}">⬇ Descargar</a>
    <a href="/eliminar/{{archivo}}" onclick="return confirm('¿Eliminar?')">🗑 Eliminar</a>
    </p>
    {% endfor %}
    </body>
    </html>
    """
    return render_template_string(html, archivos=archivos)

@app.route("/subir", methods=["POST"])
def subir_archivo():
    if not comprobar_login():
        return "No autorizado", 401

    archivo = request.files.get("archivo")
    if archivo and archivo.filename:
        filename = secure_filename(archivo.filename)
        guardar_archivo(filename, archivo.read())

    return 'Archivo subido correctamente<br><a href="/">Volver</a>'

@app.route("/descargar/<nombre>")
def descargar_archivo(nombre):
    if not comprobar_login():
        return "No autorizado", 401
    filename = secure_filename(nombre)
    if SUPABASE_DB_URL:
        contenido = leer_archivo(filename)
        if contenido is None:
            return "Archivo no encontrado", 404
        return send_file(BytesIO(contenido), as_attachment=True, download_name=filename)
    return send_from_directory(DATA_DIR, filename, as_attachment=True)

@app.route("/eliminar/<nombre>")
def eliminar_archivo(nombre):
    if not comprobar_login():
        return "No autorizado", 401
      
    filename = secure_filename(nombre)
    if filename == "usuarios.db":
        return '❌ No puedes eliminar usuarios.db<br><a href="/">Volver</a>'

    eliminar_archivo(filename)

    return '✅ Archivo eliminado<br><a href="/">Volver</a>'

# =========================================================
# MAIN
# =========================================================

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=10000)
