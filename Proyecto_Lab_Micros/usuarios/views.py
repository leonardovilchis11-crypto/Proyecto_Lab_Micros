import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login as auth_login, logout as auth_logout
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.views.decorators.http import require_POST

from inventario.views import INVENTARIO_ITEMS
from reservas.models import Adeudo, SolicitudPrestamo
from reservas.services import (
    obtener_alertas_prestamo,
    obtener_prestamos_vencidos,
    sincronizar_adeudos,
)
from .forms import (
    EditarUsuarioForm,
    LoginForm,
    RegistroAlumnoForm,
    RegistroLaboratoristaPublicoForm,
    RegistroPersonalForm,
)
from .models import Usuario

logger = logging.getLogger(__name__)


def _iterar_equipos(solicitud):
    """Itera de forma segura sobre los equipos almacenados en una solicitud."""
    equipos = getattr(solicitud, 'equipos', None)
    if isinstance(equipos, list):
        return [item for item in equipos if isinstance(item, dict)]
    if isinstance(equipos, dict):
        return [equipos]
    return []


def _etiqueta_usuario(usuario):
    """Obtiene un nombre legible del usuario sin depender de propiedades opcionales."""
    nombre_prop = getattr(usuario, 'nombre_completo', None)
    if nombre_prop:
        return nombre_prop
    nombre_completo = f"{getattr(usuario, 'first_name', '')} {getattr(usuario, 'last_name', '')}".strip()
    return nombre_completo or getattr(usuario, 'username', '') or getattr(usuario, 'boleta_credencial', '')


def login_view(request):
    """Inicio de sesión con nombre/usuario, boleta/credencial y clave, conservando datos al fallar."""
    if request.user.is_authenticated:
        return redirect('dashboard')

    if request.method == 'POST':
        form = LoginForm(request, data=request.POST)
        if form.is_valid():
            auth_login(request, form.get_user())
            siguiente = request.GET.get('next') or request.POST.get('next')
            if siguiente and siguiente.startswith('/'):
                return redirect(siguiente)
            return redirect('dashboard')
    else:
        form = LoginForm(request)

    return render(request, 'usuarios/login.html', {'form': form})


def registrar_alumno(request):
    if request.method == 'POST':
        form = RegistroAlumnoForm(request.POST)
        if form.is_valid():
            alumno = form.save(commit=False)
            alumno.set_password(form.cleaned_data['password'])
            alumno.rol = Usuario.Rol.ALUMNO
            alumno.save()
            messages.success(request, 'Registro de alumno completado. Ya puedes iniciar sesión.')
            return redirect('login')
    else:
        form = RegistroAlumnoForm()
    return render(request, 'usuarios/registro_alumno.html', {'form': form})


@login_required
def mi_cuenta(request):
    usuario = get_object_or_404(Usuario, pk=request.user.pk)

    if usuario.rol == Usuario.Rol.ALUMNO:
        sincronizar_adeudos(alumno=usuario)
        usuario.refresh_from_db(fields=['estatus'])

    return render(request, 'usuarios/mi_cuenta.html', {'usuario': usuario})


def _estado_bloqueo_usuario(usuario_objetivo):
    """Determina si el perfil puede eliminarse y el mensaje exacto de bloqueo."""
    prestamos_activos = sum(
        1
        for solicitud in SolicitudPrestamo.objects.filter(
            alumno=usuario_objetivo,
            estatus=SolicitudPrestamo.Estatus.ATENDIDA,
        )
        for equipo in _iterar_equipos(solicitud)
        if equipo.get('prestamo_activo') and not equipo.get('devuelto')
    )

    adeudos_activos = Adeudo.objects.filter(
        alumno=usuario_objetivo,
        estatus=Adeudo.Estatus.ACTIVO,
    ).count()

    estatus_str = str(getattr(usuario_objetivo, 'estatus', '') or '').upper()
    esta_sancionado = (estatus_str == Usuario.Estatus.SANCIONADO) or ('SANCIONADO' in estatus_str)
    tiene_prestamo_activo = (
        prestamos_activos > 0
        or ('PRESTAMO' in estatus_str.replace('É', 'E'))
        or adeudos_activos > 0
    )

    if esta_sancionado:
        return False, "No se puede eliminar porque no se ha devuelto el material."
    if tiene_prestamo_activo:
        return False, "No se puede eliminar porque tiene préstamo activo."
    return True, ""


