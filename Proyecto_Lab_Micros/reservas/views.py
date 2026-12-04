import csv
import re
from datetime import datetime, time, timedelta
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Value
from django.db.models.functions import Concat
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from inventario.views import INVENTARIO_ITEMS
from usuarios.models import Usuario

from .forms import ValorarAdeudoForm
from .models import Adeudo, HistorialAdeudo, SolicitudPrestamo
from .services import (
    ReservaService,
    obtener_prestamos_vencidos,
    sincronizar_adeudos,
)

CACHE_KEY_INTENTOS_BLOQUEADOS = 'alertas_intento_prestamo_bloqueado'
PREFIJO_INTENTO_BLOQUEADO = 'INTENTO_PRESTAMO_BLOQUEADO:'


def _registrar_intento_bloqueado(alumno, motivo_texto, ahora):
    """Guarda el intento bloqueado en caché y, si existe adeudo, en HistorialAdeudo."""
    nombre_alumno = _nombre_usuario(alumno)
    boleta = alumno.boleta_credencial
    hora_texto = ahora.strftime('%d/%m/%Y %H:%M')
    evento_id = f"bloqueo:{alumno.pk}:{ahora.strftime('%Y%m%d%H%M%S%f')}"

    entrada = {
        'id': evento_id,
        'alumno': nombre_alumno,
        'boleta': boleta,
        'motivo': motivo_texto,
        'hora': hora_texto,
    }

    alertas_admin = list(cache.get(CACHE_KEY_INTENTOS_BLOQUEADOS, []))
    alertas_admin.insert(0, entrada)
    cache.set(CACHE_KEY_INTENTOS_BLOQUEADOS, alertas_admin[:25], timeout=86400)

    adeudo_ref = Adeudo.objects.filter(alumno=alumno).order_by('-creado_en').first()
    if adeudo_ref:
        HistorialAdeudo.objects.create(
            adeudo=adeudo_ref,
            actor=alumno,
            accion=HistorialAdeudo.Accion.ACTUALIZADO,
            detalle=(
                f"{PREFIJO_INTENTO_BLOQUEADO} {nombre_alumno} ({boleta}) intentó "
                f"solicitar material teniendo {motivo_texto} ({hora_texto})."
            ),
        )


def obtener_intentos_bloqueados_recientes(limite=25):
    """Recupera intentos bloqueados desde caché y desde HistorialAdeudo persistente."""
    eventos_por_id = {}

    for intento in cache.get(CACHE_KEY_INTENTOS_BLOQUEADOS, []):
        if not isinstance(intento, dict):
            continue
        evento_id = intento.get('id') or f"bloqueo:{intento.get('boleta')}:{intento.get('hora')}"
        eventos_por_id[evento_id] = {
            'id': evento_id,
            'alumno': intento.get('alumno', ''),
            'boleta': intento.get('boleta', ''),
            'motivo': intento.get('motivo', 'adeudos activos o préstamos vencidos'),
            'hora': intento.get('hora', ''),
        }

    registros_bd = (
        HistorialAdeudo.objects.filter(detalle__startswith=PREFIJO_INTENTO_BLOQUEADO)
        .select_related('adeudo__alumno')
        .order_by('-pk')[:limite]
    )
    for hist in registros_bd:
        evento_id = f"bd_bloqueo:{hist.pk}"
        alumno = hist.adeudo.alumno if hist.adeudo else None
        texto = hist.detalle.replace(PREFIJO_INTENTO_BLOQUEADO, '', 1).strip()
        if evento_id not in eventos_por_id:
            eventos_por_id[evento_id] = {
                'id': evento_id,
                'alumno': _nombre_usuario(alumno) if alumno else '',
                'boleta': alumno.boleta_credencial if alumno else '',
                'motivo': texto,
                'hora': timezone.localtime(hist.creado_en).strftime('%d/%m/%Y %H:%M') if hist.creado_en else '',
                'texto_directo': texto,
            }

    return list(eventos_por_id.values())[:limite]


def _nombre_usuario(user):
    nombre = f"{user.first_name} {user.last_name}".strip()
    return nombre if nombre else user.boleta_credencial


def _valor_csv_seguro(valor):
    if isinstance(valor, str) and valor.startswith(('=', '+', '-', '@', '\t', '\r')):
        return f"'{valor}"
    return valor


def _fecha_formateada(fecha_texto):
    if hasattr(fecha_texto, 'strftime'):
        return fecha_texto.strftime('%d/%m/%Y')
    try:
        return datetime.strptime(fecha_texto, '%Y-%m-%d').strftime('%d/%m/%Y')
    except (TypeError, ValueError):
        return fecha_texto


def _fecha_hora_formateada(fecha_texto):
    if not fecha_texto:
        return ''
    try:
        return timezone.localtime(datetime.fromisoformat(fecha_texto)).strftime(
            '%d/%m/%Y %H:%M'
        )
    except (TypeError, ValueError):
        return fecha_texto


def _contexto_tabla(request, page_obj, campos_orden):
    query = request.GET.copy()
    query.pop('page', None)
    enlaces_orden = {}
    for campo in campos_orden:
        parametros = request.GET.copy()
        parametros['orden'] = campo
        parametros['direccion'] = (
            'desc'
            if request.GET.get('orden') == campo
            and request.GET.get('direccion') == 'asc'
            else 'asc'
        )
        parametros.pop('page', None)
        enlaces_orden[campo] = parametros.urlencode()
    return {
        'page_obj': page_obj,
        'query_params': query.urlencode(),
        'enlaces_orden': enlaces_orden,
    }


def _solicitud_a_fila(solicitud):
    return {
        'folio': solicitud.folio,
        'boleta': solicitud.alumno.boleta_credencial,
        'alumno': _nombre_usuario(solicitud.alumno),
        'equipos': ', '.join(
            f"{item['nombre']} (x{item['cantidad']})"
            for item in solicitud.equipos
        ),
        'equipos_detalle': solicitud.equipos,
        'fecha': solicitud.fecha.isoformat(),
        'fecha_formateada': _fecha_formateada(solicitud.fecha),
        'bloque': solicitud.bloque,
        'estatus': solicitud.estatus,
    }


def _es_operador(user):
    return user.rol in ('LABORATORISTA', 'ADMINISTRADOR')


def _equipos_prestados(solicitud):
    return [
        equipo for equipo in solicitud.equipos
        if equipo.get('prestamo_activo') and not equipo.get('devuelto')
    ]


def _tiene_prestamos_activos(alumno):
    return any(
        _equipos_prestados(solicitud)
        for solicitud in SolicitudPrestamo.objects.filter(
            alumno=alumno,
            estatus=SolicitudPrestamo.Estatus.ATENDIDA,
        )
    )


def _actualizar_estatus_alumno(alumno):
    if Adeudo.objects.filter(alumno=alumno, estatus=Adeudo.Estatus.ACTIVO).exists():
        nuevo_estatus = Usuario.Estatus.SANCIONADO
    elif _tiene_prestamos_activos(alumno):
        nuevo_estatus = Usuario.Estatus.CON_PRESTAMO
    else:
        nuevo_estatus = Usuario.Estatus.ACTIVO

    if alumno.estatus != nuevo_estatus:
        alumno.estatus = nuevo_estatus
        alumno.save(update_fields=['estatus'])


def _sincronizar_inventario_prestamos():
    """Reconstituye el estado prestado del inventario desde los préstamos existentes."""
    solicitudes = SolicitudPrestamo.objects.filter(
        estatus=SolicitudPrestamo.Estatus.ATENDIDA,
    )
    estados = {}
    prestamos_por_nombre = {}

    for solicitud in solicitudes:
        for equipo in solicitud.equipos:
            if not isinstance(equipo, dict):
                continue
            id_unico = equipo.get('id_unico')
            nombre = equipo.get('nombre', '')
            try:
                cantidad = max(1, int(equipo.get('cantidad', 1)))
            except (TypeError, ValueError):
                cantidad = 1

            if equipo.get('prestamo_activo') and equipo.get('devuelto'):
                if id_unico:
                    estados[id_unico] = equipo.get('estatus_devolucion', 'DISPONIBLE')
            elif equipo.get('prestamo_activo'):
                if id_unico:
                    estados[id_unico] = 'PRESTADO'
                if nombre:
                    prestamos_por_nombre[nombre] = prestamos_por_nombre.get(nombre, 0) + cantidad

    for unidad in INVENTARIO_ITEMS:
        if unidad.get('estatus') == 'BAJA_DEFINITIVA':
            continue
        if unidad['id_unico'] in estados:
            unidad['estatus'] = estados[unidad['id_unico']]

    for nombre, total_prestados in prestamos_por_nombre.items():
        unidades_modelo = [
            u for u in INVENTARIO_ITEMS
            if u.get('nombre') == nombre and u.get('estatus') != 'BAJA_DEFINITIVA'
        ]
        ya_prestadas = sum(1 for u in unidades_modelo if u.get('estatus') == 'PRESTADO')
        faltan_prestar = max(0, total_prestados - ya_prestadas)
        for u in unidades_modelo:
            if faltan_prestar <= 0:
                break
            if u.get('estatus') == 'DISPONIBLE':
                u['estatus'] = 'PRESTADO'
                faltan_prestar -= 1


def _stock_disponible_por_nombre():
    """Cuenta cuántas piezas tienen estatus DISPONIBLE por nombre de equipo."""
    _sincronizar_inventario_prestamos()
    conteo = {}
    for unidad in INVENTARIO_ITEMS:
        nombre = unidad.get('nombre', '')
        if not nombre or unidad.get('estatus') == 'BAJA_DEFINITIVA':
            continue
        conteo.setdefault(nombre, 0)
        if unidad.get('estatus') == 'DISPONIBLE':
            conteo[nombre] += 1
    return conteo


