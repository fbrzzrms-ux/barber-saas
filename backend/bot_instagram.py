import hashlib
import hmac
import os
import re
import time
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from supabase import Client, create_client

load_dotenv()

router = APIRouter(prefix="/webhooks/instagram", tags=["Bot Instagram"])

# Configuración desde variables de entorno (nunca hardcodeadas)
META_VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN", "cambiar_en_render")
META_APP_SECRET = os.getenv("META_APP_SECRET", "")
IG_ACCESS_TOKEN = os.getenv("IG_ACCESS_TOKEN", "")
URL_RESERVAS_WEB = os.getenv("URL_RESERVAS_WEB", "https://tu-sitio.com/index.html")
SLUG_NEGOCIO = os.getenv("SLUG_NEGOCIO", "street-legends")

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
supabase_bot: Optional[Client] = (
    create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None
)

ZONA_CHILE = ZoneInfo("America/Santiago")
HORA_APERTURA = dt_time(10, 0)
HORA_CIERRE = dt_time(21, 0)
DURACION_ESTANDAR_MIN = 60

# Sesión temporal en memoria: { ig_sender_id: { ...datos, expira_en: timestamp } }
SESIONES_IG: Dict[str, Dict[str, Any]] = {}
TTL_SEGUNDOS = 7200  # 2 horas de inactividad máxima (minimización de datos)
MAX_INTENTOS_FALLIDOS = 2


def _ahora_chile() -> datetime:
    return datetime.now(ZONA_CHILE).replace(tzinfo=None)


def _to_iso_chile(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ZONA_CHILE).isoformat()
    return dt.astimezone(ZONA_CHILE).isoformat()


def _parse_dt(val: str) -> datetime:
    dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        return dt.astimezone(ZONA_CHILE).replace(tzinfo=None)
    return dt


def _hay_cruce(ini_a: datetime, fin_a: datetime, ini_b: datetime, fin_b: datetime) -> bool:
    return ini_a < fin_b and fin_a > ini_b


def _limpiar_sesiones_vencidas() -> None:
    ahora = time.time()
    vencidas = [uid for uid, s in SESIONES_IG.items() if s.get("expira_en", 0) < ahora]
    for uid in vencidas:
        SESIONES_IG.pop(uid, None)


def _obtener_sesion(ig_sender_id: str) -> Dict[str, Any]:
    _limpiar_sesiones_vencidas()
    sesion = SESIONES_IG.get(ig_sender_id)
    if not sesion:
        sesion = {
            "ig_sender_id": ig_sender_id,
            "username": None,
            "estado": "inicio",
            "servicio": None,
            "fecha": None,
            "hora": None,
            "nombre": None,
            "telefono": None,
            "intentos_fallidos": 0,
            "expira_en": time.time() + TTL_SEGUNDOS,
        }
        SESIONES_IG[ig_sender_id] = sesion
    else:
        sesion["expira_en"] = time.time() + TTL_SEGUNDOS
    return sesion


def _resetear_flujo(sesion: Dict[str, Any]) -> None:
    sesion["estado"] = "inicio"
    sesion["servicio"] = None
    sesion["fecha"] = None
    sesion["hora"] = None
    sesion["nombre"] = None
    sesion["telefono"] = None
    sesion["intentos_fallidos"] = 0