@login_required
@user_passes_test(lambda u: u.rol == Usuario.Rol.ADMINISTRADOR)
def padron_usuarios(request):
    query = request.GET.get('q', '').strip()
    usuarios_qs = Usuario.objects.all()
    if query:
        usuarios_qs = usuarios_qs.filter(
            Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(boleta_credencial__icontains=query)
        )

    usuarios = list(usuarios_qs.order_by('boleta_credencial', 'id'))
    for u in usuarios:
        if u.pk == request.user.pk:
            u.puede_eliminarse = False
            u.motivo_bloqueo = "No puedes eliminar tu propia cuenta de Administrador activa."
        else:
            puede, motivo = _estado_bloqueo_usuario(u)
            u.puede_eliminarse = puede
            u.motivo_bloqueo = motivo

    return render(
        request,
        'usuarios/padron_usuarios.html',
        {
            'usuarios': usuarios,
            'query': query,
            'usuario': request.user,
        },
    )


@login_required
@user_passes_test(lambda u: u.rol == Usuario.Rol.ADMINISTRADOR)
def editar_usuario(request, user_id):
    """Permite al Administrador editar los datos, rol o estatus de un usuario."""
    usuario_objetivo = get_object_or_404(Usuario, id=user_id)

    if request.method == 'POST':
        form = EditarUsuarioForm(request.POST, instance=usuario_objetivo)
        if form.is_valid():
            usuario_editado = form.save()
            messages.success(
                request,
                f"Los datos de {_etiqueta_usuario(usuario_editado)} ({usuario_editado.boleta_credencial}) fueron actualizados.",
            )
            return redirect('padron_usuarios')
    else:
        form = EditarUsuarioForm(instance=usuario_objetivo)

    return render(
        request,
        'usuarios/editar_usuario.html',
        {
            'form': form,
            'usuario_objetivo': usuario_objetivo,
            'usuario': request.user,
        },
    )


@login_required
@user_passes_test(lambda u: u.rol == Usuario.Rol.ADMINISTRADOR)
def eliminar_usuario(request, user_id):
    """Pantalla 7 / REQ-1.5 y 1.5.1: Eliminar usuario con validación de adeudos y préstamos."""
    usuario_a_eliminar = get_object_or_404(Usuario, id=user_id)

    if usuario_a_eliminar == request.user:
        return render(
            request,
            'usuarios/error_eliminacion.html',
            {
                'mensaje': 'No puedes eliminar tu propia cuenta de Administrador activa.',
                'usuario': request.user,
            },
        )

    puede, motivo = _estado_bloqueo_usuario(usuario_a_eliminar)
    if not puede:
        return render(
            request,
            'usuarios/error_eliminacion.html',
            {
                'mensaje': motivo,
                'usuario': request.user,
            },
        )

    if request.method == 'POST':
        boleta = usuario_a_eliminar.boleta_credencial
        usuario_a_eliminar.delete()
        messages.success(request, f'El usuario {boleta} fue eliminado correctamente del padrón.')
        return redirect('padron_usuarios')

    return render(
        request,
        'usuarios/eliminar_usuario.html',
        {
            'usuario_objetivo': usuario_a_eliminar,
            'usuario': request.user,
        },
    )


@login_required
def dashboard(request):
    """Pantalla 9: Panel de Inicio Operativo según el rol del usuario."""
    loan_alerts = []
    admin_summary = None
    if request.user.rol == Usuario.Rol.ALUMNO:
        sincronizar_adeudos(alumno=request.user)
        loan_alerts = obtener_alertas_prestamo(request.user)
    elif request.user.rol in (
        Usuario.Rol.ADMINISTRADOR,
        Usuario.Rol.LABORATORISTA,
    ):
        if request.user.rol == Usuario.Rol.ADMINISTRADOR:
            sincronizar_adeudos()

        prestamos_activos = 0
        solicitudes_activas = SolicitudPrestamo.objects.filter(
            estatus=SolicitudPrestamo.Estatus.ATENDIDA,
        )
        for solicitud in solicitudes_activas:
            prestamos_activos += sum(
                1 for equipo in _iterar_equipos(solicitud)
                if equipo.get('prestamo_activo') and not equipo.get('devuelto')
            )

        vencidos = obtener_prestamos_vencidos() or []
        admin_summary = {
            'prestamos_activos': prestamos_activos,
            'prestamos_vencidos': len(vencidos),
            'solicitudes_pendientes': SolicitudPrestamo.objects.filter(
                estatus__in=(
                    SolicitudPrestamo.Estatus.CONFIRMADA,
                    SolicitudPrestamo.Estatus.SIN_CONFIRMAR,
                )
            ).count(),
            'equipos_mantenimiento': sum(
                1 for equipo in INVENTARIO_ITEMS
                if isinstance(equipo, dict) and equipo.get('estatus') == 'MANTENIMIENTO'
            ),
        }

    return render(
        request,
        'usuarios/dashboard.html',
        {
            'usuario': request.user,
            'loan_alerts': loan_alerts,
            'admin_summary': admin_summary,
        },
    )