def _obtener_carrito_normalizado(request):
    """
    Lee request.session['carrito_solicitud'], consolida cantidades, adjunta
    stock_disponible según las unidades DISPONIBLES en INVENTARIO_ITEMS y
    ajusta si excede el stock real mostrando aviso de piezas insuficientes.
    """
    inventario_por_id = {str(m['id']): m for m in INVENTARIO_ITEMS}
    stock_por_nombre = _stock_disponible_por_nombre()
    raw_carrito = request.session.get('carrito_solicitud', [])
    consolidado = {}

    for item in raw_carrito:
        key = str(item.get('id'))
        base = inventario_por_id.get(key, {})
        nombre = item.get('nombre') or base.get('nombre', 'Equipo de laboratorio')
        stock_disp = max(0, stock_por_nombre.get(nombre, 0))
        try:
            cant = int(item.get('cantidad', 1))
        except (TypeError, ValueError):
            cant = 1

        if key not in consolidado:
            consolidado[key] = {
                'id': item.get('id'),
                'id_unico': item.get('id_unico') or base.get('id_unico', f"EQ-{item.get('id')}"),
                'nombre': nombre,
                'categoria': item.get('categoria') or base.get('categoria', 'General'),
                'especificaciones': item.get('especificaciones') or base.get('especificaciones', ''),
                'cantidad': cant,
                'stock_disponible': stock_disp,
            }
        else:
            if 'cantidad' not in item:
                consolidado[key]['cantidad'] += cant
            else:
                consolidado[key]['cantidad'] = max(consolidado[key]['cantidad'], cant)
            consolidado[key]['stock_disponible'] = stock_disp

    lista = []
    for entry in consolidado.values():
        stock_disp = entry['stock_disponible']
        cant = entry['cantidad']
        if stock_disp <= 0:
            if cant > 0:
                messages.warning(
                    request,
                    f"No hay piezas suficientes disponibles de {entry['nombre']} en este momento.",
                )
            entry['cantidad'] = 0
        elif cant > stock_disp:
            entry['cantidad'] = stock_disp
            messages.warning(
                request,
                f"No hay piezas suficientes de {entry['nombre']} (solo quedan {stock_disp}). "
                f"Se ajustó tu cantidad a {stock_disp}.",
            )
        lista.append(entry)

    request.session['carrito_solicitud'] = lista
    request.session.modified = True
    return lista


def _inicializar_datos_demo(request):
    """Inicializa el préstamo de demostración en sesión si no existe."""
    if 'prestamos_activos_demo' not in request.session:
        request.session['prestamos_activos_demo'] = [
            {
                'folio': 'PREST-501',
                'boleta': getattr(request.user, 'boleta_credencial', '2022640001'),
                'equipos': 'Tarjeta de Desarrollo ESP32 NodeMCU (MIC-ESP32-003)',
                'articulos': [
                    {
                        'id': 3,
                        'id_unico': 'MIC-ESP32-003',
                        'nombre': 'Tarjeta de Desarrollo ESP32 NodeMCU',
                    },
                ],
                'hora_limite': 'Hoy, 14:30 hrs',
                'estatus': 'ACTIVO',
                'semaforo': 'amarillo',
            }
        ]


def _generar_comprobante_pdf(solicitud, fecha_prestamo, fecha_limite, nombre):
    buffer = BytesIO()
    guinda = colors.HexColor('#6a1b29')
    gris_claro = colors.HexColor('#f2f3f5')
    estilos = getSampleStyleSheet()
    estilos.add(ParagraphStyle(
        name='NombreInstitucion',
        parent=estilos['Heading2'],
        alignment=TA_CENTER,
        textColor=guinda,
        fontSize=13,
        leading=16,
        spaceAfter=2,
    ))
    estilos.add(ParagraphStyle(
        name='SubtituloInstitucion',
        parent=estilos['Normal'],
        alignment=TA_CENTER,
        fontSize=9,
        leading=12,
    ))
    estilos.add(ParagraphStyle(
        name='TituloComprobante',
        parent=estilos['Heading1'],
        alignment=TA_CENTER,
        textColor=guinda,
        fontSize=16,
        leading=19,
        spaceAfter=4,
    ))
    estilos.add(ParagraphStyle(
        name='EtiquetaTabla',
        parent=estilos['BodyText'],
        fontName='Helvetica-Bold',
        fontSize=9,
        leading=12,
    ))
    estilos.add(ParagraphStyle(
        name='ValorTabla',
        parent=estilos['BodyText'],
        fontSize=9,
        leading=12,
    ))
    estilos.add(ParagraphStyle(
        name='EncabezadoTabla',
        parent=estilos['BodyText'],
        fontName='Helvetica-Bold',
        textColor=colors.white,
        fontSize=9,
        leading=12,
    ))
    estilos.add(ParagraphStyle(
        name='TituloSeccion',
        parent=estilos['BodyText'],
        fontName='Helvetica-Bold',
        textColor=guinda,
        fontSize=10,
        leading=13,
    ))
    estilos.add(ParagraphStyle(
        name='AvisoComprobante',
        parent=estilos['BodyText'],
        fontSize=9,
        leading=13,
    ))
    documento = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        rightMargin=42,
        leftMargin=42,
        topMargin=36,
        bottomMargin=42,
        title=f'Comprobante de reserva/préstamo {solicitud.folio}',
        author='Laboratorio de Microcontroladores ESIME',
    )
    carpeta_logos = (
        Path(settings.BASE_DIR)
        / 'usuarios'
        / 'static'
        / 'usuarios'
        / 'img'
    )
    logo_ipn = Image(
        str(carpeta_logos / 'logo-ipn.png'),
        width=48,
        height=56,
        kind='proportional',
    )
    logo_esime = Image(
        str(carpeta_logos / 'logo-esime.png'),
        width=56,
        height=56,
        kind='proportional',
    )

    def parrafo(texto, estilo='ValorTabla'):
        return Paragraph(escape(str(texto)), estilos[estilo])

    encabezado = Table(
        [[
            logo_ipn,
            [
                parrafo('INSTITUTO POLITÉCNICO NACIONAL', 'NombreInstitucion'),
                parrafo('ESIME Culhuacán - Laboratorio de Microcontroladores', 'SubtituloInstitucion'),
            ],
            logo_esime,
        ]],
        colWidths=[56, documento.width - 112, 56],
    )
    encabezado.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
    ]))

    datos_prestamo = Table([
        [parrafo('Datos de la reserva / préstamo', 'TituloSeccion'), ''],
        [parrafo('Folio', 'EtiquetaTabla'), parrafo(solicitud.folio)],
        [parrafo('Alumno', 'EtiquetaTabla'), parrafo(nombre)],
        [parrafo('Boleta', 'EtiquetaTabla'), parrafo(solicitud.alumno.boleta_credencial)],
        [parrafo('Fecha y hora / bloque', 'EtiquetaTabla'), parrafo(fecha_prestamo)],
        [parrafo('Límite / estatus', 'EtiquetaTabla'), parrafo(fecha_limite)],
    ], colWidths=[165, documento.width - 165])
    datos_prestamo.setStyle(TableStyle([
        ('SPAN', (0, 0), (-1, 0)),
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f8e9ec')),
        ('LINEBELOW', (0, 0), (-1, 0), 1, guinda),
        ('BACKGROUND', (0, 1), (0, -1), gris_claro),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#c8c8c8')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 8),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ('TOPPADDING', (0, 0), (-1, -1), 7),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
    ]))

    filas_equipos = [[
        parrafo('#', 'EncabezadoTabla'),
        parrafo('Equipo o material', 'EncabezadoTabla'),
        parrafo('ID / Características', 'EncabezadoTabla'),
    ]]
    equipos_fuente = [
        equipo for equipo in solicitud.equipos
        if equipo.get('prestamo_activo') or not isinstance(equipo, dict) or 'prestamo_activo' not in equipo
    ]
    for indice, equipo in enumerate(equipos_fuente, start=1):
        id_y_specs = equipo.get('id_unico', '')
        if equipo.get('especificaciones'):
            id_y_specs = f"{id_y_specs} — {equipo.get('especificaciones')}"
        filas_equipos.append([
            parrafo(indice),
            parrafo(f"{equipo.get('nombre', 'Equipo')} (x{equipo.get('cantidad', 1)})"),
            parrafo(id_y_specs),
        ])
    tabla_equipos = Table(
        filas_equipos,
        colWidths=[34, documento.width - 224, 190],
        repeatRows=1,
    )
    tabla_equipos.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), guinda),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#c8c8c8')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, gris_claro]),
        ('ALIGN', (0, 0), (0, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 8),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ('TOPPADDING', (0, 0), (-1, -1), 7),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
    ]))
    aviso = Table([[
        parrafo(
            'El alumno confirma la solicitud/recepción del equipo y acepta '
            'cumplir con el horario y devolución conforme al reglamento del laboratorio.',
            'AvisoComprobante',
        ),
    ]], colWidths=[documento.width])
    aviso.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#fff3cd')),
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#e8cd80')),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('RIGHTPADDING', (0, 0), (-1, -1), 10),
        ('TOPPADDING', (0, 0), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 10),
    ]))

    elementos = [
        encabezado,
        Spacer(1, 12),
        parrafo('COMPROBANTE DE RESERVA / PRÉSTAMO', 'TituloComprobante'),
        Spacer(1, 8),
        datos_prestamo,
        Spacer(1, 16),
        parrafo('Material / Equipo solicitado o entregado', 'TituloSeccion'),
        Spacer(1, 6),
        tabla_equipos,
        Spacer(1, 18),
        aviso,
    ]

    def pie_pagina(canvas, doc):
        canvas.saveState()
        canvas.setStrokeColor(guinda)
        canvas.line(doc.leftMargin, 30, letter[0] - doc.rightMargin, 30)
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(colors.HexColor('#555555'))
        canvas.drawString(doc.leftMargin, 18, 'ESIME Culhuacán - Laboratorio de Microcontroladores')
        canvas.drawRightString(letter[0] - doc.rightMargin, 18, f'Página {doc.page}')
        canvas.restoreState()

    documento.build(elementos, onFirstPage=pie_pagina, onLaterPages=pie_pagina)
    return buffer.getvalue()


# ==============================================================================
# VISTAS EXCLUSIVAS PARA EL PERFIL ALUMNO
# ==============================================================================

