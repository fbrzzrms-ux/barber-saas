import os
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo
from typing import Optional, Literal
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError("Faltan SUPABASE_URL o SUPABASE_KEY en el archivo .env")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

app = FastAPI(
    title="Barber SaaS API",
    description="Backend multi-tenant para barberías con reservas omnicanal, fidelización y notificaciones",
    version="0.7.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

ZONA_CHILE = ZoneInfo("America/Santiago")
HORA_APERTURA = time(10, 0)
HORA_CIERRE = time(21, 0)
PASO_MINUTOS = 60
DURACION_ESTANDAR_MIN = 60
MARGEN_ANTICIPACION_MIN = 15
PRECIO_LIMPIEZA_FACIAL = 12000
SERVICIO_LIMPIEZA_ID_VIRTUAL = "virtual-limpieza-facial"


def _ahora_chile() -> datetime:
    return datetime.now(ZONA_CHILE).replace(tzinfo=None)


def _to_iso_chile(dt: datetime) -> str:
    """Garantiza que todo datetime enviado a Supabase (timestamptz) lleve el offset de Chile."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ZONA_CHILE).isoformat()
    return dt.astimezone(ZONA_CHILE).isoformat()


def _parse_dt(val: str) -> datetime:
    """Convierte cualquier timestamp de Supabase a hora local de Chile (naive para lógica interna)."""
    dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        return dt.astimezone(ZONA_CHILE).replace(tzinfo=None)
    return dt


class CrearCitaRequest(BaseModel):
    negocio_slug: str
    barbero_id: str
    servicio_id: str
    cliente_nombre: str
    cliente_contacto: Optional[str] = None
    inicio: datetime
    canal: Literal["web", "instagram_ia", "presencial"] = "web"


class CompletarCitaRequest(BaseModel):
    trajo_amigo: bool = False


class CancelarCitaRequest(BaseModel):
    motivo: Optional[str] = None


class CrearBloqueoRequest(BaseModel):
    negocio_slug: str
    barbero_id: str
    inicio: datetime
    fin: Optional[datetime] = None
    motivo: Optional[str] = "Bloqueo desde panel"


class BloquearDiaRequest(BaseModel):
    negocio_slug: str
    barbero_id: str
    fecha: date
    motivo: Optional[str] = "Agenda bloqueada por hoy"


def _obtener_negocio_por_slug(slug: str) -> dict:
    res = supabase.table("negocios").select("*").eq("slug", slug).eq("activo", True).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Barbería no encontrada")
    return res.data[0]


def _obtener_barbero_negocio(negocio_id: str, barbero_id: str) -> dict:
    res = (
        supabase.table("barberos")
        .select("*")
        .eq("id", barbero_id)
        .eq("negocio_id", negocio_id)
        .execute()
    )
    if not res.data:
        raise HTTPException(status_code=404, detail="Barbero no encontrado en este negocio")
    return res.data[0]


def _hay_cruce(inicio_a: datetime, fin_a: datetime, inicio_b: datetime, fin_b: datetime) -> bool:
    return inicio_a < fin_b and fin_a > inicio_b


def _generar_slots_dia(fecha: Optional[date] = None) -> list[str]:
    dia_base = fecha or _ahora_chile().date()
    slots = []
    candidato = datetime.combine(dia_base, HORA_APERTURA)
    cierre = datetime.combine(dia_base, HORA_CIERRE)
    while candidato + timedelta(minutes=PASO_MINUTOS) <= cierre:
        slots.append(candidato.strftime("%H:%M"))
        candidato += timedelta(minutes=PASO_MINUTOS)
    return slots


def _obtener_citas_activas_fecha(negocio_id: str, barbero_id: str, fecha: date) -> list[tuple[datetime, datetime]]:
    inicio_dia = datetime.combine(fecha, HORA_APERTURA)
    fin_dia = datetime.combine(fecha, HORA_CIERRE)

    citas_res = (
        supabase.table("citas")
        .select("inicio, fin, estado")
        .eq("negocio_id", negocio_id)
        .eq("barbero_id", barbero_id)
        .in_("estado", ["confirmada", "completada"])
        .execute()
    )

    citas_ocupadas: list[tuple[datetime, datetime]] = []
    for c in citas_res.data:
        c_ini = _parse_dt(c["inicio"])
        c_fin = _parse_dt(c["fin"])
        if c_ini.date() == fecha or _hay_cruce(inicio_dia, fin_dia, c_ini, c_fin):
            citas_ocupadas.append((c_ini, c_fin))
    return citas_ocupadas


def _obtener_bloqueos_fecha(negocio_id: str, barbero_id: str, fecha: date) -> list[tuple[datetime, datetime]]:
    inicio_dia = datetime.combine(fecha, HORA_APERTURA)
    fin_dia = datetime.combine(fecha, HORA_CIERRE)

    bloqueos_res = (
        supabase.table("bloqueos_horario")
        .select("inicio, fin")
        .eq("negocio_id", negocio_id)
        .eq("barbero_id", barbero_id)
        .execute()
    )

    bloqueos_ocupados: list[tuple[datetime, datetime]] = []
    for b in bloqueos_res.data:
        b_ini = _parse_dt(b["inicio"])
        b_fin = _parse_dt(b["fin"])
        if b_ini.date() == fecha or _hay_cruce(inicio_dia, fin_dia, b_ini, b_fin):
            bloqueos_ocupados.append((b_ini, b_fin))
    return bloqueos_ocupados


def _normalizar_servicios(negocio_id: str, servicios_db: list) -> list:
    normalizados = []
    tiene_limpieza = False

    for srv in servicios_db:
        item = dict(srv)
        item["duracion_min"] = DURACION_ESTANDAR_MIN
        if (item.get("nombre") or "").strip().lower() == "limpieza facial":
            tiene_limpieza = True
        normalizados.append(item)

    if not tiene_limpieza:
        normalizados.append({
            "id": SERVICIO_LIMPIEZA_ID_VIRTUAL,
            "negocio_id": negocio_id,
            "nombre": "Limpieza facial",
            "duracion_min": DURACION_ESTANDAR_MIN,
            "precio_clp": PRECIO_LIMPIEZA_FACIAL,
            "activo": True
        })

    return normalizados


def _resolver_servicio(negocio_id: str, servicio_id: str) -> dict:
    if servicio_id == SERVICIO_LIMPIEZA_ID_VIRTUAL:
        existente = (
            supabase.table("servicios")
            .select("*")
            .eq("negocio_id", negocio_id)
            .ilike("nombre", "limpieza facial")
            .execute()
        )
        if existente.data:
            srv = dict(existente.data[0])
            srv["duracion_min"] = DURACION_ESTANDAR_MIN
            return srv

        insertado = (
            supabase.table("servicios")
            .insert({
                "negocio_id": negocio_id,
                "nombre": "Limpieza facial",
                "duracion_min": DURACION_ESTANDAR_MIN,
                "precio_clp": PRECIO_LIMPIEZA_FACIAL,
                "activo": True
            })
            .execute()
        )
        if insertado.data:
            srv = dict(insertado.data[0])
            srv["duracion_min"] = DURACION_ESTANDAR_MIN
            return srv

        return {
            "id": None,
            "negocio_id": negocio_id,
            "nombre": "Limpieza facial",
            "duracion_min": DURACION_ESTANDAR_MIN,
            "precio_clp": PRECIO_LIMPIEZA_FACIAL,
            "activo": True
        }

    srv_res = supabase.table("servicios").select("*").eq("id", servicio_id).eq("negocio_id", negocio_id).execute()
    if not srv_res.data:
        raise HTTPException(status_code=404, detail="Servicio no encontrado")
    srv = dict(srv_res.data[0])
    srv["duracion_min"] = DURACION_ESTANDAR_MIN
    return srv


def _registrar_notificacion(
    negocio_id: str,
    cita_id: Optional[str],
    destinatario_rol: Literal["barbero", "cliente"],
    destinatario_contacto: Optional[str],
    evento: Literal["nueva_reserva", "reserva_urgente", "recordatorio_1h", "cancelacion", "fade_14_dias"],
    mensaje: str,
    programada_para: Optional[datetime] = None,
    estado: Literal["pendiente", "enviada"] = "pendiente",
    canal_destino: Literal["instagram_bot", "whatsapp_barbero"] = "instagram_bot"
) -> dict:
    prog = _to_iso_chile(programada_para or _ahora_chile())
    res = (
        supabase.table("notificaciones")
        .insert({
            "negocio_id": negocio_id,
            "cita_id": cita_id,
            "destinatario_rol": destinatario_rol,
            "destinatario_contacto": destinatario_contacto,
            "evento": evento,
            "mensaje": mensaje,
            "programada_para": prog,
            "estado": estado
        })
        .execute()
    )
    row = dict(res.data[0])
    row["canal_destino"] = canal_destino
    return row


@app.get("/")
def health_check():
    return {
        "status": "ok",
        "mensaje": "Servidor Barber SaaS funcionando al 100%",
        "hora_chile": _to_iso_chile(_ahora_chile())
    }


@app.get("/test-db")
def test_database():
    try:
        respuesta = supabase.table("negocios").select("*").execute()
        return {
            "conexion": "exitosa",
            "negocios_registrados": len(respuesta.data),
            "datos": respuesta.data
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/negocio/{slug}/info")
def obtener_info_negocio(slug: str):
    negocio = _obtener_negocio_por_slug(slug)
    negocio_id = negocio["id"]

    barberos = supabase.table("barberos").select("*").eq("negocio_id", negocio_id).eq("activo", True).execute().data
    servicios_raw = supabase.table("servicios").select("*").eq("negocio_id", negocio_id).eq("activo", True).execute().data
    servicios = _normalizar_servicios(negocio_id, servicios_raw)

    return {
        "negocio": negocio,
        "barberos": barberos,
        "servicios": servicios
    }


@app.get("/disponibilidad")
def obtener_disponibilidad(
    slug: str = Query(...),
    barbero_id: str = Query(...),
    servicio_id: str = Query(...),
    fecha: date = Query(..., description="Formato YYYY-MM-DD")
):
    negocio = _obtener_negocio_por_slug(slug)
    negocio_id = negocio["id"]

    servicio = _resolver_servicio(negocio_id, servicio_id)
    duracion_min = DURACION_ESTANDAR_MIN

    ahora = _ahora_chile()
    if fecha < ahora.date():
        return {
            "negocio": negocio["nombre"],
            "fecha": fecha.isoformat(),
            "servicio": servicio["nombre"],
            "duracion_min": duracion_min,
            "horarios_disponibles": [],
            "sin_atencion_hoy": False,
            "fecha_pasada": True,
            "mensaje_guia": "Horario inválido: esa fecha ya pasó. Elige una hora de la fecha actual o de un día próximo."
        }

    inicio_dia = datetime.combine(fecha, HORA_APERTURA)
    fin_dia = datetime.combine(fecha, HORA_CIERRE)

    citas_ocupadas = _obtener_citas_activas_fecha(negocio_id, barbero_id, fecha)
    bloqueos_ocupados = _obtener_bloqueos_fecha(negocio_id, barbero_id, fecha)
    ocupados = citas_ocupadas + bloqueos_ocupados

    slots_disponibles = []
    candidato = inicio_dia

    while candidato + timedelta(minutes=duracion_min) <= fin_dia:
        fin_candidato = candidato + timedelta(minutes=duracion_min)
        ya_paso = (fecha == ahora.date() and candidato <= ahora)
        chocando = any(_hay_cruce(candidato, fin_candidato, occ_ini, occ_fin) for occ_ini, occ_fin in ocupados)
        if not ya_paso and not chocando:
            slots_disponibles.append(candidato.strftime("%H:%M"))
        candidato += timedelta(minutes=PASO_MINUTOS)

    slots_totales = _generar_slots_dia(fecha)
    bloques_sin_cita_bloqueados = 0
    for s in slots_totales:
        h, m = map(int, s.split(":"))
        s_ini = datetime.combine(fecha, time(h, m))
        s_fin = s_ini + timedelta(minutes=PASO_MINUTOS)
        tiene_cita = any(_hay_cruce(s_ini, s_fin, c_ini, c_fin) for c_ini, c_fin in citas_ocupadas)
        tiene_bloqueo = any(_hay_cruce(s_ini, s_fin, b_ini, b_fin) for b_ini, b_fin in bloqueos_ocupados)
        if not tiene_cita and tiene_bloqueo:
            bloques_sin_cita_bloqueados += 1

    sin_atencion_hoy = (
        len(slots_disponibles) == 0
        and bloques_sin_cita_bloqueados > 0
    )

    return {
        "negocio": negocio["nombre"],
        "fecha": fecha.isoformat(),
        "servicio": servicio["nombre"],
        "duracion_min": duracion_min,
        "horarios_disponibles": slots_disponibles,
        "sin_atencion_hoy": sin_atencion_hoy,
        "fecha_pasada": False
    }


@app.get("/citas/dia")
def listar_citas_dia(
    slug: str = Query(...),
    fecha: date = Query(..., description="Formato YYYY-MM-DD")
):
    negocio = _obtener_negocio_por_slug(slug)
    inicio_dia_iso = _to_iso_chile(datetime.combine(fecha, time(0, 0)))
    fin_dia_iso = _to_iso_chile(datetime.combine(fecha, time(23, 59, 59)))

    citas = (
        supabase.table("citas")
        .select("*")
        .eq("negocio_id", negocio["id"])
        .gte("inicio", inicio_dia_iso)
        .lte("inicio", fin_dia_iso)
        .order("inicio", desc=False)
        .execute()
        .data
    )

    servicios_db = supabase.table("servicios").select("id, nombre").eq("negocio_id", negocio["id"]).execute().data
    mapa_servicios = {s["id"]: s["nombre"] for s in servicios_db}

    citas_enriquecidas = []
    for c in citas:
        item = dict(c)
        c_ini = _parse_dt(c["inicio"])
        c_fin = _parse_dt(c["fin"])
        item["inicio"] = _to_iso_chile(c_ini)
        item["fin"] = _to_iso_chile(c_fin)
        item["servicio_nombre"] = mapa_servicios.get(c.get("servicio_id"), "Servicio")
        citas_enriquecidas.append(item)

    return {"fecha": fecha.isoformat(), "citas": citas_enriquecidas}


@app.get("/bloqueos")
def listar_bloqueos_dia(
    slug: str = Query(...),
    fecha: date = Query(..., description="Formato YYYY-MM-DD")
):
    negocio = _obtener_negocio_por_slug(slug)
    inicio_dia = datetime.combine(fecha, time(0, 0))
    fin_dia = datetime.combine(fecha, time(23, 59, 59))

    bloqueos_raw = (
        supabase.table("bloqueos_horario")
        .select("*")
        .eq("negocio_id", negocio["id"])
        .order("inicio", desc=False)
        .execute()
        .data
    )

    bloqueos_dia = []
    for b in bloqueos_raw:
        b_ini = _parse_dt(b["inicio"])
        b_fin = _parse_dt(b["fin"])
        if _hay_cruce(inicio_dia, fin_dia, b_ini, b_fin):
            item = dict(b)
            item["inicio"] = _to_iso_chile(b_ini)
            item["fin"] = _to_iso_chile(b_fin)
            bloqueos_dia.append(item)

    return {"fecha": fecha.isoformat(), "bloqueos": bloqueos_dia}


@app.post("/bloqueos")
def crear_bloqueo(payload: CrearBloqueoRequest):
    negocio = _obtener_negocio_por_slug(payload.negocio_slug)
    negocio_id = negocio["id"]
    _obtener_barbero_negocio(negocio_id, payload.barbero_id)

    inicio_dt = (
        payload.inicio.astimezone(ZONA_CHILE).replace(tzinfo=None)
        if payload.inicio.tzinfo
        else payload.inicio
    )
    fin_dt = (
        (payload.fin.astimezone(ZONA_CHILE).replace(tzinfo=None) if payload.fin.tzinfo else payload.fin)
        if payload.fin
        else inicio_dt + timedelta(minutes=PASO_MINUTOS)
    )

    res = (
        supabase.table("bloqueos_horario")
        .insert({
            "negocio_id": negocio_id,
            "barbero_id": payload.barbero_id,
            "inicio": _to_iso_chile(inicio_dt),
            "fin": _to_iso_chile(fin_dt),
            "motivo": payload.motivo or "Bloqueo desde panel"
        })
        .execute()
    )
    return {"mensaje": "Bloqueo creado", "bloqueo": res.data[0]}


@app.post("/bloqueos/dia-completo")
def bloquear_resto_dia(payload: BloquearDiaRequest):
    # Bloquea todos los horarios libres del día respetando únicamente las citas ya agendadas.
    negocio = _obtener_negocio_por_slug(payload.negocio_slug)
    negocio_id = negocio["id"]
    _obtener_barbero_negocio(negocio_id, payload.barbero_id)

    citas_ocupadas = _obtener_citas_activas_fecha(negocio_id, payload.barbero_id, payload.fecha)
    bloqueos_ocupados = _obtener_bloqueos_fecha(negocio_id, payload.barbero_id, payload.fecha)

    nuevos_bloqueos = []
    for hora_str in _generar_slots_dia(payload.fecha):
        h, m = map(int, hora_str.split(":"))
        slot_ini = datetime.combine(payload.fecha, time(h, m))
        slot_fin = slot_ini + timedelta(minutes=PASO_MINUTOS)

        tiene_cita = any(_hay_cruce(slot_ini, slot_fin, c_ini, c_fin) for c_ini, c_fin in citas_ocupadas)
        if tiene_cita:
            continue

        ya_bloqueado = any(_hay_cruce(slot_ini, slot_fin, b_ini, b_fin) for b_ini, b_fin in bloqueos_ocupados)
        if not ya_bloqueado:
            nuevos_bloqueos.append({
                "negocio_id": negocio_id,
                "barbero_id": payload.barbero_id,
                "inicio": _to_iso_chile(slot_ini),
                "fin": _to_iso_chile(slot_fin),
                "motivo": payload.motivo or "Agenda bloqueada por hoy"
            })
            bloqueos_ocupados.append((slot_ini, slot_fin))

    insertados = []
    if nuevos_bloqueos:
        res = supabase.table("bloqueos_horario").insert(nuevos_bloqueos).execute()
        insertados = res.data or []

    return {
        "mensaje": "Día bloqueado (se respetaron las reservas agendadas)",
        "fecha": payload.fecha.isoformat(),
        "bloqueados": len(insertados),
        "dia_bloqueado_completo": True
    }


@app.delete("/bloqueos/{bloqueo_id}")
def eliminar_bloqueo(bloqueo_id: str):
    res = supabase.table("bloqueos_horario").delete().eq("id", bloqueo_id).execute()
    return {"mensaje": "Bloqueo eliminado", "bloqueo_id": bloqueo_id, "eliminados": len(res.data or [])}


@app.post("/citas")
def crear_cita(payload: CrearCitaRequest):
    negocio = _obtener_negocio_por_slug(payload.negocio_slug)
    negocio_id = negocio["id"]

    servicio = _resolver_servicio(negocio_id, payload.servicio_id)
    barbero_data = _obtener_barbero_negocio(negocio_id, payload.barbero_id)
    nombre_barbero = barbero_data.get("nombre") or "Barbero"
    contacto_whatsapp_barbero = (
        barbero_data.get("telefono")
        or barbero_data.get("whatsapp")
        or negocio.get("telefono")
        or nombre_barbero
    )

    inicio_dt = (
        payload.inicio.astimezone(ZONA_CHILE).replace(tzinfo=None)
        if payload.inicio.tzinfo
        else payload.inicio
    )
    fin_dt = inicio_dt + timedelta(minutes=DURACION_ESTANDAR_MIN)

    ahora = _ahora_chile()
    if inicio_dt <= ahora:
        raise HTTPException(
            status_code=400,
            detail="Horario inválido: esa fecha u hora ya pasó. Elige una hora disponible de la fecha actual o posterior."
        )

    es_reserva_urgente = (inicio_dt - ahora) <= timedelta(minutes=MARGEN_ANTICIPACION_MIN)

    if inicio_dt.time() < HORA_APERTURA or fin_dt.time() > HORA_CIERRE:
        raise HTTPException(status_code=400, detail="La cita está fuera del horario de atención (10:00 - 21:00)")

    citas_existentes = _obtener_citas_activas_fecha(negocio_id, payload.barbero_id, inicio_dt.date())
    for c_ini, c_fin in citas_existentes:
        if _hay_cruce(inicio_dt, fin_dt, c_ini, c_fin):
            raise HTTPException(status_code=409, detail="Ese bloque horario ya está ocupado")

    bloqueos_existentes = _obtener_bloqueos_fecha(negocio_id, payload.barbero_id, inicio_dt.date())
    for b_ini, b_fin in bloqueos_existentes:
        if _hay_cruce(inicio_dt, fin_dt, b_ini, b_fin):
            raise HTTPException(status_code=409, detail="El barbero no está atendiendo en ese bloque horario")

    cliente_id = None
    es_corte_gratis = False
    cliente_actual = None

    if payload.cliente_contacto:
        buscar = (
            supabase.table("clientes")
            .select("*")
            .eq("negocio_id", negocio_id)
            .eq("telefono", payload.cliente_contacto)
            .execute()
        )
        if buscar.data:
            cliente_actual = buscar.data[0]
            cliente_id = cliente_actual["id"]
        else:
            nuevo_cli = (
                supabase.table("clientes")
                .insert({
                    "negocio_id": negocio_id,
                    "nombre": payload.cliente_nombre,
                    "telefono": payload.cliente_contacto,
                    "puntos_fidelidad": 0,
                    "total_cortes_historicos": 0
                })
                .execute()
            )
            cliente_actual = nuevo_cli.data[0]
            cliente_id = cliente_actual["id"]

    if cliente_actual and cliente_actual.get("puntos_fidelidad", 0) >= negocio["cortes_para_premio"]:
        es_corte_gratis = True

    precio_a_cobrar = 0 if es_corte_gratis else servicio["precio_clp"]

    cita_insertada = (
        supabase.table("citas")
        .insert({
            "negocio_id": negocio_id,
            "barbero_id": payload.barbero_id,
            "servicio_id": servicio.get("id"),
            "cliente_id": cliente_id,
            "cliente_nombre": payload.cliente_nombre,
            "cliente_contacto": payload.cliente_contacto,
            "inicio": _to_iso_chile(inicio_dt),
            "fin": _to_iso_chile(fin_dt),
            "canal": payload.canal,
            "estado": "confirmada",
            "precio_cobrado_clp": precio_a_cobrar,
            "es_corte_gratis": es_corte_gratis
        })
        .execute()
    )
    cita = dict(cita_insertada.data[0])
    cita["inicio"] = _to_iso_chile(inicio_dt)
    cita["fin"] = _to_iso_chile(fin_dt)

    hora_str = inicio_dt.strftime("%Y-%m-%d %H:%M")
    aviso_1h = inicio_dt - timedelta(hours=1)

    notif_cliente = _registrar_notificacion(
        negocio_id=negocio_id,
        cita_id=cita["id"],
        destinatario_rol="cliente",
        destinatario_contacto=payload.cliente_contacto,
        evento="nueva_reserva",
        mensaje=f"[IG Bot] Reserva confirmada en {negocio['nombre']} con {nombre_barbero} para {hora_str} ({servicio['nombre']}).",
        estado="enviada",
        canal_destino="instagram_bot"
    )

    evento_barbero = "reserva_urgente" if es_reserva_urgente else "nueva_reserva"
    prefijo_urgente = "URGENTE (próximos 15 min) · " if es_reserva_urgente else ""

    notif_barbero = _registrar_notificacion(
        negocio_id=negocio_id,
        cita_id=cita["id"],
        destinatario_rol="barbero",
        destinatario_contacto=contacto_whatsapp_barbero,
        evento=evento_barbero,
        mensaje=f"[WhatsApp] {prefijo_urgente}Nueva cita ({payload.canal}) para {hora_str}: {payload.cliente_nombre} - {servicio['nombre']}.",
        estado="enviada",
        canal_destino="whatsapp_barbero"
    )

    _registrar_notificacion(
        negocio_id=negocio_id,
        cita_id=cita["id"],
        destinatario_rol="cliente",
        destinatario_contacto=payload.cliente_contacto,
        evento="recordatorio_1h",
        mensaje=f"[IG Bot] Recordatorio: en 1 hora ({inicio_dt.strftime('%H:%M')}) es tu cita con {nombre_barbero} en {negocio['nombre']}.",
        programada_para=aviso_1h,
        estado="pendiente",
        canal_destino="instagram_bot"
    )
    _registrar_notificacion(
        negocio_id=negocio_id,
        cita_id=cita["id"],
        destinatario_rol="barbero",
        destinatario_contacto=contacto_whatsapp_barbero,
        evento="recordatorio_1h",
        mensaje=f"[WhatsApp] Recordatorio: en 1 hora ({inicio_dt.strftime('%H:%M')}) tienes cita con {payload.cliente_nombre} ({servicio['nombre']}).",
        programada_para=aviso_1h,
        estado="pendiente",
        canal_destino="whatsapp_barbero"
    )

    return {
        "mensaje": "Cita agendada con éxito",
        "es_corte_gratis": es_corte_gratis,
        "reserva_urgente": es_reserva_urgente,
        "precio_clp": precio_a_cobrar,
        "cita": cita,
        "notificaciones_generadas": [notif_cliente, notif_barbero]
    }


@app.patch("/citas/{cita_id}/cancelar")
def cancelar_cita(cita_id: str, payload: CancelarCitaRequest = CancelarCitaRequest()):
    cita_res = supabase.table("citas").select("*").eq("id", cita_id).execute()
    if not cita_res.data:
        raise HTTPException(status_code=404, detail="Cita no encontrada")
    cita = cita_res.data[0]

    if cita["estado"] == "cancelada":
        raise HTTPException(status_code=400, detail="La cita ya estaba cancelada")

    supabase.table("citas").update({"estado": "cancelada"}).eq("id", cita_id).execute()

    neg_res = supabase.table("negocios").select("*").eq("id", cita["negocio_id"]).execute()
    neg_data = neg_res.data[0] if neg_res.data else {}
    nombre_negocio = neg_data.get("nombre") or "Barbería"

    barb_res = supabase.table("barberos").select("*").eq("id", cita["barbero_id"]).execute()
    barb_data = barb_res.data[0] if barb_res.data else {}
    nombre_barbero = barb_data.get("nombre") or "Barbero"
    contacto_whatsapp_barbero = (
        barb_data.get("telefono")
        or barb_data.get("whatsapp")
        or neg_data.get("telefono")
        or nombre_barbero
    )

    hora_str = _parse_dt(cita["inicio"]).strftime("%Y-%m-%d %H:%M")
    detalle_motivo = f" Motivo: {payload.motivo}" if payload.motivo else ""

    n_cli = _registrar_notificacion(
        negocio_id=cita["negocio_id"],
        cita_id=cita_id,
        destinatario_rol="cliente",
        destinatario_contacto=cita.get("cliente_contacto"),
        evento="cancelacion",
        mensaje=f"[IG Bot] Tu cita del {hora_str} en {nombre_negocio} fue cancelada.{detalle_motivo}",
        estado="enviada",
        canal_destino="instagram_bot"
    )
    n_barb = _registrar_notificacion(
        negocio_id=cita["negocio_id"],
        cita_id=cita_id,
        destinatario_rol="barbero",
        destinatario_contacto=contacto_whatsapp_barbero,
        evento="cancelacion",
        mensaje=f"[WhatsApp] Cita cancelada del {hora_str} ({cita.get('cliente_nombre')}). El horario quedó libre.{detalle_motivo}",
        estado="enviada",
        canal_destino="whatsapp_barbero"
    )

    return {
        "mensaje": "Cita cancelada y bloque liberado",
        "cita_id": cita_id,
        "notificaciones": [n_cli, n_barb]
    }


@app.patch("/citas/{cita_id}/completar")
def completar_cita(cita_id: str, payload: CompletarCitaRequest = CompletarCitaRequest()):
    cita_res = supabase.table("citas").select("*").eq("id", cita_id).execute()
    if not cita_res.data:
        raise HTTPException(status_code=404, detail="Cita no encontrada")
    cita = cita_res.data[0]

    negocio_res = supabase.table("negocios").select("*").eq("id", cita["negocio_id"]).execute()
    meta_puntos = negocio_res.data[0]["cortes_para_premio"] if negocio_res.data else 10
    dias_fade = negocio_res.data[0]["dias_recordatorio_fade"] if negocio_res.data else 7

    ahora = _ahora_chile()
    fin_programado = _parse_dt(cita["fin"])
    nuevo_fin = ahora if ahora < fin_programado else fin_programado

    supabase.table("citas").update({
        "estado": "completada",
        "fin": _to_iso_chile(nuevo_fin),
        "trajo_amigo": payload.trajo_amigo
    }).eq("id", cita_id).execute()

    puntos_sumados = 2 if payload.trajo_amigo else 1
    estado_fidelidad = None

    if cita.get("cliente_id"):
        cli_res = supabase.table("clientes").select("*").eq("id", cita["cliente_id"]).execute()
        if cli_res.data:
            cli = cli_res.data[0]
            total_hist = cli.get("total_cortes_historicos", 0) + 1

            if cita.get("es_corte_gratis"):
                nuevos_puntos = puntos_sumados
                premio_desbloqueado = nuevos_puntos >= meta_puntos
            else:
                acumulado = cli.get("puntos_fidelidad", 0) + puntos_sumados
                premio_desbloqueado = acumulado >= meta_puntos
                nuevos_puntos = acumulado

            supabase.table("clientes").update({
                "puntos_fidelidad": nuevos_puntos,
                "total_cortes_historicos": total_hist,
                "ultimo_corte_en": _to_iso_chile(ahora),
                "recordatorio_fade_enviado": False
            }).eq("id", cli["id"]).execute()

            estado_fidelidad = {
                "cliente_id": cli["id"],
                "puntos_sumados_ahora": puntos_sumados,
                "trajo_amigo": payload.trajo_amigo,
                "puntos_actuales": nuevos_puntos,
                "meta_corte_gratis": meta_puntos,
                "corte_gratis_listo_para_proxima_visita": premio_desbloqueado,
                "recordatorio_fade_programado_en_dias": dias_fade
            }

    return {
        "mensaje": "Corte completado",
        "cita_id": cita_id,
        "fidelidad": estado_fidelidad
    }


@app.get("/notificaciones")
def listar_notificaciones(
    slug: str = Query(...),
    rol: Optional[Literal["barbero", "cliente"]] = Query(default=None)
):
    negocio = _obtener_negocio_por_slug(slug)
    query = (
        supabase.table("notificaciones")
        .select("*")
        .eq("negocio_id", negocio["id"])
    )
    if rol:
        query = query.eq("destinatario_rol", rol)

    notifs = (
        query
        .order("creado_en", desc=True)
        .limit(30)
        .execute()
        .data
    )
    for n in notifs:
        n["canal_destino"] = "whatsapp_barbero" if n.get("destinatario_rol") == "barbero" else "instagram_bot"
    return {"notificaciones": notifs}


@app.post("/notificaciones/procesar-1h")
def procesar_recordatorios_1h(slug: str = Query(...)):
    negocio = _obtener_negocio_por_slug(slug)
    ahora_iso = _to_iso_chile(_ahora_chile())

    pendientes = (
        supabase.table("notificaciones")
        .select("*")
        .eq("negocio_id", negocio["id"])
        .eq("evento", "recordatorio_1h")
        .eq("estado", "pendiente")
        .lte("programada_para", ahora_iso)
        .execute()
        .data
    )

    enviadas = []
    for n in pendientes:
        if n.get("cita_id"):
            c_res = supabase.table("citas").select("estado").eq("id", n["cita_id"]).execute()
            if c_res.data and c_res.data[0]["estado"] != "confirmada":
                continue
        supabase.table("notificaciones").update({"estado": "enviada"}).eq("id", n["id"]).execute()
        enviadas.append(n["id"])

    return {"recordatorios_1h_procesados": len(enviadas), "ids": enviadas}


@app.get("/retencion/pendientes")
def listar_retencion_pendientes(slug: str = Query(...)):
    negocio = _obtener_negocio_por_slug(slug)
    dias_fade = negocio.get("dias_recordatorio_fade", 7)
    meta_puntos = negocio.get("cortes_para_premio", 10)
    limite_fecha_iso = _to_iso_chile(_ahora_chile() - timedelta(days=dias_fade))

    clientes_res = (
        supabase.table("clientes")
        .select("*")
        .eq("negocio_id", negocio["id"])
        .eq("recordatorio_fade_enviado", False)
        .not_.is_("ultimo_corte_en", "null")
        .lte("ultimo_corte_en", limite_fecha_iso)
        .execute()
    )

    lapso_texto = "1 semana" if dias_fade == 7 else f"{dias_fade} días"
    pendientes = []

    for c in clientes_res.data:
        pts = c.get("puntos_fidelidad", 0)
        faltan = max(0, meta_puntos - pts)
        texto_premio = (
            "¡Tu próximo corte ya es GRATIS!"
            if faltan == 0
            else f"Llevas {pts}/{meta_puntos} pts (te faltan {faltan} para tu corte gratis)."
        )
        mensaje_sugerido = (
            f"[IG Bot] ¡Qué tal {c['nombre']}! Ya pasó {lapso_texto} desde tu último corte en {negocio['nombre']}. "
            f"¿Te agendamos repaso de fade? {texto_premio}"
        )
        pendientes.append({
            "cliente_id": c["id"],
            "nombre": c["nombre"],
            "telefono": c.get("telefono"),
            "ultimo_corte_en": c["ultimo_corte_en"],
            "puntos_fidelidad": pts,
            "mensaje_sugerido": mensaje_sugerido
        })

    return {
        "negocio": negocio["nombre"],
        "dias_configurados": dias_fade,
        "total_pendientes": len(pendientes),
        "clientes": pendientes
    }


@app.post("/retencion/procesar")
def procesar_avisos_retencion(slug: str = Query(...)):
    datos = listar_retencion_pendientes(slug=slug)
    negocio = _obtener_negocio_por_slug(slug)
    generadas = []

    for cli in datos["clientes"]:
        notif = _registrar_notificacion(
            negocio_id=negocio["id"],
            cita_id=None,
            destinatario_rol="cliente",
            destinatario_contacto=cli.get("telefono") or cli["nombre"],
            evento="fade_14_dias",
            mensaje=cli["mensaje_sugerido"],
            estado="enviada",
            canal_destino="instagram_bot"
        )
        supabase.table("clientes").update({
            "recordatorio_fade_enviado": True
        }).eq("id", cli["cliente_id"]).execute()

        generadas.append(notif)

    return {
        "mensaje": "Avisos semanales de repaso procesados",
        "enviados": len(generadas),
        "notificaciones": generadas
    }