@require_POST
def mantener_sesion(request):
    if not request.user.is_authenticated:
        return JsonResponse({'ok': False}, status=401)
    return JsonResponse({'ok': True})


def cerrar_sesion(request):
    por_inactividad = (
        request.POST.get('inactividad') == '1'
        or request.GET.get('inactividad') == '1'
    )
    auth_logout(request)
    destino = reverse('login')
    if por_inactividad:
        destino = f'{destino}?inactividad=1'
    return redirect(destino)


@login_required
@user_passes_test(lambda u: u.rol == Usuario.Rol.ADMINISTRADOR)
def registrar_personal(request):
    """Pantalla 3 / REQ-1.0.3: Alta de personal operativo (Solo Admin)."""
    if request.method == 'POST':
        form = RegistroPersonalForm(request.POST)
        if form.is_valid():
            personal = form.save(commit=False)
            if not getattr(personal, 'rol', None):
                personal.rol = form.cleaned_data.get('rol') or Usuario.Rol.LABORATORISTA
            personal.set_password(form.cleaned_data['password'])
            personal.save()
            messages.success(
                request,
                f"Personal operativo {_etiqueta_usuario(personal)} ({personal.boleta_credencial}) registrado correctamente.",
            )
            return redirect('padron_usuarios')
    else:
        form = RegistroPersonalForm()
    return render(
        request,
        'usuarios/registro_personal.html',
        {
            'form': form,
            'usuario': request.user,
        },
    )


def solicitar_recuperacion_clave(request):
    """Paso 1 (Req. 1.1.3): Envía enlace real vía Gmail SMTP buscando en correo_institucional."""
    if request.method == 'POST':
        correo = request.POST.get('email', '').strip()
        boleta = request.POST.get('boleta_credencial', '').strip()

        filtro = Q(correo_institucional__iexact=correo) | Q(email__iexact=correo)
        usuario = Usuario.objects.filter(filtro).first()
        if boleta and usuario and usuario.boleta_credencial != boleta:
            usuario = None

        if usuario:
            destino = usuario.correo_institucional or usuario.email
            if destino:
                uid = urlsafe_base64_encode(force_bytes(usuario.pk))
                token = default_token_generator.make_token(usuario)
                ruta = reverse('password_reset_confirm', kwargs={'uidb64': uid, 'token': token})
                enlace = request.build_absolute_uri(ruta)

                try:
                    send_mail(
                        subject='[ESIME Culhuacán] Restablecimiento de contraseña',
                        message=(
                            f'Hola {usuario.first_name or usuario.boleta_credencial},\n\n'
                            f'Para crear una nueva contraseña en el Sistema del Laboratorio de Microprocesadores, '
                            f'entra al siguiente enlace:\n\n{enlace}\n\n'
                            f'Si no solicitaste este cambio, ignora este mensaje.\n\n'
                            f'Atentamente,\nLaboratorio de Microprocesadores — ESIME Culhuacán'
                        ),
                        from_email=settings.DEFAULT_FROM_EMAIL,
                        recipient_list=[destino],
                        fail_silently=False,
                    )
                except Exception:
                    logger.exception("Error al enviar correo de recuperación a %s", destino)

        return redirect('password_reset_done')

    return render(request, 'usuarios/recuperar_clave.html')


def seleccionar_tipo_registro(request):
    """Pantalla intermedia desde el login para elegir perfil Alumno o Laboratorista."""
    return render(request, 'usuarios/seleccionar_registro.html')


def registrar_laboratorista_publico(request):
    """Formulario de registro abierto para personal Laboratorista."""
    if request.method == 'POST':
        form = RegistroLaboratoristaPublicoForm(request.POST)
        if form.is_valid():
            lab = form.save(commit=False)
            lab.set_password(form.cleaned_data['password'])
            lab.rol = Usuario.Rol.LABORATORISTA
            lab.save()
            return redirect('login')
    else:
        form = RegistroLaboratoristaPublicoForm()
    return render(request, 'usuarios/registro_laboratorista.html', {'form': form})