@login_required
def vista_carrito(request):
    """Pantalla 14: Carrito de Solicitudes y Reserva (Req. 1.6, 3.1, 3.3.1, 3.4, 4.0)."""
    if request.user.rol != 'ALUMNO':
        return redirect('reservas:bandeja_solicitudes')

    ahora = timezone.localtime()
    hoy = ahora.date()
    if (
        not ReservaService.MODO_PRUEBAS_SIN_RESTRICCION_HORARIA
        and not ReservaService.es_dia_habil(hoy)
    ):
        return redirect('reservas:fuera_horario')

    sincronizar_adeudos(ahora=ahora, alumno=request.user)
    _actualizar_estatus_alumno(request.user)
    adeudos_activos = list(
        Adeudo.objects.filter(alumno=request.user, estatus=Adeudo.Estatus.ACTIVO)
    )
    vencidos_alumno = [
        v for v in obtener_prestamos_vencidos(ahora=ahora)
        if v.get('solicitud') and v['solicitud'].alumno_id == request.user.id
    ]
    bloqueado_por_adeudo = (
        request.user.estatus == Usuario.Estatus.SANCIONADO
        or len(adeudos_activos) > 0
        or len(vencidos_alumno) > 0
    )

    carrito = _obtener_carrito_normalizado(request)
    bloques = ReservaService.BLOQUES_HORARIOS
    total_articulos = sum(item['cantidad'] for item in carrito)

    if request.method == 'POST':
        accion = request.POST.get('accion')

        if accion == 'actualizar_cantidad':
            item_id = str(request.POST.get('item_id'))
            try:
                nueva_cant = int(request.POST.get('cantidad', 1))
            except (TypeError, ValueError):
                nueva_cant = 1

            if nueva_cant < 1:
                nueva_cant = 1

            for item in carrito:
                if str(item['id']) == item_id:
                    stock_disp = item.get('stock_disponible', 0)
                    if stock_disp <= 0:
                        item['cantidad'] = 0
                        messages.error(
                            request,
                            f"No hay piezas suficientes disponibles de {item['nombre']}.",
                        )
                        break

                    if nueva_cant > stock_disp:
                        item['cantidad'] = stock_disp
                        messages.error(
                            request,
                            f"No hay piezas suficientes de {item['nombre']}: solo hay "
                            f"{stock_disp} pieza(s) disponible(s). Se dejó en {stock_disp}.",
                        )
                    else:
                        item['cantidad'] = nueva_cant
                        messages.success(request, 'Cantidad actualizada en tu carrito.')
                    break

            request.session['carrito_solicitud'] = carrito
            request.session.modified = True
            return redirect('reservas:carrito')

        elif accion == 'eliminar_item':
            item_id = str(request.POST.get('item_id'))
            carrito = [i for i in carrito if str(i['id']) != item_id]
            request.session['carrito_solicitud'] = carrito
            request.session.modified = True
            messages.info(request, 'Artículo eliminado del carrito.')
            return redirect('reservas:carrito')

        elif accion == 'confirmar_solicitud':
            if bloqueado_por_adeudo:
                motivos = []
                if vencidos_alumno:
                    motivos.append(f"{len(vencidos_alumno)} préstamo(s) vencido(s)")
                if adeudos_activos:
                    motivos.append(f"{len(adeudos_activos)} adeudo(s) activo(s)")
                if request.user.estatus == Usuario.Estatus.SANCIONADO and not motivos:
                    motivos.append("estatus Sancionado")
                motivo_texto = " y ".join(motivos) if motivos else "adeudos activos o préstamos vencidos"

                _registrar_intento_bloqueado(request.user, motivo_texto, ahora)

                messages.error(
                    request,
                    f"Solicitud denegada (Req. 3.1): Tienes {motivo_texto}. "
                    f"Regulariza tu situación en el laboratorio antes de solicitar más material. "
                    f"Se notificó al administrador sobre este intento."
                )
                return redirect('reservas:carrito')

            fecha_str = request.POST.get('fecha_reserva', '').strip()
            bloque = request.POST.get('bloque_horario', '').strip()
            acepto = request.POST.get('acepto_reglamento') == 'on'

            if not carrito or total_articulos <= 0:
                messages.error(
                    request,
                    'Tu carrito está vacío o no hay piezas suficientes disponibles para reservar.'
                )
                return redirect('reservas:carrito')

            if not acepto:
                messages.error(request, 'Debes aceptar el reglamento del laboratorio para continuar (Req. 1.6).')
                return redirect('reservas:carrito')

            try:
                fecha_obj = datetime.strptime(fecha_str, '%Y-%m-%d').date()
                ReservaService.validar_fecha_y_bloque(fecha_obj, bloque, ahora)
            except (TypeError, ValueError) as e:
                messages.error(request, str(e))
                return redirect('reservas:carrito')

            stock_actual = _stock_disponible_por_nombre()
            for item in carrito:
                disponibles = stock_actual.get(item['nombre'], 0)
                if item['cantidad'] <= 0 or item['cantidad'] > disponibles:
                    messages.error(
                        request,
                        f"No hay piezas suficientes de {item['nombre']} para confirmar la reserva "
                        f"(solicitaste {item['cantidad']} y solo hay {disponibles} disponible(s))."
                    )
                    return redirect('reservas:carrito')

            with transaction.atomic():
                nueva_reserva = SolicitudPrestamo.objects.create(
                    alumno=request.user,
                    equipos=[
                        {
                            'id': item['id'],
                            'id_unico': item['id_unico'],
                            'nombre': item['nombre'],
                            'categoria': item.get('categoria', 'General'),
                            'especificaciones': item.get('especificaciones', ''),
                            'cantidad': item['cantidad'],
                        }
                        for item in carrito
                        if item['cantidad'] > 0
                    ],
                    fecha=fecha_obj,
                    bloque=bloque,
                )

            request.session['carrito_solicitud'] = []
            request.session.modified = True
            messages.success(
                request,
                f"Solicitud {nueva_reserva.folio} confirmada para el "
                f"{fecha_obj.strftime('%d/%m/%Y')} ({bloque})."
            )
            return redirect('reservas:mis_reservas')

    context = {
        'carrito': carrito,
        'total_articulos': total_articulos,
        'carrito_count': total_articulos,
        'bloques': bloques,
        'fecha_minima': hoy.strftime('%Y-%m-%d'),
        'hora_actual': ahora.strftime('%H:%M'),
        'estatus_alumno': request.user.estatus,
        'bloqueado_por_adeudo': bloqueado_por_adeudo,
        'adeudos_activos': adeudos_activos,
        'vencidos_alumno': vencidos_alumno,
    }
    return render(request, 'reservas/carrito.html', context)


@login_required
def comprobante_reserva_pdf(request, folio):
    """Genera el comprobante en PDF de una reserva del alumno."""
    solicitud = SolicitudPrestamo.objects.filter(
        folio=folio,
        alumno=request.user,
    ).select_related('alumno').first()
    if not solicitud:
        messages.error(request, 'No se encontró la reserva solicitada.')
        return redirect('reservas:mis_reservas')

    fecha_texto = f"{_fecha_formateada(solicitud.fecha)} — {solicitud.bloque}"
    limite_texto = f"Estatus: {solicitud.get_estatus_display()}"
    nombre = _nombre_usuario(solicitud.alumno)
    pdf = _generar_comprobante_pdf(
        solicitud,
        fecha_texto,
        limite_texto,
        nombre,
    )
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="comprobante-reserva-{solicitud.folio}.pdf"'
    return response


@login_required
def vista_mis_reservas(request):
    """Pantalla 15: Mis Reservas y Préstamos del Alumno (Req. 4.0.1, 4.1)."""
    if request.user.rol != 'ALUMNO':
        return redirect('reservas:bandeja_solicitudes')

    sincronizar_adeudos(alumno=request.user)
    ahora = timezone.localtime()

    query = request.GET.get('q', '').strip().lower()
    filtro_estado = request.GET.get('estado', 'TODOS').upper()
    if filtro_estado not in ('TODOS', 'PENDIENTE', 'EN_PRESTAMO'):
        filtro_estado = 'TODOS'

    solicitudes = SolicitudPrestamo.objects.filter(
        alumno=request.user,
        estatus__in=(SolicitudPrestamo.Estatus.CONFIRMADA, SolicitudPrestamo.Estatus.SIN_CONFIRMAR),
    )
    reservas_pendientes = []
    for solicitud in solicitudes:
        try:
            hora_inicio = time.fromisoformat(solicitud.bloque.split('-')[0].strip())
            inicio_bloque = timezone.make_aware(datetime.combine(solicitud.fecha, hora_inicio))
            puede_cancelar = ahora < inicio_bloque
        except (ValueError, IndexError):
            puede_cancelar = True

        fila = _solicitud_a_fila(solicitud)
        fila['tipo'] = 'PENDIENTE'
        fila['puede_cancelar'] = puede_cancelar
        reservas_pendientes.append(fila)

    prestamos_activos = []
    solicitudes_atendidas = SolicitudPrestamo.objects.filter(
        alumno=request.user,
        estatus=SolicitudPrestamo.Estatus.ATENDIDA,
    )
    for solicitud in solicitudes_atendidas:
        equipos_activos = _equipos_prestados(solicitud)
        if not equipos_activos:
            continue
        fecha_limite = next(
            (item.get('fecha_limite') for item in equipos_activos if item.get('fecha_limite')),
            '',
        )
        hora_limite = _fecha_hora_formateada(fecha_limite)
        if hora_limite:
            hora_limite = f'{hora_limite} hrs'

        vencido = False
        if fecha_limite:
            try:
                dt_limite = datetime.fromisoformat(fecha_limite)
                if timezone.is_naive(dt_limite):
                    dt_limite = timezone.make_aware(dt_limite)
                vencido = timezone.localtime(dt_limite) <= ahora
            except ValueError:
                vencido = False

        prestamos_activos.append({
            'tipo': 'EN_PRESTAMO',
            'folio': solicitud.folio,
            'equipos': ', '.join(
                f"{item['nombre']} ({item['id_unico']})" for item in equipos_activos
            ),
            'hora_limite': hora_limite or 'Por confirmar',
            'semaforo': 'rojo' if vencido else 'verde',
            'semaforo_texto': 'Plazo vencido' if vencido else 'En tiempo',
            'comprobante': True,
        })

    for p in request.session.get('prestamos_activos_demo', []):
        if p.get('boleta') == request.user.boleta_credencial and p.get('estatus') == 'ACTIVO':
            prestamos_activos.append({
                'tipo': 'EN_PRESTAMO',
                'folio': p.get('folio', 'PREST-DEMO'),
                'equipos': p.get('equipos', ''),
                'hora_limite': p.get('hora_limite', ''),
                'semaforo': 'amarillo',
                'semaforo_texto': 'Activo',
                'comprobante': False,
            })

    if filtro_estado == 'PENDIENTE':
        registros_visibles = reservas_pendientes
    elif filtro_estado == 'EN_PRESTAMO':
        registros_visibles = prestamos_activos
    else:
        registros_visibles = reservas_pendientes + prestamos_activos

    if query:
        registros_visibles = [
            item for item in registros_visibles
            if query in item.get('folio', '').lower()
            or query in item.get('equipos', '').lower()
        ]

    carrito = _obtener_carrito_normalizado(request)
    context = {
        'query': request.GET.get('q', ''),
        'filtro_estado': filtro_estado,
        'registros_visibles': registros_visibles,
        'reservas_pendientes': reservas_pendientes,
        'prestamos_activos': prestamos_activos,
        'carrito_count': sum(i['cantidad'] for i in carrito),
    }
    return render(request, 'reservas/mis_reservas.html', context)


