from django.core.cache import cache

from reservas.models import Adeudo, SolicitudPrestamo
from reservas.services import obtener_alertas_prestamo, obtener_prestamos_vencidos

try:
    from reservas.views import obtener_intentos_bloqueados_recientes
except ImportError:
    obtener_intentos_bloqueados_recientes = None


def _obtener_bloqueos_admin():
    if callable(obtener_intentos_bloqueados_recientes):
        return obtener_intentos_bloqueados_recientes(limite=5)
    return cache.get('alertas_intento_prestamo_bloqueado', [])


def notificaciones_interfaz(request):
    if not getattr(request, 'user', None) or not request.user.is_authenticated:
        return {'notificaciones': [], 'notificaciones_no_leidas': 0}

    notifs = []
    usuario = request.user
    rol = getattr(usuario, 'rol', None)

    if rol == 'ALUMNO':
        for alerta in obtener_alertas_prestamo(usuario):
            if isinstance(alerta, dict):
                material = alerta.get('material', 'Equipo de laboratorio')
                folio = alerta.get('folio', '')
                limite = alerta.get('hora_limite') or alerta.get('fecha_limite', '')
                detalle_folio = f' ({folio})' if folio else ''
                detalle_limite = f' — Límite: {limite}' if limite else ''
                mensaje = f'Préstamo activo de {material}{detalle_folio}{detalle_limite}.'
            else:
                mensaje = str(alerta)
            notifs.append({
                'titulo': 'Aviso de préstamo',
                'mensaje': mensaje,
                'tipo': 'warning',
            })

        adeudos_activos = Adeudo.objects.filter(alumno=usuario, estatus='ACTIVO').count()
        if adeudos_activos:
            notifs.append({
                'titulo': 'Adeudo pendiente',
                'mensaje': f'Tienes {adeudos_activos} adeudo(s) activo(s) pendiente(s) de liquidar.',
                'tipo': 'danger',
            })

        solicitudes_listas = SolicitudPrestamo.objects.filter(
            alumno=usuario,
            estatus=SolicitudPrestamo.Estatus.CONFIRMADA,
        ).count()
        if solicitudes_listas:
            notifs.append({
                'titulo': 'Solicitud confirmada',
                'mensaje': f'Tienes {solicitudes_listas} solicitud(es) confirmada(s) lista(s) para pasar al laboratorio.',
                'tipo': 'info',
            })

        prestamos_aceptados = SolicitudPrestamo.objects.filter(
            alumno=usuario,
            estatus=SolicitudPrestamo.Estatus.ATENDIDA,
        ).count()
        if prestamos_aceptados:
            notifs.append({
                'titulo': 'Préstamo aceptado / atendido',
                'mensaje': f'Tienes {prestamos_aceptados} solicitud(es) de préstamo atendida(s) o aceptada(s).',
                'tipo': 'success',
            })
    else:
        if rol == 'ADMINISTRADOR':
            for intento in _obtener_bloqueos_admin():
                if isinstance(intento, dict):
                    if intento.get('texto_directo'):
                        mensaje = intento['texto_directo']
                    else:
                        mensaje = (
                            f"{intento.get('alumno', 'Alumno')} ({intento.get('boleta', '')}) intentó solicitar "
                            f"material teniendo {intento.get('motivo', 'restricción')} ({intento.get('hora', '')})."
                        )
                else:
                    mensaje = str(intento)
                notifs.append({
                    'titulo': 'Intento bloqueado (Req. 3.1)',
                    'mensaje': mensaje,
                    'tipo': 'danger',
                })

        adeudos_sistema = Adeudo.objects.filter(estatus=Adeudo.Estatus.ACTIVO).count()
        if adeudos_sistema:
            notifs.append({
                'titulo': 'Adeudos activos en el sistema',
                'mensaje': f'Hay {adeudos_sistema} adeudo(s) activo(s) por seguimiento.',
                'tipo': 'danger',
            })

        vencidos = len(obtener_prestamos_vencidos())
        if vencidos:
            notifs.append({
                'titulo': 'Préstamos vencidos',
                'mensaje': f'Hay {vencidos} préstamo(s) vencido(s) por revisar.',
                'tipo': 'danger',
            })

        pendientes = SolicitudPrestamo.objects.filter(
            estatus__in=(
                SolicitudPrestamo.Estatus.CONFIRMADA,
                SolicitudPrestamo.Estatus.SIN_CONFIRMAR,
            )
        ).count()
        if pendientes:
            notifs.append({
                'titulo': 'Solicitudes de préstamo pendientes',
                'mensaje': f'Hay {pendientes} solicitud(es) de préstamo pendiente(s) de atender.',
                'tipo': 'warning',
            })

        aceptadas = SolicitudPrestamo.objects.filter(
            estatus=SolicitudPrestamo.Estatus.ATENDIDA,
        ).count()
        if aceptadas:
            notifs.append({
                'titulo': 'Préstamos aceptados / entregados',
                'mensaje': f'Hay {aceptadas} solicitud(es) de préstamo atendida(s) en el sistema.',
                'tipo': 'info',
            })

    return {
        'notificaciones': notifs,
        'notificaciones_no_leidas': len(notifs),
    }


def carrito_interfaz(request):
    if not getattr(request, 'user', None) or not request.user.is_authenticated:
        return {'carrito_count': 0}

    session = getattr(request, 'session', {})
    carrito = session.get('carrito_solicitud', [])

    if isinstance(carrito, list):
        total = 0
        for item in carrito:
            if isinstance(item, dict):
                try:
                    total += int(item.get('cantidad', 1) or 1)
                except (TypeError, ValueError):
                    total += 1
            else:
                try:
                    total += int(item or 1)
                except (TypeError, ValueError):
                    total += 1
    elif isinstance(carrito, dict):
        total = len(carrito)
    else:
        total = 0

    return {'carrito_count': total}

