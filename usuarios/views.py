# views.py

from datetime import date, timedelta
from django.utils import timezone
from django.db.models import Q
from django.contrib.auth.models import Group, Permission

from rest_framework import viewsets, status, permissions, filters
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.authentication import JWTAuthentication

from .models import Usuario, Bitacora
from .serializers import (
    UsuarioSerializer,
    LoginSerializer,
    GroupSerializer,
    PermissionSerializer,
    BitacoraSerializer,
)

# Utilidad de correo/códigos
from utils.email_utils import generar_codigo_verificacion, enviar_codigo_verificacion
# Utilidad de bitácora
from .utils.bitacora_utils import registrar_bitacora


# ========== Helper para registrar bitácora de forma segura ==========
def log_bitacora(
    request,
    accion: str,
    modulo: str | None = None,
    detalle: str | None = None,
    objeto_afectado: str | None = None,
    referencia_id: int | str | None = None,
    dispositivo: str = "web",
    usuario_override=None,
):
    """
    Envuelve registrar_bitacora en try/except para no romper el flujo principal.
    """
    try:
        registrar_bitacora(
            request=request,
            accion=accion,
            modulo=modulo,
            detalle=detalle,
            objeto_afectado=objeto_afectado,
            referencia_id=referencia_id,
            dispositivo=dispositivo,
            usuario_override=usuario_override,
        )
    except Exception:
        # Intencionalmente silenciado: no debe provocar 500 en las vistas
        pass


# ======================================================
#                  VISTAS DE REGISTRO/VERIFICACIÓN
# ======================================================