@login_required
def cancelar_reserva_alumno(request, folio):
    """Acción Req. 4.1: Cancela la reserva del alumno si está antes del bloque horario."""
    if request.user.rol != 'ALUMNO':
        return redirect('reservas:bandeja_solicitudes')

    if request.method == 'POST':
        solicitud = SolicitudPrestamo.objects.filter(
            folio=folio,
            alumno=request.user,
            estatus__in=(SolicitudPrestamo.Estatus.CONFIRMADA, SolicitudPrestamo.Estatus.SIN_CONFIRMAR),
        ).first()
        if solicitud:
            inicio_bloque = timezone.make_aware(datetime.combine(
                solicitud.fecha,
                time.fromisoformat(solicitud.bloque.split('-')[0].strip()),
            ))
            if timezone.localtime() < inicio_bloque:
                solicitud.estatus = SolicitudPrestamo.Estatus.CANCELADA
                solicitud.save(update_fields=['estatus'])
                messages.success(request, f'La reserva {folio} fue cancelada.')
            else:
                messages.error(request, 'No puedes cancelar una reserva después del inicio del bloque.')
        else:
            messages.error(request, 'No se encontró una solicitud pendiente para cancelar.')
    return redirect('reservas:mis_reservas')


@login_required
def vista_fuera_horario(request):
    """Pantalla 19: Aviso de Servicio Fuera de Horario (Req. 3.4.1)."""
    if request.user.rol != 'ALUMNO':
        return redirect('reservas:bandeja_solicitudes')

    siguiente_habil = ReservaService.obtener_siguiente_dia_habil(timezone.localdate())
    dias_es = {
        0: 'Lunes',
        1: 'Martes',
        2: 'Miércoles',
        3: 'Jueves',
        4: 'Viernes',
        5: 'Sábado',
        6: 'Domingo',
    }
    siguiente_dia_texto = f"{dias_es[siguiente_habil.weekday()]} {siguiente_habil.strftime('%d/%m/%Y')}"

    carrito = _obtener_carrito_normalizado(request)
    context = {
        'mensaje_restriccion': 'El servicio de reservas y préstamos está disponible de lunes a viernes',
        'siguiente_dia_habil': siguiente_habil,
        'siguiente_dia_texto': siguiente_dia_texto,
        'carrito_count': sum(i['cantidad'] for i in carrito),
    }
    return render(request, 'reservas/fuera_horario.html', context)


def _unidades_preseleccionadas_para_solicitud(solicitud):
    """Devuelve IDs de piezas DISPONIBLES respetando la cantidad solicitada por artículo."""
    _sincronizar_inventario_prestamos()
    requeridos = {}
    for item in solicitud.equipos:
        if not isinstance(item, dict):
            continue
        nombre = item.get('nombre', '')
        try:
            cantidad = int(item.get('cantidad', 1))
        except (TypeError, ValueError):
            cantidad = 0
        if nombre and cantidad > 0:
            requeridos[nombre] = requeridos.get(nombre, 0) + cantidad

    seleccion_ids = []
    for nombre, cantidad_req in requeridos.items():
        restantes = cantidad_req
        id_preferido = next(
            (
                item.get('id_unico') for item in solicitud.equipos
                if isinstance(item, dict) and item.get('nombre') == nombre and item.get('id_unico')
            ),
            None,
        )
        for unidad in INVENTARIO_ITEMS:
            if restantes <= 0:
                break
            if (
                unidad.get('nombre') == nombre
                and unidad.get('estatus') == 'DISPONIBLE'
                and unidad.get('id_unico') == id_preferido
                and str(unidad['id']) not in seleccion_ids
            ):
                seleccion_ids.append(str(unidad['id']))
                restantes -= 1

        for unidad in INVENTARIO_ITEMS:
            if restantes <= 0:
                break
            if (
                unidad.get('nombre') == nombre
                and unidad.get('estatus') == 'DISPONIBLE'
                and str(unidad['id']) not in seleccion_ids
            ):
                seleccion_ids.append(str(unidad['id']))
                restantes -= 1

    return seleccion_ids


@login_required
def vista_registrar_prestamo(request):
    """Asistente de tres pasos para validar, seleccionar y entregar equipo."""
    if not _es_operador(request.user):
        return redirect('reservas:mis_reservas')

    _sincronizar_inventario_prestamos()
    session_key = 'prestamo_ventanilla'
    flujo = request.session.get(session_key, {})

    folio_inicial = request.GET.get('folio', '').strip()
    if folio_inicial:
        solicitud_inicial = SolicitudPrestamo.objects.filter(folio=folio_inicial).first()
        if (
            not solicitud_inicial
            or solicitud_inicial.estatus not in (
                SolicitudPrestamo.Estatus.CONFIRMADA,
                SolicitudPrestamo.Estatus.SIN_CONFIRMAR,
            )
        ):
            messages.error(request, 'La solicitud seleccionada ya no está pendiente de atención.')
            return redirect('reservas:bandeja_solicitudes')
        ids_preseleccionados = _unidades_preseleccionadas_para_solicitud(solicitud_inicial)
        flujo = {
            'alumno_id': solicitud_inicial.alumno_id,
            'boleta': solicitud_inicial.alumno.boleta_credencial,
            'folio': solicitud_inicial.folio,
            'equipo_ids': ids_preseleccionados,
        }
        request.session[session_key] = flujo

    try:
        paso = int(request.GET.get('paso', '1'))
    except ValueError:
        paso = 1
    if paso not in (1, 2, 3):
        paso = 1

    if request.method == 'POST':
        accion = request.POST.get('accion', '')
        if accion == 'cancelar':
            request.session.pop(session_key, None)
            messages.info(request, 'Se canceló el registro del préstamo.')
            return redirect('reservas:bandeja_solicitudes')

        if accion == 'validar_alumno':
            boleta = request.POST.get('boleta', '').strip()
            folio = request.POST.get('folio', '').strip()
            alumno = Usuario.objects.filter(
                boleta_credencial=boleta,
                rol=Usuario.Rol.ALUMNO,
            ).first()
            solicitud = SolicitudPrestamo.objects.filter(folio=folio).first() if folio else None
            if not alumno:
                messages.error(request, 'No se encontró un alumno con esa boleta.')
                flujo = {'boleta': boleta, 'folio': folio}
                request.session[session_key] = flujo
                paso = 1
            elif folio and (
                not solicitud
                or solicitud.alumno_id != alumno.id
                or solicitud.estatus not in (
                    SolicitudPrestamo.Estatus.CONFIRMADA,
                    SolicitudPrestamo.Estatus.SIN_CONFIRMAR,
                )
            ):
                messages.error(request, 'La solicitud no pertenece al alumno o ya no está pendiente.')
                flujo = {'boleta': boleta, 'folio': folio}
                request.session[session_key] = flujo
                paso = 1
            elif alumno.estatus == Usuario.Estatus.SANCIONADO:
                messages.error(request, 'El alumno tiene un adeudo o sanción activa y no puede recibir préstamos.')
                flujo = {'boleta': boleta, 'folio': folio}
                request.session[session_key] = flujo
                paso = 1
            elif (
                alumno.estatus == Usuario.Estatus.CON_PRESTAMO
                or _tiene_prestamos_activos(alumno)
            ):
                messages.error(request, 'El alumno ya cuenta con un préstamo activo pendiente de devolución.')
                flujo = {'boleta': boleta, 'folio': folio}
                request.session[session_key] = flujo
                paso = 1
            else:
                equipo_ids_previos = (
                    flujo.get('equipo_ids', [])
                    if flujo.get('folio') == folio and flujo.get('alumno_id') == alumno.id
                    else []
                )
                if not equipo_ids_previos and solicitud:
                    equipo_ids_previos = _unidades_preseleccionadas_para_solicitud(solicitud)
                flujo = {
                    'alumno_id': alumno.id,
                    'boleta': alumno.boleta_credencial,
                    'folio': folio,
                    'equipo_ids': equipo_ids_previos,
                }
                request.session[session_key] = flujo
                return redirect(f"{request.path}?paso=2")

        elif accion == 'seleccionar_equipos':
            flujo = request.session.get(session_key, {})
            alumno = Usuario.objects.filter(id=flujo.get('alumno_id')).first()
            if not alumno:
                request.session.pop(session_key, None)
                messages.error(request, 'Vuelve a identificar al alumno para continuar.')
                return redirect(f"{request.path}?paso=1")

            seleccion = request.POST.getlist('equipo_ids')
            ids_unicos = set(seleccion)
            disponibles = {
                str(unidad['id']): unidad
                for unidad in INVENTARIO_ITEMS
                if unidad['estatus'] == 'DISPONIBLE'
            }
            unidades = [disponibles.get(item_id) for item_id in seleccion]
            if not seleccion or len(ids_unicos) != len(seleccion) or any(unidad is None for unidad in unidades):
                messages.error(request, 'Selecciona unidades disponibles y distintas para el préstamo.')
                paso = 2
            else:
                solicitud = SolicitudPrestamo.objects.filter(folio=flujo.get('folio')).first() if flujo.get('folio') else None
                if solicitud:
                    requeridos = {}
                    for item in solicitud.equipos:
                        nombre = item.get('nombre', '')
                        try:
                            cantidad = int(item.get('cantidad', 1))
                        except (TypeError, ValueError):
                            cantidad = 0
                        requeridos[nombre] = requeridos.get(nombre, 0) + cantidad
                    seleccionados = {}
                    for unidad in unidades:
                        seleccionados[unidad['nombre']] = seleccionados.get(unidad['nombre'], 0) + 1
                    if seleccionados != requeridos:
                        messages.error(
                            request,
                            'Selecciona exactamente las cantidades solicitadas para poder atender la reserva.',
                        )
                        paso = 2
                    else:
                        flujo['equipo_ids'] = [str(unidad['id']) for unidad in unidades]
                        request.session[session_key] = flujo
                        return redirect(f"{request.path}?paso=3")
                else:
                    flujo['equipo_ids'] = [str(unidad['id']) for unidad in unidades]
                    request.session[session_key] = flujo
                    return redirect(f"{request.path}?paso=3")

        elif accion == 'confirmar_prestamo':
            flujo = request.session.get(session_key, {})
            alumno = Usuario.objects.filter(id=flujo.get('alumno_id')).first()
            solicitud = SolicitudPrestamo.objects.filter(folio=flujo.get('folio')).first() if flujo.get('folio') else None
            ids = flujo.get('equipo_ids', [])
            unidades_por_id = {str(unidad['id']): unidad for unidad in INVENTARIO_ITEMS}
            unidades = [unidades_por_id.get(item_id) for item_id in ids]

            if request.POST.get('acepto_reglamento') != 'on':
                messages.error(request, 'Debes confirmar la aceptación del reglamento para registrar el préstamo.')
                paso = 3
            elif not alumno:
                request.session.pop(session_key, None)
                messages.error(request, 'No se encontró al alumno; inicia de nuevo el registro.')
                return redirect(f"{request.path}?paso=1")
            elif alumno.estatus == Usuario.Estatus.SANCIONADO:
                messages.error(request, 'El alumno tiene una sanción activa y no puede recibir préstamos.')
                paso = 3
            elif alumno.estatus == Usuario.Estatus.CON_PRESTAMO or _tiene_prestamos_activos(alumno):
                messages.error(request, 'El alumno ya cuenta con un préstamo activo pendiente de devolución.')
                paso = 3
            elif (
                not ids
                or len(unidades) != len(ids)
                or any(unidad is None or unidad['estatus'] != 'DISPONIBLE' for unidad in unidades)
            ):
                messages.error(request, 'Una o más unidades ya no están disponibles. Revisa la selección.')
                paso = 2
            elif solicitud and solicitud.estatus not in (
                SolicitudPrestamo.Estatus.CONFIRMADA,
                SolicitudPrestamo.Estatus.SIN_CONFIRMAR,
            ):
                messages.error(request, 'La reserva ya no está pendiente de atención.')
                paso = 1
            else:
                ahora = timezone.localtime()
                fecha_limite = (
                    timezone.make_aware(datetime.combine(
                        solicitud.fecha,
                        time.fromisoformat(solicitud.bloque.split('-')[1].strip()),
                    ))
                    if solicitud
                    else ahora + timedelta(minutes=90)
                )
                equipos_prestados = []
                for unidad in unidades:
                    equipos_prestados.append({
                        'id': unidad['id'],
                        'id_unico': unidad['id_unico'],
                        'nombre': unidad['nombre'],
                        'cantidad': 1,
                        'prestamo_activo': True,
                        'devuelto': False,
                        'fecha_prestamo': ahora.isoformat(),
                        'fecha_limite': fecha_limite.isoformat(),
                    })

                if solicitud is None:
                    solicitud = SolicitudPrestamo(
                        alumno=alumno,
                        fecha=ahora.date(),
                        bloque='Ventanilla',
                    )
                solicitud.equipos = equipos_prestados
                solicitud.estatus = SolicitudPrestamo.Estatus.ATENDIDA
                solicitud.save()
                alumno.estatus = Usuario.Estatus.CON_PRESTAMO
                alumno.save(update_fields=['estatus'])
                for unidad in unidades:
                    unidad['estatus'] = 'PRESTADO'
                    unidad['observaciones'] = f'Prestado en {solicitud.folio}'
                _sincronizar_inventario_prestamos()

                request.session.pop(session_key, None)
                messages.success(request, f'Préstamo {solicitud.folio} registrado correctamente.')
                return redirect('reservas:prestamo_registrado', folio=solicitud.folio)

    flujo = request.session.get(session_key, flujo)
    alumno = Usuario.objects.filter(id=flujo.get('alumno_id')).first()
    solicitud = SolicitudPrestamo.objects.filter(folio=flujo.get('folio')).first() if flujo.get('folio') else None
    if paso in (2, 3) and not alumno:
        return redirect(f"{request.path}?paso=1")

    if paso == 1:
        return render(request, 'reservas/registrar_prestamo.html', {
            'paso': 1,
            'boleta': flujo.get('boleta', ''),
            'folio': flujo.get('folio', ''),
        })

    if solicitud:
        requeridos = {}
        for item in solicitud.equipos:
            nombre = item.get('nombre', '')
            try:
                cantidad = int(item.get('cantidad', 1))
            except (TypeError, ValueError):
                cantidad = 0
            requeridos[nombre] = requeridos.get(nombre, 0) + cantidad
        unidades_disponibles = [
            unidad for unidad in INVENTARIO_ITEMS
            if unidad['estatus'] == 'DISPONIBLE' and unidad['nombre'] in requeridos
        ]
    else:
        requeridos = {}
        unidades_disponibles = [
            unidad for unidad in INVENTARIO_ITEMS if unidad['estatus'] == 'DISPONIBLE'
        ]

    unidades_por_id_actual = {str(unidad['id']): unidad for unidad in INVENTARIO_ITEMS}
    seleccionadas = [
        unidades_por_id_actual[str(item_id)]
        for item_id in flujo.get('equipo_ids', [])
        if str(item_id) in unidades_por_id_actual
    ]
    return render(request, 'reservas/registrar_prestamo.html', {
        'paso': paso,
        'alumno': alumno,
        'solicitud': solicitud,
        'folio': flujo.get('folio', ''),
        'requeridos': requeridos,
        'unidades_disponibles': unidades_disponibles,
        'equipo_ids': flujo.get('equipo_ids', []),
        'seleccionadas': seleccionadas,
    })