def _validar_firma_meta(raw_body: bytes, signature_header: Optional[str]) -> bool:
    """Valida X-Hub-Signature-256 enviado por Meta."""
    if not META_APP_SECRET:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    firma_recibida = signature_header.split("=", 1)[1].strip()
    firma_calculada = hmac.new(
        META_APP_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(firma_recibida, firma_calculada)


async def obtener_username_ig(ig_sender_id: str) -> Optional[str]:
    """Obtiene el @username del remitente desde el perfil de Instagram sin preguntarle."""
    if not IG_ACCESS_TOKEN or ig_sender_id.startswith("sim_"):
        return None
    url = f"https://graph.instagram.com/v21.0/{ig_sender_id}"
    params = {"fields": "username", "access_token": IG_ACCESS_TOKEN}
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(url, params=params)
            if resp.status_code == 200:
                username = resp.json().get("username")
                return f"@{username.lstrip('@')}" if username else None
    except Exception:
        return None
    return None


async def enviar_dm_instagram(ig_sender_id: str, texto: str) -> None:
    """Envía respuesta por Instagram DM vía Graph API."""
    if not IG_ACCESS_TOKEN or ig_sender_id.startswith("sim_"):
        print(f"[SIM/NO-TOKEN IG DM -> {ig_sender_id}]: {texto}")
        return

    url = "https://graph.instagram.com/v21.0/me/messages"
    payload = {
        "recipient": {"id": ig_sender_id},
        "message": {"text": texto[:1000]},
    }
    headers = {"Authorization": f"Bearer {IG_ACCESS_TOKEN}"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            print(f"[ERROR IG DM] {resp.status_code}: {resp.text}")


# --- ADAPTADORES CON SUPABASE REAL ---
def _obtener_negocio(slug: str) -> Optional[dict]:
    if not supabase_bot:
        return None
    res = supabase_bot.table("negocios").select("*").eq("slug", slug).eq("activo", True).execute()
    return res.data[0] if res.data else None


def _obtener_primer_barbero(negocio_id: str) -> Optional[dict]:
    if not supabase_bot:
        return None
    res = (
        supabase_bot.table("barberos")
        .select("*")
        .eq("negocio_id", negocio_id)
        .eq("activo", True)
        .execute()
    )
    return res.data[0] if res.data else None


async def consultar_servicios_reales(slug: str) -> list[dict]:
    negocio = _obtener_negocio(slug)
    if not negocio:
        return []
    res = (
        supabase_bot.table("servicios")
        .select("id, nombre, precio_clp")
        .eq("negocio_id", negocio["id"])
        .eq("activo", True)
        .execute()
    )
    return [
        {"id": s["id"], "nombre": s["nombre"], "precio": s["precio_clp"]}
        for s in (res.data or [])
    ]


async def consultar_horas_libres_reales(slug: str, fecha_str: str = "hoy") -> list[str]:
    negocio = _obtener_negocio(slug)
    if not negocio:
        return []
    barbero = _obtener_primer_barbero(negocio["id"])
    if not barbero:
        return []

    ahora = _ahora_chile()
    fecha = ahora.date() if fecha_str == "hoy" else date.fromisoformat(fecha_str)

    inicio_dia = datetime.combine(fecha, HORA_APERTURA)
    fin_dia = datetime.combine(fecha, HORA_CIERRE)

    citas_res = (
        supabase_bot.table("citas")
        .select("inicio, fin, estado")
        .eq("negocio_id", negocio["id"])
        .eq("barbero_id", barbero["id"])
        .in_("estado", ["confirmada", "completada"])
        .execute()
    )
    bloqueos_res = (
        supabase_bot.table("bloqueos_horario")
        .select("inicio, fin")
        .eq("negocio_id", negocio["id"])
        .eq("barbero_id", barbero["id"])
        .execute()
    )

    ocupados = [
        (_parse_dt(c["inicio"]), _parse_dt(c["fin"])) for c in (citas_res.data or [])
    ] + [
        (_parse_dt(b["inicio"]), _parse_dt(b["fin"])) for b in (bloqueos_res.data or [])
    ]

    libres = []
    candidato = inicio_dia
    while candidato + timedelta(minutes=DURACION_ESTANDAR_MIN) <= fin_dia:
        fin_cand = candidato + timedelta(minutes=DURACION_ESTANDAR_MIN)
        ya_paso = (fecha == ahora.date() and candidato <= ahora)
        choca = any(_hay_cruce(candidato, fin_cand, o_ini, o_fin) for o_ini, o_fin in ocupados)
        if not ya_paso and not choca:
            libres.append(candidato.strftime("%H:%M"))
        candidato += timedelta(minutes=DURACION_ESTANDAR_MIN)

    return libres


async def crear_cita_real(slug: str, datos: dict) -> dict:
    negocio = _obtener_negocio(slug)
    if not negocio:
        return {"ok": False, "error": "Negocio no encontrado"}
    barbero = _obtener_primer_barbero(negocio["id"])
    if not barbero:
        return {"ok": False, "error": "Barbero no disponible"}

    negocio_id = negocio["id"]
    barbero_id = barbero["id"]
    ahora = _ahora_chile()
    h, m = map(int, datos["hora"].split(":"))
    inicio_dt = datetime.combine(ahora.date(), dt_time(h, m))
    fin_dt = inicio_dt + timedelta(minutes=DURACION_ESTANDAR_MIN)

    if inicio_dt <= ahora:
        return {"ok": False, "error": "Hora ya pasada"}

    horas_libres = await consultar_horas_libres_reales(slug, "hoy")
    if datos["hora"] not in horas_libres:
        return {"ok": False, "error": "Horario ocupado"}

    srv_res = (
        supabase_bot.table("servicios")
        .select("*")
        .eq("id", datos["servicio_id"])
        .eq("negocio_id", negocio_id)
        .execute()
    )
    precio_clp = srv_res.data[0]["precio_clp"] if srv_res.data else 0

    cliente_id = None
    tel = datos.get("telefono")
    if tel:
        cli_res = (
            supabase_bot.table("clientes")
            .select("*")
            .eq("negocio_id", negocio_id)
            .eq("telefono", tel)
            .execute()
        )
        if cli_res.data:
            cliente_id = cli_res.data[0]["id"]
        else:
            nuevo = (
                supabase_bot.table("clientes")
                .insert({
                    "negocio_id": negocio_id,
                    "nombre": datos["nombre"],
                    "telefono": tel,
                    "puntos_fidelidad": 0,
                    "total_cortes_historicos": 0,
                })
                .execute()
            )
            if nuevo.data:
                cliente_id = nuevo.data[0]["id"]

    cita_res = (
        supabase_bot.table("citas")
        .insert({
            "negocio_id": negocio_id,
            "barbero_id": barbero_id,
            "servicio_id": datos["servicio_id"],
            "cliente_id": cliente_id,
            "cliente_nombre": datos["nombre"],
            "cliente_contacto": tel,
            "inicio": _to_iso_chile(inicio_dt),
            "fin": _to_iso_chile(fin_dt),
            "canal": "instagram_ia",
            "estado": "confirmada",
            "precio_cobrado_clp": precio_clp,
            "es_corte_gratis": False,
        })
        .execute()
    )
    cita = cita_res.data[0]

    contacto_barbero = barbero.get("telefono") or negocio.get("telefono") or barbero.get("nombre")
    hora_txt = inicio_dt.strftime("%Y-%m-%d %H:%M")
    supabase_bot.table("notificaciones").insert({
        "negocio_id": negocio_id,
        "cita_id": cita["id"],
        "destinatario_rol": "barbero",
        "destinatario_contacto": contacto_barbero,
        "evento": "nueva_reserva",
        "mensaje": f"[IG Bot] Nueva cita (instagram_ia) para {hora_txt}: {datos['nombre']} - {datos['servicio_nombre']}.",
        "programada_para": _to_iso_chile(ahora),
        "estado": "enviada",
    }).execute()

    return {"ok": True, "id": cita["id"]}


def _extraer_telefono(texto: str) -> Optional[str]:
    limpio = re.sub(r"[^\d+]", "", texto)
    digitos = re.sub(r"\D", "", limpio)
    if len(digitos) >= 8:
        return limpio
    return None


def _extraer_hora(texto: str) -> Optional[str]:
    match = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", texto)
    if match:
        return f"{int(match.group(1)):02d}:{match.group(2)}"
    match_h = re.search(r"\b([01]?\d|2[0-3])\s*(?:hrs?|h)\b", texto.lower())
    if match_h:
        return f"{int(match_h.group(1)):02d}:00"
    return None


async def procesar_mensaje_bot(ig_sender_id: str, texto_usuario: str) -> str:
    sesion = _obtener_sesion(ig_sender_id)
    if not sesion["username"]:
        sesion["username"] = await obtener_username_ig(ig_sender_id)

    msg = (texto_usuario or "").strip()
    msg_low = msg.lower()

    if msg_low in {"web", "link", "sitio", "pagina", "página"}:
        _resetear_flujo(sesion)
        return (
            "Aquí tienes el enlace directo para agendar en nuestra web:\n"
            f"{URL_RESERVAS_WEB}\n\n"
            "Cuando quieras volver a chatear por aquí, escríbeme 'hola'."
        )

    if sesion["estado"] == "inicio":
        if any(p in msg_low for p in ["hola", "buenas", "info", "menu", "menú", "ayuda", "hora", "agendar", "reservar", "corte", "precio"]):
            servicios = await consultar_servicios_reales(SLUG_NEGOCIO)
            lista_srv = "\n".join([f"• {s['nombre']} (${s['precio']:,})".replace(",", ".") for s in servicios])
            sesion["estado"] = "eligiendo_servicio"
            return (
                "¡Hola! Bienvenido a Street Legends Barber Home Studio 💈\n"
                "Puedo ayudarte a agendar tu hora por aquí mismo.\n\n"
                f"Servicios disponibles:\n{lista_srv}\n\n"
                "¿Cuál servicio te gustaría? (O escribe 'web' si prefieres el sitio)."
            )

    if sesion["estado"] == "eligiendo_servicio":
        servicios = await consultar_servicios_reales(SLUG_NEGOCIO)
        elegido = next(
            (s for s in servicios if s["nombre"].lower() in msg_low or any(w in msg_low for w in s["nombre"].lower().split() if len(w) > 3)),
            None,
        )
        if elegido:
            sesion["servicio"] = elegido
            sesion["estado"] = "eligiendo_hora"
            sesion["intentos_fallidos"] = 0
            horas = await consultar_horas_libres_reales(SLUG_NEGOCIO, "hoy")
            horas_txt = ", ".join(horas) if horas else "sin cupos hoy"
            return (
                f"Perfecto, elegiste *{elegido['nombre']}*.\n"
                f"Bloques libres de referencia: {horas_txt}\n"
                "¿Qué hora te acomoda? (Ejemplo: 15:00)"
            )

    if sesion["estado"] == "eligiendo_hora":
        hora = _extraer_hora(msg)
        if hora:
            sesion["hora"] = hora
            sesion["estado"] = "pidiendo_datos"
            sesion["intentos_fallidos"] = 0
            return (
                f"Anotada la hora *{hora}*.\n"
                "Para registrar tu reserva, indícame tu *nombre* y *teléfono* (ej: Matías, +56912345678)."
            )

    if sesion["estado"] == "pidiendo_datos":
        tel = _extraer_telefono(msg)
        nombre_candidato = re.split(r",|\d", msg)[0].strip()
        if tel and len(nombre_candidato) >= 2:
            sesion["nombre"] = nombre_candidato
            sesion["telefono"] = tel
            sesion["estado"] = "confirmando"
            sesion["intentos_fallidos"] = 0
            srv = sesion["servicio"]["nombre"] if sesion["servicio"] else "Servicio"
            ig_txt = f"\nInstagram: {sesion['username']}" if sesion["username"] else ""
            return (
                "Confirma por favor los datos de tu cita:\n"
                f"• Servicio: {srv}\n"
                f"• Hora: {sesion['hora']}\n"
                f"• Nombre: {sesion['nombre']}\n"
                f"• Teléfono: {sesion['telefono']}{ig_txt}\n\n"
                "Responde *SI* para confirmar o *NO* para cancelar."
            )

    if sesion["estado"] == "confirmando":
        if msg_low in {"si", "sí", "confirmo", "dale", "ok"}:
            srv = sesion["servicio"] or {"id": "general", "nombre": "Servicio"}
            resultado = await crear_cita_real(
                SLUG_NEGOCIO,
                {
                    "canal": "instagram_ia",
                    "servicio_id": srv["id"],
                    "servicio_nombre": srv["nombre"],
                    "hora": sesion["hora"],
                    "nombre": sesion["nombre"],
                    "telefono": sesion["telefono"],
                    "ig_username": sesion["username"],
                    "ig_sender_id": ig_sender_id,
                },
            )
            _resetear_flujo(sesion)
            if resultado.get("ok"):
                return "¡Listo! Tu reserva quedó agendada ✂️🔥. Si necesitas reagendar o cancelar, avísanos con anticipación."
            return "Ups, ese bloque se acaba de ocupar. Escribe 'hola' para ver otras horas o usa la web."
        if msg_low in {"no", "cancelar"}:
            _resetear_flujo(sesion)
            return "Reserva cancelada. Si quieres intentar con otro horario, escríbeme 'hola'."

    sesion["intentos_fallidos"] += 1
    if sesion["intentos_fallidos"] >= MAX_INTENTOS_FALLIDOS:
        _resetear_flujo(sesion)
        return (
            "No logré entenderte esta vez para no equivocarme con tu hora 😅.\n"
            f"Puedes agendar rápido aquí: {URL_RESERVAS_WEB}"
        )

    return "Disculpa, no te entendí bien. ¿Me lo puedes repetir de forma simple o escribir 'web' para ir al sitio de reservas?"


@router.get("")
async def verificar_webhook(
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
):
    if hub_mode == "subscribe" and hub_verify_token == META_VERIFY_TOKEN and hub_challenge:
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Verificación de webhook inválida")


@router.post("")
async def recibir_webhook_instagram(
    request: Request,
    x_hub_signature_256: Optional[str] = Header(default=None),
):
    raw_body = await request.body()
    if not _validar_firma_meta(raw_body, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Firma inválida")

    payload = await request.json()

    for entry in payload.get("entry", []):
        for messaging in entry.get("messaging", []):
            sender_id = (messaging.get("sender") or {}).get("id")
            message = messaging.get("message") or {}
            if not sender_id or message.get("is_echo"):
                continue
            texto = message.get("text")
            if texto:
                respuesta = await procesar_mensaje_bot(str(sender_id), str(texto))
                await enviar_dm_instagram(str(sender_id), respuesta)

    return {"status": "ok"}