class EliminarRegistroPendienteView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        email = (request.data.get('email') or '').strip().lower()  # normalize

        if not email:
            return Response({'error': 'El correo es requerido'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            user = Usuario.objects.get(email=email)

            if user.activo:
                return Response({'error': 'Este usuario ya está verificado, no se puede eliminar.'}, status=status.HTTP_400_BAD_REQUEST)

            user_id = user.id
            user.delete()

            # Bitácora
            log_bitacora(
                request,
                accion="DELETE",
                modulo="Registro",
                detalle=f"Eliminación de registro pendiente para {email}",
                objeto_afectado="Usuario",
                referencia_id=user_id,
                usuario_override=None,  # AllowAny
            )

            return Response({'message': 'Registro eliminado correctamente'}, status=status.HTTP_200_OK)

        except Usuario.DoesNotExist:
            return Response({'error': 'Usuario no encontrado'}, status=status.HTTP_404_NOT_FOUND)


class VerificarCodigoView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        email = (request.data.get('email') or '').strip().lower()
        codigo = (request.data.get('codigo') or '').strip()

        if not email or not codigo:
            return Response({'error': 'Email y código son requeridos'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            user = Usuario.objects.get(email=email)

            if user.activo:
                # Bitácora (opcional)
                log_bitacora(
                    request,
                    accion="VERIFY",
                    modulo="Registro",
                    detalle=f"Usuario ya verificado: {email}",
                    objeto_afectado="Usuario",
                    referencia_id=user.id,
                    usuario_override=user,
                )
                return Response({'message': 'Este usuario ya está verificado'}, status=status.HTTP_200_OK)

            if user.codigo_verificacion != codigo:
                log_bitacora(
                    request,
                    accion="VERIFY_FAIL",
                    modulo="Registro",
                    detalle=f"Código incorrecto para {email}",
                    objeto_afectado="Usuario",
                    referencia_id=user.id,
                    usuario_override=None,
                )
                return Response({'error': 'Código incorrecto'}, status=status.HTTP_400_BAD_REQUEST)

            if user.expiracion_codigo and timezone.now() > user.expiracion_codigo:
                log_bitacora(
                    request,
                    accion="VERIFY_FAIL",
                    modulo="Registro",
                    detalle=f"Código expirado para {email}",
                    objeto_afectado="Usuario",
                    referencia_id=user.id,
                    usuario_override=None,
                )
                return Response({'error': 'El código ha expirado'}, status=status.HTTP_400_BAD_REQUEST)

            user.activo = True
            user.codigo_verificacion = None
            user.expiracion_codigo = None
            user.save()

            log_bitacora(
                request,
                accion="VERIFY",
                modulo="Registro",
                detalle=f"Cuenta verificada exitosamente para {email}",
                objeto_afectado="Usuario",
                referencia_id=user.id,
                usuario_override=user,
            )

            return Response({'message': 'Cuenta verificada exitosamente'}, status=status.HTTP_200_OK)

        except Usuario.DoesNotExist:
            return Response({'error': 'Usuario no encontrado'}, status=status.HTTP_404_NOT_FOUND)


class ReenviarCodigoView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        email = (request.data.get('email') or '').strip().lower()

        if not email:
            return Response({'error': 'El correo es requerido'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            user = Usuario.objects.get(email=email)

            if user.activo:
                log_bitacora(
                    request,
                    accion="RESEND_SKIP",
                    modulo="Registro",
                    detalle=f"Intento de reenvío en usuario ya verificado: {email}",
                    objeto_afectado="Usuario",
                    referencia_id=user.id,
                    usuario_override=user,
                )
                return Response({'message': 'Este usuario ya está verificado'}, status=status.HTTP_200_OK)

            # --- Cooldown simple (60s aprox) usando la expiración como referencia ---
            # Si faltan > 9 minutos para que expire, asumimos que se generó hace < 60s.
            if user.expiracion_codigo and (user.expiracion_codigo - timezone.now()) > timedelta(minutes=9):
                return Response({'error': 'Espera un momento antes de pedir otro código.'}, status=status.HTTP_429_TOO_MANY_REQUESTS)

            nuevo_codigo = generar_codigo_verificacion()
            user.codigo_verificacion = nuevo_codigo
            user.expiracion_codigo = timezone.now() + timedelta(minutes=10)
            user.save()

            enviado = enviar_codigo_verificacion(user.email, nuevo_codigo)
            if not enviado:
                log_bitacora(
                    request,
                    accion="RESEND_FAIL",
                    modulo="Registro",
                    detalle=f"Fallo al reenviar código a {email}",
                    objeto_afectado="Usuario",
                    referencia_id=user.id,
                    usuario_override=None,
                )
                return Response({'error': 'Error al reenviar el correo'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

            log_bitacora(
                request,
                accion="RESEND",
                modulo="Registro",
                detalle=f"Nuevo código enviado a {email}",
                objeto_afectado="Usuario",
                referencia_id=user.id,
                usuario_override=user,
            )

            return Response({'message': 'Nuevo código enviado correctamente'}, status=status.HTTP_200_OK)

        except Usuario.DoesNotExist:
            return Response({'error': 'Usuario no encontrado'}, status=status.HTTP_404_NOT_FOUND)


class RegistroClienteManualView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        data = request.data

        if not all(key in data for key in ['username', 'password', 'email']):
            return Response({'error': 'Faltan campos obligatorios'}, status=status.HTTP_400_BAD_REQUEST)

        email = (data['email'] or '').strip().lower()
        username = (data['username'] or '').strip()

        if not email:
            return Response({'error': 'Correo inválido'}, status=400)
        if not username:
            return Response({'error': 'Username inválido'}, status=400)

        # ------- Comportamiento idempotente por email -------
        try:
            existing = Usuario.objects.get(email=email)
            if existing.activo:
                return Response({'error': 'El correo ya está registrado y verificado'}, status=400)

            # Usuario pendiente de verificación: regenerar código y reenviar
            nuevo_codigo = generar_codigo_verificacion()
            existing.codigo_verificacion = nuevo_codigo
            existing.expiracion_codigo = timezone.now() + timedelta(minutes=10)

            # Si enviaron nuevos datos, actualiza campos opcionales (sin romper nada)
            for f in ['first_name', 'last_name', 'ci', 'celular', 'direccion']:
                if data.get(f):
                    setattr(existing, f, data.get(f))

            if 'foto_perfil' in request.FILES:
                existing.foto_perfil = request.FILES['foto_perfil']

            existing.save()

            enviado = enviar_codigo_verificacion(existing.email, nuevo_codigo)
            if not enviado:
                log_bitacora(
                    request, "REGISTER_FAIL", "Registro",
                    f"Reintento: fallo al enviar verificación a {existing.email}",
                    "Usuario", referencia_id=existing.id
                )
                return Response({'error': 'Error al enviar el correo de verificación'}, status=500)

            log_bitacora(
                request, "REGISTER", "Registro",
                f"Reintento: usuario pendiente, reenvío a {existing.email}",
                "Usuario", referencia_id=existing.id
            )
            return Response({'message': 'Ya tenías un registro pendiente. Te reenviamos el código de verificación.', 'email': existing.email}, status=200)

        except Usuario.DoesNotExist:
            pass  # seguimos a crear

        # Verifica si el username ya está registrado
        if Usuario.objects.filter(username=username).exists():
            return Response({'error': 'El nombre de usuario ya está en uso'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            user = Usuario.objects.create_user(
                username=username,
                email=email,
                password=data['password'],
                first_name=data.get('first_name', ''),
                last_name=data.get('last_name', ''),
                ci=data.get('ci', ''),
                celular=data.get('celular', ''),
                direccion=data.get('direccion', ''),
            )
            user.fecha_ingreso = date.today()
            user.activo = False

            if 'foto_perfil' in request.FILES:
                user.foto_perfil = request.FILES['foto_perfil']

            codigo = generar_codigo_verificacion()
            user.codigo_verificacion = codigo
            user.expiracion_codigo = timezone.now() + timedelta(minutes=10)
            user.save()

            grupo_cliente, _ = Group.objects.get_or_create(name='Cliente')
            user.groups.add(grupo_cliente)

            enviado = enviar_codigo_verificacion(user.email, codigo)
            if not enviado:
                log_bitacora(
                    request,
                    accion="REGISTER_FAIL",
                    modulo="Registro",
                    detalle=f"Error al enviar correo de verificación a {user.email}",
                    objeto_afectado="Usuario",
                    referencia_id=user.id,
                    usuario_override=None,
                )
                return Response({'error': 'Error al enviar el correo de verificación'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

            # Bitácora: registro creado
            log_bitacora(
                request,
                accion="REGISTER",
                modulo="Registro",
                detalle=f"Usuario registrado (pendiente verificación): {user.email}",
                objeto_afectado="Usuario",
                referencia_id=user.id,
                usuario_override=user,  # aún no autenticado, pero tenemos el user
            )

            return Response({
                'message': 'Usuario registrado. Revisa tu correo para verificar tu cuenta.',
                'email': user.email
            }, status=status.HTTP_201_CREATED)

        except Exception as e:
            log_bitacora(
                request,
                accion="REGISTER_FAIL",
                modulo="Registro",
                detalle=f"Error en registro: {str(e)}",
                objeto_afectado="Usuario",
                referencia_id=None,
                usuario_override=None,
            )
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)


# ======================================================
#                        LOGIN / LOGOUT
# ======================================================

class LoginView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = LoginSerializer(data=request.data)
        if not serializer.is_valid():
            log_bitacora(
                request,
                accion="LOGIN_FAIL",
                modulo="Auth",
                detalle=f"Payload inválido: {serializer.errors}",
                objeto_afectado="Usuario",
            )
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        email = (serializer.validated_data.get('email') or '').strip().lower()
        password = serializer.validated_data.get('password')

        try:
            user = Usuario.objects.get(email=email)
        except Usuario.DoesNotExist:
            log_bitacora(
                request,
                accion="LOGIN_FAIL",
                modulo="Auth",
                detalle=f"Email no encontrado: {email}",
                objeto_afectado="Usuario",
            )
            return Response({'error': 'Credenciales inválidas'}, status=status.HTTP_401_UNAUTHORIZED)

        if not user.check_password(password):
            log_bitacora(
                request,
                accion="LOGIN_FAIL",
                modulo="Auth",
                detalle=f"Contraseña incorrecta para {email}",
                objeto_afectado="Usuario",
                referencia_id=user.id,
                usuario_override=None,
            )
            return Response({'error': 'Contraseña incorrecta'}, status=status.HTTP_401_UNAUTHORIZED)

        # --- Bloqueo de login para no verificados ---
        if not getattr(user, 'activo', True):
            log_bitacora(
                request,
                accion="LOGIN_FAIL",
                modulo="Auth",
                detalle=f"Usuario no verificado: {email}",
                objeto_afectado="Usuario",
                referencia_id=user.id,
                usuario_override=None,
            )
            return Response({'error': 'Tu cuenta no está verificada. Revisa tu correo o solicita reenvío.'}, status=status.HTTP_403_FORBIDDEN)

        # Tokens
        refresh = RefreshToken.for_user(user)

        foto_url = user.foto_perfil.url if user.foto_perfil else None
        user_groups = user.groups.all()
        role = user_groups[0].name if user_groups else None

        user_data = {
            'id': user.id,
            'username': user.username,
            'first_name': user.first_name,
            'email': user.email,
            'foto_perfil': foto_url,
            'role': role
        }

        # Bitácora: login exitoso
        log_bitacora(
            request,
            accion="LOGIN",
            modulo="Auth",
            detalle=f"Login exitoso: {email}",
            objeto_afectado="Usuario",
            referencia_id=user.id,
            usuario_override=user,
        )

        return Response({
            'refresh': str(refresh),
            'access': str(refresh.access_token),
            'user_data': user_data
        })


@api_view(['POST'])
@authentication_classes([JWTAuthentication])
@permission_classes([permissions.IsAuthenticated])
def logout_view(request):
    # Bitácora: logout
    log_bitacora(
        request,
        accion="LOGOUT",
        modulo="Auth",
        detalle=f"Logout de {request.user.email}",
        objeto_afectado="Usuario",
        referencia_id=getattr(request.user, 'id', None),
        usuario_override=request.user,
    )
    return Response({'message': 'Logout exitoso'})


# ======================================================
#                        USUARIOS
# ======================================================

from rest_framework.permissions import IsAuthenticated
from rest_framework_simplejwt.authentication import JWTAuthentication

class MeView(APIView):
    """
    Devuelve el perfil del usuario autenticado.
    Respuesta: { "user": { ... } }
    """
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        user: Usuario = request.user

        # Role: primer grupo si existe
        gqs = user.groups.all()
        role = gqs[0].name if gqs else None

        # URLs de foto (si usas thumbnails, ajusta aquí)
        foto_url = user.foto_perfil.url if getattr(user, 'foto_perfil', None) else None
        # Si tienes una propiedad para thumb, ajústala; si no, déjala en None.
        foto_thumb = getattr(user, 'foto_perfil_thumb', None)
        if callable(foto_thumb):
            foto_thumb = foto_thumb()  # por si es método
        # Si `foto_thumb` es un ImageField:
        if hasattr(foto_thumb, 'url'):
            foto_thumb = foto_thumb.url

        # Campos “canónicos” que el cliente consume (UsersApi.fromMap)
        user_payload = {
            'id': user.id,
            'username': user.username,
            'first_name': user.first_name or '',
            'last_name': user.last_name or '',
            'email': user.email or '',
            'is_active': getattr(user, 'is_active', True),
            'is_staff': getattr(user, 'is_staff', False),
            'must_change_password': getattr(user, 'must_change_password', False),

            'role': role,
            'foto_perfil_url': foto_url,     # clave principal de la foto
            'foto_perfil_thumb': foto_thumb, # opcional
        }

        # (Opcional) registrar en bitácora que el usuario consultó su perfil
        log_bitacora(
            request,
            accion="ME",
            modulo="Auth",
            detalle=f"Consulta de perfil: {user.email}",
            objeto_afectado="Usuario",
            referencia_id=user.id,
            usuario_override=user,
        )

        # Para máxima compatibilidad con tu UsersApi.me():
        # Devuelve como {"user": {...}}
        return Response({'user': user_payload}, status=200)


class UsuarioViewSet(viewsets.ModelViewSet):
    serializer_class = UsuarioSerializer
    permission_classes = [permissions.IsAuthenticated]  # Suele ser mejor restringir

    def get_queryset(self):
        queryset = Usuario.objects.all()
        rol = self.request.query_params.get('rol')
        busqueda = self.request.query_params.get('busqueda')

        if rol:
            queryset = queryset.filter(groups__name=rol)

        if busqueda:
            queryset = queryset.filter(
                Q(first_name__icontains=busqueda) |
                Q(last_name__icontains=busqueda) |
                Q(ci__icontains=busqueda)
            )

        return queryset

    def perform_create(self, serializer):
        usuario = serializer.save()
        log_bitacora(
            self.request,
            accion="CREATE",
            modulo="Usuarios",
            detalle=f"Creación de usuario {usuario.email}",
            objeto_afectado="Usuario",
            referencia_id=usuario.id,
            usuario_override=self.request.user,
        )

    def perform_update(self, serializer):
        usuario = serializer.save()
        log_bitacora(
            self.request,
            accion="UPDATE",
            modulo="Usuarios",
            detalle=f"Actualización de usuario {usuario.email}",
            objeto_afectado="Usuario",
            referencia_id=usuario.id,
            usuario_override=self.request.user,
        )

    def perform_destroy(self, instance):
        ref_id = instance.id
        email = instance.email
        instance.delete()
        log_bitacora(
            self.request,
            accion="DELETE",
            modulo="Usuarios",
            detalle=f"Eliminación de usuario {email}",
            objeto_afectado="Usuario",
            referencia_id=ref_id,
            usuario_override=self.request.user,
        )


# ======================================================
#                         GRUPOS / ROLES
# ======================================================

class GroupViewSet(viewsets.ModelViewSet):
    queryset = Group.objects.all()
    serializer_class = GroupSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        grupo = serializer.save()
        log_bitacora(
            self.request,
            accion="CREATE",
            modulo="Roles",
            detalle=f"Creación de rol {grupo.name}",
            objeto_afectado="Group",
            referencia_id=grupo.id,
            usuario_override=self.request.user,
        )

    def perform_update(self, serializer):
        grupo = serializer.save()
        log_bitacora(
            self.request,
            accion="UPDATE",
            modulo="Roles",
            detalle=f"Actualización de rol {grupo.name}",
            objeto_afectado="Group",
            referencia_id=grupo.id,
            usuario_override=self.request.user,
        )

    def destroy(self, request, *args, **kwargs):
        # Política: no permitir eliminar roles
        log_bitacora(
            request,
            accion="DELETE_DENIED",
            modulo="Roles",
            detalle="Intento de eliminar rol bloqueado por política",
            objeto_afectado="Group",
            usuario_override=request.user,
        )
        return Response({"detail": "No se permite eliminar roles."}, status=405)


# ======================================================
#                        PERMISOS (solo lectura)
# ======================================================

class PermissionViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Permission.objects.all()
    serializer_class = PermissionSerializer
    permission_classes = [permissions.IsAuthenticated]


# ======================================================
#               ACTUALIZAR TOKEN FCM DEL USUARIO
# ======================================================

class ActualizarFCMTokenView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        token = request.data.get("fcm_token")
        if not token:
            return Response({'error': 'Token FCM requerido'}, status=400)

        user = request.user
        user.fcm_token = token
        user.save()

        log_bitacora(
            request,
            accion="UPDATE",
            modulo="Notificaciones",
            detalle="Actualización de FCM token",
            objeto_afectado="Usuario",
            referencia_id=user.id,
            usuario_override=user,
        )

        return Response({'message': 'Token FCM actualizado correctamente'})


# ======================================================
#                  ENDPOINT DE LECTURA DE BITÁCORA
# ======================================================

class BitacoraViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Bitacora.objects.select_related('usuario').all()
    serializer_class = BitacoraSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['usuario__username', 'accion', 'detalles', 'detalle']
    ordering_fields = ['fecha']
    ordering = ['-fecha']