@login_required
def comprobante_prestamo(request, folio):
    solicitud = SolicitudPrestamo.objects.filter(
        folio=folio,
        estatus=SolicitudPrestamo.Estatus.ATENDIDA,
    ).select_related('alumno').first()
    if not solicitud or not any(equipo.get('prestamo_activo') for equipo in solicitud.equipos):
        messages.error(request, 'No se encontró un comprobante de préstamo vigente para ese folio.')
        return redirect('reservas:bandeja_solicitudes' if _es_operador(request.user) else 'reservas:mis_reservas')
    if not _es_operador(request.user) and solicitud.alumno_id != request.user.id:
        return redirect('reservas:mis_reservas')

    fecha_prestamo = next(
        (equipo.get('fecha_prestamo') for equipo in solicitud.equipos if equipo.get('fecha_prestamo')),
        '',
    )
    fecha_limite = next(
        (equipo.get('fecha_limite') for equipo in solicitud.equipos if equipo.get('fecha_limite')),
        '',
    )
    fecha_prestamo = _fecha_hora_formateada(fecha_prestamo)
    fecha_limite = _fecha_hora_formateada(fecha_limite)
    nombre = _nombre_usuario(solicitud.alumno)
    pdf = _generar_comprobante_pdf(
        solicitud,
        fecha_prestamo,
        fecha_limite,
        nombre,
    )
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="comprobante-{solicitud.folio}.pdf"'
    return response


@login_required
def prestamo_registrado(request, folio):
    if not _es_operador(request.user):
        return redirect('reservas:mis_reservas')

    solicitud = SolicitudPrestamo.objects.filter(
        folio=folio,
        estatus=SolicitudPrestamo.Estatus.ATENDIDA,
    ).select_related('alumno').first()
    if not solicitud or not any(equipo.get('prestamo_activo') for equipo in solicitud.equipos):
        messages.error(request, 'No se encontró el préstamo registrado.')
        return redirect('reservas:bandeja_solicitudes')

    return render(request, 'reservas/prestamo_registrado.html', {
        'solicitud': solicitud,
    })


@login_required
def vista_reporte_prestamos(request):
    """Reporte administrativo de las entregas y devoluciones registradas."""
    if not _es_operador(request.user):
        return redirect('reservas:mis_reservas')

    query = request.GET.get('q', '').strip().lower()
    fecha_filtro = request.GET.get('fecha', '').strip()
    estatus_filtro = request.GET.get('estatus', '').strip()
    fecha_obj = None
    fecha_invalida = False
    if fecha_filtro:
        try:
            fecha_obj = datetime.strptime(fecha_filtro, '%Y-%m-%d').date()
        except ValueError:
            fecha_invalida = True
            messages.error(request, 'El formato de fecha del filtro no es válido.')

    solicitudes = SolicitudPrestamo.objects.filter(
        estatus=SolicitudPrestamo.Estatus.ATENDIDA,
    ).select_related('alumno')
    adeudos_por_pieza = {
        (adeudo.solicitud_id, adeudo.id_material): adeudo.estatus
        for adeudo in Adeudo.objects.filter(
            solicitud__in=solicitudes,
        ).only('solicitud_id', 'id_material', 'estatus')
    }
    filas = []
    ahora = timezone.localtime()
    for solicitud in solicitudes:
        if fecha_invalida:
            continue
        alumno_texto = _nombre_usuario(solicitud.alumno)
        for equipo in solicitud.equipos:
            if not isinstance(equipo, dict) or not equipo.get('prestamo_activo'):
                continue
            try:
                entrega = datetime.fromisoformat(equipo.get('fecha_prestamo', ''))
                if timezone.is_naive(entrega):
                    entrega = timezone.make_aware(entrega)
                entrega = timezone.localtime(entrega)
            except (TypeError, ValueError):
                entrega = None
            try:
                devolucion = datetime.fromisoformat(equipo.get('fecha_devolucion', ''))
                if timezone.is_naive(devolucion):
                    devolucion = timezone.make_aware(devolucion)
                devolucion = timezone.localtime(devolucion)
            except (TypeError, ValueError):
                devolucion = None
            try:
                limite = datetime.fromisoformat(equipo.get('fecha_limite', ''))
                if timezone.is_naive(limite):
                    limite = timezone.make_aware(limite)
                limite = timezone.localtime(limite)
            except (TypeError, ValueError):
                limite = None

            id_material = str(equipo.get('id_unico', ''))
            estado_devolucion = equipo.get('estatus_devolucion', '')
            adeudo = adeudos_por_pieza.get((solicitud.pk, id_material))
            if not equipo.get('devuelto'):
                estado_filtro = 'VENCIDO' if limite and limite <= ahora else 'ACTIVO'
                estado = 'Vencido' if estado_filtro == 'VENCIDO' else 'Activo'
                if estado_filtro == 'VENCIDO' and adeudo == Adeudo.Estatus.ACTIVO:
                    estado = 'Vencido con adeudo'
            elif estado_devolucion == 'DANADO':
                estado_filtro = 'DANADO'
                estado = 'Dañado'
                if adeudo == Adeudo.Estatus.ACTIVO:
                    estado = 'Dañado con adeudo'
                elif adeudo == Adeudo.Estatus.LIQUIDADO:
                    estado = 'Dañado (adeudo liquidado)'
            elif estado_devolucion == 'MANTENIMIENTO':
                estado_filtro = 'DEVUELTO'
                estado = 'Devuelto a mantenimiento'
            else:
                estado_filtro = 'DEVUELTO'
                estado = 'Devuelto en buen estado'

            fechas_fila = [momento.date() for momento in (entrega, devolucion) if momento]
            if fecha_obj and fecha_obj not in fechas_fila:
                continue
            equipo_texto = f"{equipo.get('nombre', 'Equipo')} ({id_material})"
            if query and query not in ' '.join((
                solicitud.folio,
                alumno_texto,
                solicitud.alumno.boleta_credencial,
                equipo_texto,
            )).lower():
                continue
            if estatus_filtro and estado_filtro != estatus_filtro:
                continue
            fecha_limite = _fecha_hora_formateada(equipo.get('fecha_limite'))
            filas.append({
                'folio': solicitud.folio,
                'alumno': alumno_texto,
                'boleta': solicitud.alumno.boleta_credencial,
                'equipo': equipo_texto,
                'fecha': entrega.strftime('%d/%m/%Y %H:%M') if entrega else '—',
                'fecha_devolucion': (
                    devolucion.strftime('%d/%m/%Y %H:%M') if devolucion else '—'
                ),
                'fecha_limite': fecha_limite or '—',
                'estatus': estado,
                'estatus_filtro': estado_filtro,
                'entrega_orden': entrega.isoformat() if entrega else '',
                'devolucion_orden': devolucion.isoformat() if devolucion else '',
            })

    campos_orden = (
        'folio', 'alumno', 'equipo', 'fecha_entrega', 'fecha_devolucion', 'estatus'
    )
    orden = request.GET.get('orden', 'fecha_entrega')
    if orden not in campos_orden:
        orden = 'fecha_entrega'
    direccion = request.GET.get('direccion', 'desc')
    if direccion not in ('asc', 'desc'):
        direccion = 'desc'
    claves_orden = {
        'folio': 'folio',
        'alumno': 'alumno',
        'equipo': 'equipo',
        'fecha_entrega': 'entrega_orden',
        'fecha_devolucion': 'devolucion_orden',
        'estatus': 'estatus',
    }
    filas.sort(
        key=lambda fila: fila[claves_orden[orden]].lower(),
        reverse=direccion == 'desc',
    )
    page_obj = Paginator(filas, 20).get_page(request.GET.get('page'))

    return render(request, 'reservas/reporte_prestamos.html', {
        'prestamos': page_obj.object_list,
        'total_registros': len(filas),
        'query': request.GET.get('q', ''),
        'fecha_sel': fecha_filtro,
        'estatus_sel': estatus_filtro,
        'estatus_opciones': (
            ('ACTIVO', 'Activo'),
            ('VENCIDO', 'Vencido'),
            ('DEVUELTO', 'Devuelto'),
            ('DANADO', 'Dañado'),
        ),
        **_contexto_tabla(request, page_obj, campos_orden),
    })


_REPORTE_MENSUAL_PATTERN = re.compile(r'Reporte_Inventario_(\d{4}-\d{2})\.pdf')


@login_required
def vista_reportes_mensuales(request):
    if not _es_operador(request.user):
        return redirect('reservas:mis_reservas')

    query = request.GET.get('q', '').strip()
    carpeta = Path(settings.BASE_DIR) / 'media' / 'reportes_mensuales'
    reportes = []
    if carpeta.is_dir():
        for archivo in carpeta.iterdir():
            coincidencia = _REPORTE_MENSUAL_PATTERN.fullmatch(archivo.name)
            if coincidencia and archivo.is_file() and not archivo.is_symlink():
                reportes.append({
                    'nombre': archivo.name,
                    'periodo': coincidencia.group(1),
                })
    reportes.sort(key=lambda reporte: reporte['periodo'], reverse=True)
    if query:
        query_normalizada = query.lower()
        reportes = [
            reporte for reporte in reportes
            if query_normalizada in reporte['nombre'].lower()
            or query_normalizada in reporte['periodo'].lower()
        ]

    return render(request, 'reservas/reportes_mensuales.html', {
        'reportes': reportes,
        'query': query,
    })


@login_required
def vista_reporte_mensual_pdf(request, nombre_archivo):
    if not _es_operador(request.user):
        return redirect('reservas:mis_reservas')
    if not _REPORTE_MENSUAL_PATTERN.fullmatch(nombre_archivo):
        raise Http404

    carpeta = (Path(settings.BASE_DIR) / 'media' / 'reportes_mensuales').resolve()
    archivo = (carpeta / nombre_archivo).resolve()
    if archivo.parent != carpeta or not archivo.is_file() or archivo.is_symlink():
        raise Http404

    return FileResponse(
        archivo.open('rb'),
        content_type='application/pdf',
        as_attachment=False,
        filename=archivo.name,
    )


@login_required
def vista_bandeja_solicitudes(request):
    """Pantalla 6: Bandeja de Solicitudes y Reservas para Ventanilla (Req. 3.0.3)."""
    if request.user.rol not in ('LABORATORISTA', 'ADMINISTRADOR'):
        return redirect('reservas:mis_reservas')

    if request.method == 'POST':
        folio = request.POST.get('folio')
        accion = request.POST.get('accion')
        solicitud = SolicitudPrestamo.objects.filter(folio=folio).first()
        if solicitud and accion == 'atender':
            return redirect(f"{reverse('reservas:registrar_prestamo')}?folio={solicitud.folio}")
        elif solicitud and accion == 'cancelar':
            if solicitud.estatus in (
                SolicitudPrestamo.Estatus.CONFIRMADA,
                SolicitudPrestamo.Estatus.SIN_CONFIRMAR,
            ):
                solicitud.estatus = SolicitudPrestamo.Estatus.CANCELADA
                solicitud.save(update_fields=['estatus'])
                messages.warning(request, f"Reserva {folio} cancelada por ventanilla.")
            else:
                messages.error(request, 'Solo se pueden cancelar solicitudes que sigan pendientes.')
        elif not solicitud:
            messages.error(request, 'No se encontró la solicitud seleccionada.')
        return redirect('reservas:bandeja_solicitudes')

    q = request.GET.get('q', '').strip().lower()
    estatus_filtro = request.GET.get('estatus', '').strip()
    fecha_filtro = request.GET.get('fecha', '').strip()

    solicitudes = SolicitudPrestamo.objects.select_related('alumno').all()
    if q:
        solicitudes = solicitudes.annotate(
            alumno_nombre=Concat('alumno__first_name', Value(' '), 'alumno__last_name')
        ).filter(
            Q(alumno_nombre__icontains=q)
            | Q(alumno__first_name__icontains=q)
            | Q(alumno__last_name__icontains=q)
            | Q(alumno__boleta_credencial__icontains=q)
            | Q(folio__icontains=q)
        )
    if estatus_filtro:
        solicitudes = solicitudes.filter(estatus=estatus_filtro)
    if fecha_filtro:
        try:
            fecha_obj = datetime.strptime(fecha_filtro, '%Y-%m-%d').date()
            solicitudes = solicitudes.filter(fecha=fecha_obj)
        except ValueError:
            messages.error(request, 'El formato de fecha del filtro no es válido.')
            solicitudes = solicitudes.none()
    filtradas = [_solicitud_a_fila(solicitud) for solicitud in solicitudes]

    context = {
        'solicitudes': filtradas,
        'total_registros': len(filtradas),
        'query': request.GET.get('q', ''),
        'estatus_sel': estatus_filtro,
        'fecha_sel': fecha_filtro,
    }
    return render(request, 'reservas/bandeja_solicitudes.html', context)


@login_required
def vista_devoluciones(request):
    """Pantalla 17: recepción de equipos y registro de daños (Req. 5.0 a 5.1)."""
    if request.user.rol not in ('LABORATORISTA', 'ADMINISTRADOR'):
        return redirect('reservas:mis_reservas')

    accion = request.POST.get('accion', '') if request.method == 'POST' else ''
    entrada = (
        request.POST.get('boleta', '') if request.method == 'POST'
        else request.GET.get('boleta', '')
    ).strip()
    boleta = entrada
    _inicializar_datos_demo(request)
    prestamos = request.session.get('prestamos_activos_demo', [])
    _sincronizar_inventario_prestamos()
    unidad_escaneada = next(
        (item for item in INVENTARIO_ITEMS if item['id_unico'] == entrada),
        None,
    )
    prestamo_db = None
    if entrada:
        solicitudes_activas = SolicitudPrestamo.objects.filter(
            estatus=SolicitudPrestamo.Estatus.ATENDIDA,
        ).select_related('alumno')
        for solicitud in solicitudes_activas:
            equipos_activos = _equipos_prestados(solicitud)
            coincide_equipo = any(
                item.get('id_unico') == entrada for item in equipos_activos
            )
            coincide_boleta = solicitud.alumno.boleta_credencial == entrada
            if equipos_activos and (coincide_equipo or coincide_boleta):
                prestamo_db = {
                    'folio': solicitud.folio,
                    'boleta': solicitud.alumno.boleta_credencial,
                    'estatus': 'ACTIVO',
                    'articulos': [
                        {
                            'id': item['id'],
                            'id_unico': item['id_unico'],
                            'nombre': item['nombre'],
                        }
                        for item in equipos_activos
                    ],
                    'solicitud': solicitud,
                }
                boleta = solicitud.alumno.boleta_credencial
                break

    if prestamo_db:
        prestamo = prestamo_db
    elif unidad_escaneada:
        prestamo = next(
            (
                p for p in prestamos
                if p.get('estatus') == 'ACTIVO'
                and any(
                    articulo.get('id') == unidad_escaneada['id']
                    or articulo.get('id_unico') == entrada
                    for articulo in p.get('articulos', [])
                )
            ),
            None,
        )
        if prestamo:
            boleta = prestamo['boleta']
    else:
        prestamo = next(
            (
                p for p in prestamos
                if p.get('boleta') == boleta and p.get('estatus') == 'ACTIVO'
            ),
            None,
        )
    articulos = []
    if prestamo:
        articulos = [dict(item) for item in prestamo.get('articulos', [])]
        if not articulos:
            articulos = [
                dict(item) for item in INVENTARIO_ITEMS
                if f"({item['id_unico']})" in prestamo.get('equipos', '')
            ]
        for articulo in articulos:
            articulo['estado_seleccionado'] = request.POST.get(
                f"estado_{articulo['id']}", 'DISPONIBLE'
            ) if accion == 'registrar' else 'DISPONIBLE'
            articulo['observaciones_capturadas'] = request.POST.get(
                f"observaciones_{articulo['id']}", ''
            ) if accion == 'registrar' else ''

    if request.method == 'POST' and accion == 'buscar':
        if not boleta:
            messages.error(request, 'Escanea el código de barras o ingresa la boleta del alumno.')
        elif not prestamo:
            messages.warning(request, 'No se encontró un préstamo activo asociado al identificador escaneado.')

    if request.method == 'POST' and accion == 'registrar':
        if not prestamo or not articulos:
            messages.error(request, 'No hay un préstamo activo con artículos pendientes para devolver.')
        else:
            cambios = []
            error = None
            estados_validos = ('DISPONIBLE', 'MANTENIMIENTO', 'DANADO', 'SIN_REPARACION')
            for articulo in articulos:
                estado_raw = request.POST.get(f"estado_{articulo['id']}", '').strip()
                observaciones = request.POST.get(f"observaciones_{articulo['id']}", '').strip()
                unidad = next(
                    (
                        item for item in INVENTARIO_ITEMS
                        if item['id'] == articulo['id']
                        or (articulo.get('id_unico') and item.get('id_unico') == articulo.get('id_unico'))
                    ),
                    None,
                )

                if estado_raw not in estados_validos:
                    error = f"Selecciona el estado de devolución de {articulo['id_unico']}."
                    break
                if not unidad:
                    error = f"El equipo {articulo['id_unico']} no existe en el inventario."
                    break
                if estado_raw != 'DISPONIBLE' and not observaciones:
                    error = f"Las observaciones son obligatorias para reportar daños en {articulo['id_unico']}."
                    break

                estado_inventario = 'DANADO' if estado_raw == 'SIN_REPARACION' else estado_raw
                cambios.append({
                    'articulo': articulo,
                    'unidad': unidad,
                    'estado_raw': estado_raw,
                    'estado': estado_inventario,
                    'observaciones': observaciones,
                })

            if error:
                messages.error(request, error)
            else:
                fecha_registro = timezone.localtime().strftime('%d/%m/%Y %H:%M')
                historial = request.session.get('historial_devoluciones', [])
                for cambio in cambios:
                    articulo = cambio['articulo']
                    unidad = cambio['unidad']
                    unidad['estatus'] = cambio['estado']
                    unidad['observaciones'] = cambio['observaciones']
                    historial.insert(0, {
                        'folio_prestamo': prestamo['folio'],
                        'boleta': boleta,
                        'id_unico': articulo['id_unico'],
                        'nombre': articulo['nombre'],
                        'estatus': cambio['estado_raw'],
                        'observaciones': cambio['observaciones'],
                        'fecha': fecha_registro,
                    })

                if prestamo.get('solicitud'):
                    solicitud = prestamo['solicitud']
                    cambios_por_id = {
                        cambio['articulo']['id_unico']: cambio for cambio in cambios
                    }
                    for item in solicitud.equipos:
                        cambio = cambios_por_id.get(item.get('id_unico'))
                        if cambio:
                            item['devuelto'] = True
                            item['estatus_devolucion'] = cambio['estado']
                            item['observaciones_devolucion'] = cambio['observaciones']
                            item['fecha_devolucion'] = timezone.localtime().isoformat()
                    solicitud.equipos = solicitud.equipos
                    solicitud.save(update_fields=['equipos'])
                    sincronizar_adeudos(alumno=solicitud.alumno, actor=request.user)
                    _actualizar_estatus_alumno(solicitud.alumno)
                    _sincronizar_inventario_prestamos()
                else:
                    prestamo['articulos_devuelto'] = prestamo.get('articulos_devuelto', []) + [
                        cambio['articulo'] for cambio in cambios
                    ]
                    prestamo['articulos'] = []
                    prestamo['estatus'] = 'DEVUELTO'
                    request.session['prestamos_activos_demo'] = prestamos
                request.session['historial_devoluciones'] = historial
                messages.success(request, f"Se registró la devolución del préstamo {prestamo['folio']}.")
                return redirect(f"{request.path}?boleta={boleta}")

    return render(request, 'reservas/devoluciones.html', {
        'boleta': boleta,
        'entrada': entrada,
        'prestamo': prestamo,
        'articulos': articulos,
        'alumno': Usuario.objects.filter(boleta_credencial=boleta, rol='ALUMNO').first() if prestamo else None,
        'historial': request.session.get('historial_devoluciones', [])[:10],
    })


@login_required
@user_passes_test(lambda user: user.rol == Usuario.Rol.ADMINISTRADOR)
def vista_adeudos(request):
    """Administra y exporta adeudos activos y liquidados (Req. 6.2 y 6.2.1)."""
    sincronizar_adeudos()

    adeudos_qs = Adeudo.objects.select_related(
        'alumno',
        'solicitud',
        'creado_por',
        'liquidado_por',
    ).prefetch_related('historial__actor')
    query = request.GET.get('q', '').strip()
    estatus_filtro = request.GET.get('estatus', '').strip()
    fecha_filtro = request.GET.get('fecha', '').strip()
    if query:
        adeudos_qs = adeudos_qs.filter(
            Q(alumno__first_name__icontains=query)
            | Q(alumno__last_name__icontains=query)
            | Q(alumno__boleta_credencial__icontains=query)
            | Q(solicitud__folio__icontains=query)
            | Q(material__icontains=query)
            | Q(id_material__icontains=query)
            | Q(motivo__icontains=query)
        )
    if estatus_filtro:
        adeudos_qs = adeudos_qs.filter(estatus=estatus_filtro)
    if fecha_filtro:
        try:
            fecha_obj = datetime.strptime(fecha_filtro, '%Y-%m-%d').date()
            adeudos_qs = adeudos_qs.filter(creado_en__date=fecha_obj)
        except ValueError:
            adeudos_qs = adeudos_qs.none()
            messages.error(request, 'El formato de fecha del filtro no es válido.')

    if request.method == 'GET' and request.GET.get('exportar') == 'csv':
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="reporte-adeudos.csv"'
        response.write('\ufeff')
        escritor = csv.writer(response)
        escritor.writerow([
            'Folio',
            'Alumno',
            'Boleta',
            'Tipo',
            'Material',
            'Identificador',
            'Motivo',
            'Monto',
            'Pieza de reposición',
            'Estatus',
            'Fecha de registro',
            'Fecha de liquidación',
        ])
        for adeudo in adeudos_qs:
            escritor.writerow([_valor_csv_seguro(valor) for valor in [
                adeudo.solicitud.folio,
                _nombre_usuario(adeudo.alumno),
                adeudo.alumno.boleta_credencial,
                adeudo.get_tipo_display(),
                adeudo.material,
                adeudo.id_material,
                adeudo.motivo,
                adeudo.monto or '',
                adeudo.pieza_reposicion,
                adeudo.get_estatus_display(),
                timezone.localtime(adeudo.creado_en).strftime('%d/%m/%Y %H:%M'),
                timezone.localtime(adeudo.liquidado_en).strftime('%d/%m/%Y %H:%M')
                if adeudo.liquidado_en else '',
            ]])
        return response

    formularios_invalidos = {}
    if request.method == 'POST':
        accion = request.POST.get('accion')
        adeudo = get_object_or_404(
            Adeudo,
            pk=request.POST.get('adeudo_id'),
            estatus=Adeudo.Estatus.ACTIVO,
        )

        if accion == 'valorar':
            form = ValorarAdeudoForm(request.POST)
            if form.is_valid():
                adeudo.monto = form.cleaned_data['monto']
                adeudo.pieza_reposicion = form.cleaned_data['pieza_reposicion']
                adeudo.save(update_fields=['monto', 'pieza_reposicion'])
                detalle = (
                    f'Monto registrado: ${adeudo.monto:.2f}.'
                    if adeudo.monto is not None
                    else f'Pieza de reposición registrada: {adeudo.pieza_reposicion}.'
                )
                HistorialAdeudo.objects.create(
                    adeudo=adeudo,
                    actor=request.user,
                    accion=HistorialAdeudo.Accion.ACTUALIZADO,
                    detalle=detalle,
                )
                messages.success(request, f'Actualizaste el adeudo de {adeudo.alumno.boleta_credencial}.')
                return redirect('reservas:adeudos')
            formularios_invalidos[adeudo.pk] = form

        elif accion == 'liquidar':
            if request.POST.get('confirmar_liquidacion') != 'on':
                messages.error(request, 'Confirma la liquidación antes de levantar la sanción.')
            elif adeudo.monto is None and not adeudo.pieza_reposicion:
                messages.error(request, 'Primero registra el monto o la pieza que debe reponerse.')
            else:
                adeudo.estatus = Adeudo.Estatus.LIQUIDADO
                adeudo.liquidado_en = timezone.now()
                adeudo.liquidado_por = request.user
                adeudo.save(update_fields=['estatus', 'liquidado_en', 'liquidado_por'])
                HistorialAdeudo.objects.create(
                    adeudo=adeudo,
                    actor=request.user,
                    accion=HistorialAdeudo.Accion.LIQUIDADO,
                    detalle='El administrador confirmó el pago o la reposición y levantó el adeudo.',
                )
                _actualizar_estatus_alumno(adeudo.alumno)
                messages.success(
                    request,
                    f'El adeudo quedó liquidado. Se actualizó el estatus de {adeudo.alumno.boleta_credencial}.',
                )
                return redirect('reservas:adeudos')

    campos_orden = ('folio', 'alumno', 'material', 'estatus', 'fecha')
    orden = request.GET.get('orden', 'fecha')
    if orden not in campos_orden:
        orden = 'fecha'
    direccion = request.GET.get('direccion', 'desc')
    if direccion not in ('asc', 'desc'):
        direccion = 'desc'
    claves_orden = {
        'folio': 'solicitud__folio',
        'alumno': 'alumno__boleta_credencial',
        'material': 'material',
        'estatus': 'estatus',
        'fecha': 'creado_en',
    }
    adeudos_qs = adeudos_qs.order_by(
        ('-' if direccion == 'desc' else '') + claves_orden[orden]
    )
    total_registros = adeudos_qs.count()
    page_obj = Paginator(adeudos_qs, 20).get_page(request.GET.get('page'))
    adeudos = list(page_obj.object_list)
    for adeudo in adeudos:
        adeudo.form_valoracion = formularios_invalidos.get(adeudo.pk) or ValorarAdeudoForm(
            initial={
                'monto': adeudo.monto,
                'pieza_reposicion': adeudo.pieza_reposicion,
            }
        )

    activos = adeudos_qs.filter(estatus=Adeudo.Estatus.ACTIVO)
    contexto_tabla = _contexto_tabla(request, page_obj, campos_orden)
    return render(request, 'reservas/adeudos.html', {
        'adeudos': adeudos,
        'total_registros': total_registros,
        'total_activos': activos.count(),
        'total_monto': sum(
            monto for monto in adeudos_qs.values_list('monto', flat=True)
            if monto is not None
        ),
        'pendientes_valoracion': activos.filter(
            monto__isnull=True,
            pieza_reposicion='',
        ).count(),
        'query': query,
        'estatus_sel': estatus_filtro,
        'fecha_sel': fecha_filtro,
        **contexto_tabla,
    })


@login_required
@user_passes_test(lambda user: user.rol == Usuario.Rol.ADMINISTRADOR)
@require_GET
def notificaciones_administrador(_request):
    """Devuelve eventos de solicitudes nuevas, préstamos vencidos e intentos bloqueados (Req. 3.1 y 6.1.1)."""
    ahora = timezone.localtime()
    sincronizar_adeudos(ahora=ahora)
    eventos = []

    for intento in obtener_intentos_bloqueados_recientes(limite=25):
        if intento.get('texto_directo'):
            mensaje = f"Intento de préstamo bloqueado (Req. 3.1): {intento['texto_directo']}"
        else:
            mensaje = (
                f"Intento de préstamo bloqueado (Req. 3.1): {intento.get('alumno')} "
                f"({intento.get('boleta')}) intentó solicitar material teniendo "
                f"{intento.get('motivo')} ({intento.get('hora')})."
            )
        eventos.append({
            'id': intento['id'],
            'mensaje': mensaje,
        })

    pendientes = SolicitudPrestamo.objects.filter(
        estatus__in=(
            SolicitudPrestamo.Estatus.CONFIRMADA,
            SolicitudPrestamo.Estatus.SIN_CONFIRMAR,
        ),
    ).select_related('alumno')
    for solicitud in pendientes:
        eventos.append({
            'id': f'solicitud:{solicitud.pk}',
            'mensaje': (
                f'Nueva solicitud {solicitud.folio} de '
                f'{_nombre_usuario(solicitud.alumno)}.'
            ),
        })

    for vencido in obtener_prestamos_vencidos(ahora=ahora):
        solicitud = vencido['solicitud']
        equipo = vencido['equipo']
        eventos.append({
            'id': f"vencido:{solicitud.pk}:{equipo.get('id_unico', '')}",
            'mensaje': (
                f"Préstamo vencido: {equipo.get('nombre', 'Equipo')} "
                f"({solicitud.folio}), alumno {_nombre_usuario(solicitud.alumno)}."
            ),
        })

    return JsonResponse({'eventos': eventos})


@login_required
def vista_historial_prestamos(request):
    """Historial unificado de préstamos para Alumno, Laboratorista y Administrador."""
    es_operador = _es_operador(request.user)
    query = request.GET.get('q', '').strip().lower()
    estado_filtro = request.GET.get('estado', '').strip()
    fecha_filtro = request.GET.get('fecha', '').strip()

    fecha_obj = None
    if fecha_filtro:
        try:
            fecha_obj = datetime.strptime(fecha_filtro, '%Y-%m-%d').date()
        except ValueError:
            messages.error(request, 'El formato de fecha del filtro no es válido.')

    solicitudes_qs = SolicitudPrestamo.objects.select_related('alumno').order_by('-creada')
    if not es_operador:
        solicitudes_qs = solicitudes_qs.filter(alumno=request.user)

    solicitudes = list(solicitudes_qs)
    adeudos_por_pieza = {}
    for adeudo in Adeudo.objects.filter(solicitud__in=solicitudes):
        adeudos_por_pieza[(adeudo.solicitud_id, adeudo.id_material)] = adeudo

    ahora = timezone.localtime()
    registros = []

    for solicitud in solicitudes:
        alumno_nombre = _nombre_usuario(solicitud.alumno)
        boleta = solicitud.alumno.boleta_credencial
        equipos_lista = solicitud.equipos if isinstance(solicitud.equipos, list) else []

        if not equipos_lista:
            equipos_lista = [{
                'nombre': 'Sin detalle de equipo',
                'id_unico': '',
                'cantidad': 1,
            }]

        for equipo in equipos_lista:
            if not isinstance(equipo, dict):
                continue

            id_material = str(equipo.get('id_unico', '')).strip()
            nombre_material = equipo.get('nombre', 'Equipo de laboratorio')
            cantidad = equipo.get('cantidad', 1)

            try:
                entrega = datetime.fromisoformat(equipo.get('fecha_prestamo', ''))
                if timezone.is_naive(entrega):
                    entrega = timezone.make_aware(entrega)
                entrega = timezone.localtime(entrega)
            except (TypeError, ValueError):
                entrega = timezone.localtime(solicitud.creada) if solicitud.creada else None

            try:
                devolucion = datetime.fromisoformat(equipo.get('fecha_devolucion', ''))
                if timezone.is_naive(devolucion):
                    devolucion = timezone.make_aware(devolucion)
                devolucion = timezone.localtime(devolucion)
            except (TypeError, ValueError):
                devolucion = None

            try:
                limite = datetime.fromisoformat(equipo.get('fecha_limite', ''))
                if timezone.is_naive(limite):
                    limite = timezone.make_aware(limite)
                limite = timezone.localtime(limite)
            except (TypeError, ValueError):
                limite = None

            adeudo = adeudos_por_pieza.get((solicitud.pk, id_material))
            estado_devolucion = equipo.get('estatus_devolucion', '')
            devuelto = bool(equipo.get('devuelto'))

            if adeudo and adeudo.tipo == Adeudo.Tipo.DANADO:
                resultado = 'DANADO'
                etiqueta_estado = (
                    'Dañado (Adeudo activo)'
                    if adeudo.estatus == Adeudo.Estatus.ACTIVO
                    else 'Dañado (Adeudo liquidado)'
                )
                detalle = adeudo.motivo or equipo.get('observaciones_devolucion', '')
            elif estado_devolucion == 'DANADO':
                resultado = 'DANADO'
                etiqueta_estado = 'Dañado'
                detalle = equipo.get('observaciones_devolucion', '')
            elif adeudo and adeudo.tipo == Adeudo.Tipo.NO_DEVUELTO:
                resultado = 'NO_DEVUELTO'
                etiqueta_estado = (
                    'No devuelto (Adeudo activo)'
                    if adeudo.estatus == Adeudo.Estatus.ACTIVO
                    else 'No devuelto (Adeudo liquidado)'
                )
                detalle = adeudo.motivo or 'Préstamo no devuelto dentro del plazo.'
            elif (
                solicitud.estatus == SolicitudPrestamo.Estatus.ATENDIDA
                and equipo.get('prestamo_activo')
                and not devuelto
                and limite
                and limite <= ahora
            ):
                resultado = 'NO_DEVUELTO'
                etiqueta_estado = 'No devuelto / Vencido'
                detalle = equipo.get('observaciones_devolucion', 'Plazo de devolución vencido.')
            elif devuelto or (
                solicitud.estatus == SolicitudPrestamo.Estatus.ATENDIDA
                and not equipo.get('prestamo_activo')
            ):
                resultado = 'DEVUELTO'
                etiqueta_estado = (
                    'Devuelto a mantenimiento'
                    if estado_devolucion == 'MANTENIMIENTO'
                    else 'Devuelto'
                )
                detalle = equipo.get('observaciones_devolucion', '')
            elif solicitud.estatus == SolicitudPrestamo.Estatus.ATENDIDA:
                resultado = 'ACTIVO'
                etiqueta_estado = 'En préstamo'
                detalle = f"Bloque: {solicitud.bloque}"
            elif solicitud.estatus == SolicitudPrestamo.Estatus.CANCELADA:
                resultado = 'CANCELADA'
                etiqueta_estado = 'Cancelada'
                detalle = f"Bloque: {solicitud.bloque}"
            else:
                resultado = 'PENDIENTE'
                etiqueta_estado = solicitud.get_estatus_display()
                detalle = f"Fecha reservada: {solicitud.fecha.strftime('%d/%m/%Y')} ({solicitud.bloque})"

            if fecha_obj:
                fechas_comparar = {solicitud.fecha}
                if entrega:
                    fechas_comparar.add(entrega.date())
                if devolucion:
                    fechas_comparar.add(devolucion.date())
                if fecha_obj not in fechas_comparar:
                    continue

            if estado_filtro and resultado != estado_filtro:
                continue

            if query:
                texto_busqueda = ' '.join((
                    solicitud.folio,
                    alumno_nombre,
                    boleta,
                    nombre_material,
                    id_material,
                    etiqueta_estado,
                    detalle,
                )).lower()
                if query not in texto_busqueda:
                    continue

            registros.append({
                'folio': solicitud.folio,
                'alumno_nombre': alumno_nombre,
                'matricula': boleta,
                'material_nombre': nombre_material,
                'id_material': id_material,
                'cantidad': cantidad,
                'fecha_prestamo': entrega,
                'fecha_devolucion': devolucion,
                'fecha_limite': limite,
                'resultado': resultado,
                'etiqueta_estado': etiqueta_estado,
                'detalle': detalle,
                'tiene_adeudo': adeudo is not None,
            })

    resumen = {
        'total': len(registros),
        'devueltos': sum(1 for r in registros if r['resultado'] == 'DEVUELTO'),
        'no_devueltos': sum(1 for r in registros if r['resultado'] == 'NO_DEVUELTO'),
        'danados': sum(1 for r in registros if r['resultado'] == 'DANADO'),
    }

    return render(request, 'reservas/historial_prestamos.html', {
        'registros': registros,
        'resumen': resumen,
        'es_operador': es_operador,
        'query': request.GET.get('q', ''),
        'estado_sel': estado_filtro,
        'fecha_sel': fecha_filtro,
    })

